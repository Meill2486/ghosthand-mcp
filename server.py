"""Lightweight AsyncSSH MCP Server for Windows local agents targeting Linux hosts."""

from __future__ import annotations

import asyncio
import codecs
import io
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
from pathlib import Path, PurePosixPath
from stat import S_IMODE
from time import monotonic
from typing import Any, TypeVar
from uuid import uuid4

import anyio
import asyncssh
from asyncssh.constants import FILEXFER_TYPE_DIRECTORY, FILEXFER_TYPE_REGULAR
from dotenv import dotenv_values
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools import Tool
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from ghosthand_sudo import prompt

logger = logging.getLogger("ghosthand-mcp")

T = TypeVar("T")
OUTPUT_LIMIT = 20_000
_SFTP_READ_SIZE = 64 * 1024
_RECONNECT_ERRORS = (
    asyncssh.ConnectionLost,
    asyncssh.DisconnectError,
    asyncssh.SFTPConnectionLost,
    asyncssh.SFTPNoConnection,
    ConnectionError,
)
_MISSING_PATH = (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath)
_SEARCH_BACKEND_UNAVAILABLE = 69  # EX_UNAVAILABLE
_CANCEL_GROUP = """
group=$1
active() {
    listing=$(ps -eo pgid=,stat=) || return 2
    printf '%s\\n' "$listing" | awk -v group="$group" \
        '$1 == group && $2 !~ /^Z/ { live = 1 } END { exit !live }'
}
wait_group() {
    for delay in 1 2 3 4 5; do
        active
        case $? in 0) ;; 1) exit 0;; *) exit 2;; esac
        sleep 0.1
    done
}
active
case $? in 0) ;; 1) exit 0;; *) exit 2;; esac
kill -TERM "-$group" 2>/dev/null
wait_group
kill -KILL "-$group" 2>/dev/null
wait_group
active
case $? in 1) exit 0;; 0) exit 1;; *) exit 2;; esac
"""


class GhosthandError(ValueError):
    """Structured machine-readable error preserving ValueError compatibility."""

    def __init__(self, error_code: str, message: str, **details: Any):
        super().__init__(message)
        self.error_code = error_code
        self.details = details

    def payload(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "message": str(self),
            "details": self.details,
        }


async def _read_file_range(
    file: asyncssh.SFTPClientFile, start_line: int, end_line: int, limit: int
) -> dict[str, Any]:
    digest = sha256()
    # Carry incomplete UTF-8 and CRLF across reads, preserving the original line endings.
    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder("utf-8")("replace"), translate=False
    )
    content = io.StringIO()
    truncated = False
    complete_lines = 0
    partial_line = False
    while True:
        chunk = await file.read(_SFTP_READ_SIZE)
        digest.update(chunk)
        text = decoder.decode(chunk, final=not chunk)
        for fragment in io.StringIO(text, newline=""):
            if start_line <= complete_lines + 1 <= end_line and not truncated:
                remaining = limit - content.tell()
                content.write(fragment[:remaining])
                truncated = len(fragment) > remaining
            partial_line = not fragment.endswith(("\r", "\n"))
            if not partial_line:
                complete_lines += 1
        if not chunk:
            break
    return {
        "content": content.getvalue(),
        "content_truncated": truncated,
        "total_lines": complete_lines + int(partial_line),
        "sha256": digest.hexdigest(),
    }


class OutputBuffer:
    """Bounded stream collector keeping head (40%) and tail (60%) when truncated."""

    def __init__(self, limit: int):
        self.limit = limit
        self.total = 0
        self.head = ""
        self.tail = ""

    def append(self, chunk: str) -> None:
        self.total += len(chunk)
        remaining = self.limit - len(self.head)
        self.head += chunk[:remaining]
        self.tail = (self.tail + chunk)[-self.limit :]

    def display(self) -> str:
        if self.total <= self.limit:
            return self.head
        omitted = self.total - self.limit
        while True:
            marker = f"\n[... {omitted} characters omitted ...]\n"
            kept = self.limit - len(marker)
            if omitted == self.total - kept:
                break
            omitted = self.total - kept
        head_size = kept * 2 // 5
        tail_size = kept - head_size
        return self.head[:head_size] + marker + self.tail[-tail_size:]


async def _collect(process, stdout: OutputBuffer, stderr: OutputBuffer) -> int | None:
    async def drain(reader, output):
        while chunk := await reader.read(8192):
            output.append(chunk)

    readers = [
        asyncio.create_task(drain(process.stdout, stdout)),
        asyncio.create_task(drain(process.stderr, stderr)),
    ]
    try:
        await asyncio.gather(*readers)
        await process.wait_closed()
        return process.returncode
    finally:
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


async def _approve_sudo(review: dict) -> bytes:
    if os.name != "nt":
        raise GhosthandError("APPROVAL_UNAVAILABLE", "An interactive Windows desktop is required")
    script = Path(prompt.__file__).resolve()
    try:
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(script), cwd=script.parent,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError:
        raise GhosthandError("APPROVAL_UNAVAILABLE", "Could not open the local password dialog") from None
    try:
        data, _ = await asyncio.wait_for(
            child.communicate(json.dumps(review, ensure_ascii=True, indent=2).encode("ascii")),
            timeout=prompt.TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        raise GhosthandError("APPROVAL_TIMEOUT", "The 120-second approval period expired") from None
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
            with anyio.CancelScope(shield=True):
                await child.wait()
    if child.returncode == 1:
        raise GhosthandError("APPROVAL_CANCELLED", "User cancelled sudo approval")
    if child.returncode == 3:
        raise GhosthandError("APPROVAL_TIMEOUT", "The 120-second approval period expired")
    if child.returncode != 0 or not prompt.valid_password(data):
        raise GhosthandError("APPROVAL_UNAVAILABLE", "Local password dialog unavailable or invalid")
    return data


@dataclass(frozen=True)
class Settings:
    """Configuration loaded from process environment and project dotenv files."""

    host: str
    user: str
    root: PurePosixPath
    known_hosts: str
    port: int = 22
    key: str | None = None
    key_passphrase: str | None = None
    password: str | None = None
    keepalive_interval: int = 30
    max_concurrent_exec: int = 4
    output_limit: int = OUTPUT_LIMIT
    target_name: str | None = None
    compat_full_content: bool = False

    @property
    def target(self) -> str:
        return self.target_name or f"{self.user}@{self.host}:{self.port}"

    @classmethod
    def from_env(cls, cwd: Path | None = None) -> Settings:
        base_dir = cwd or Path.cwd()
        project_values: dict[str, str] = {}
        for filename in (".ghosthand.env", ".env"):
            env_path = base_dir / filename
            if env_path.is_file():
                try:
                    values = dotenv_values(
                        env_path, encoding="utf-8", interpolate=False
                    )
                except (OSError, UnicodeError) as exc:
                    raise GhosthandError(
                        "CONFIG_INVALID", f"Cannot read {filename} as UTF-8"
                    ) from exc
                for name, value in values.items():
                    if value is not None:
                        project_values.setdefault(name, value)

        def get(name: str, default: str = "") -> str:
            return os.environ.get(name) or project_values.get(name, default)

        host, user, root = (
            get(name).strip()
            for name in ("SSH_HOST", "SSH_USER", "REMOTE_PROJECT_ROOT")
        )
        missing = [
            name
            for name, value in (
                ("SSH_HOST", host),
                ("SSH_USER", user),
                ("REMOTE_PROJECT_ROOT", root),
            )
            if not value
        ]
        if missing:
            raise GhosthandError(
                "CONFIG_MISSING",
                f"Missing required SSH configuration: {', '.join(missing)}. "
                "Set them via environment variables or .ghosthand.env / .env "
                "in the current project directory",
            )
        if not root.startswith("/") or "\0" in root:
            raise GhosthandError(
                "CONFIG_INVALID",
                "REMOTE_PROJECT_ROOT must be an absolute POSIX path (e.g. /srv/project)",
            )

        def get_int(name: str, default: int) -> int:
            try:
                return int(get(name) or default)
            except ValueError:
                raise GhosthandError(
                    "CONFIG_INVALID", f"{name} must be an integer"
                ) from None

        port = get_int("SSH_PORT", 22)
        if not 1 <= port <= 65535:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH_PORT must be between 1 and 65535"
            )

        keepalive_interval = get_int("SSH_KEEPALIVE_INTERVAL", 30)
        if keepalive_interval < 0:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH_KEEPALIVE_INTERVAL must be >= 0"
            )

        max_concurrent_exec = get_int("SSH_MAX_CONCURRENT_EXEC", 4)
        if max_concurrent_exec < 1:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH_MAX_CONCURRENT_EXEC must be >= 1"
            )

        output_limit = get_int("SSH_MAX_OUTPUT_CHARS", OUTPUT_LIMIT)
        if output_limit < 100:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH_MAX_OUTPUT_CHARS must be >= 100"
            )

        known_hosts = get("SSH_KNOWN_HOSTS").strip() or "~/.ssh/known_hosts"
        key = get("SSH_KEY_PATH").strip()
        compat_raw = get("SSH_MCP_COMPAT_FULL_CONTENT").strip().lower()

        return cls(
            host=host,
            user=user,
            root=PurePosixPath(root),
            known_hosts=str(Path(known_hosts).expanduser()),
            port=port,
            key=str(Path(key).expanduser()) if key else None,
            key_passphrase=get("SSH_KEY_PASSPHRASE") or None,
            password=get("SSH_PASSWORD") or None,
            keepalive_interval=keepalive_interval,
            max_concurrent_exec=max_concurrent_exec,
            output_limit=output_limit,
            target_name=get("SSH_TARGET_NAME").strip() or None,
            compat_full_content=compat_raw in ("1", "true", "yes", "on"),
        )


class SSHProject:
    """Single multiplexed AsyncSSH connection + persistent SFTP channel scoped to REMOTE_PROJECT_ROOT."""

    def __init__(self, settings: Settings | None = None):
        if settings is not None:
            self.settings = settings
        self._connection_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self.sudo_enabled = os.environ.get("SSH_MCP_ENABLE_SUDO") == "1"
        self._sudo_slot = asyncio.Lock()
        self._connection: asyncssh.SSHClientConnection | None = None
        self._sftp: asyncssh.SFTPClient | None = None
        self._root: PurePosixPath | None = None

    @cached_property
    def settings(self) -> Settings:
        return Settings.from_env()

    @cached_property
    def _exec_slots(self) -> asyncio.Semaphore:
        return asyncio.Semaphore(self.settings.max_concurrent_exec)

    def _request_details(
        self, location: str, path: Any, *, load: bool = False
    ) -> dict[str, Any]:
        cfg = self.__dict__.get("settings")
        if load and cfg is None:
            with suppress(GhosthandError, OSError):
                cfg = self.settings
        target = cfg.target if cfg else None
        return {"request_id": uuid4().hex[:12], "target": target, location: path}

    @asynccontextmanager
    async def _request(
        self, location: str, path: str
    ) -> AsyncGenerator[dict[str, Any]]:
        details = self._request_details(location, path)
        try:
            details["target"] = self.settings.target
            yield details
        except GhosthandError as exc:
            exc.details = {**details, **exc.details}
            raise
        except _MISSING_PATH + (asyncssh.SFTPNotADirectory,) as exc:
            raise GhosthandError(
                "PATH_NOT_FOUND", "File or directory does not exist", **details
            ) from exc
        except asyncssh.HostKeyNotVerifiable as exc:
            raise GhosthandError(
                "HOST_KEY_FAILED", "SSH host key verification failed", **details
            ) from exc
        except (
            asyncssh.PermissionDenied,
            asyncssh.KeyImportError,
            asyncssh.KeyEncryptionError,
        ) as exc:
            raise GhosthandError(
                "AUTH_FAILED",
                "SSH authentication or private key loading failed",
                **details,
            ) from exc
        except asyncssh.SFTPPermissionDenied as exc:
            raise GhosthandError(
                "PERMISSION_DENIED", "Remote file access denied", **details
            ) from exc
        except asyncio.TimeoutError as exc:
            raise GhosthandError(
                "TIMEOUT", "SSH operation timed out", **details
            ) from exc
        except _RECONNECT_ERRORS + (asyncssh.ChannelOpenError,) as exc:
            raise GhosthandError(
                "CONNECTION_FAILED", "SSH connection or channel failed", **details
            ) from exc
        except (asyncssh.SFTPError, OSError) as exc:
            raise GhosthandError(
                "IO_ERROR", "Remote file operation failed", **details
            ) from exc

    async def _close(self) -> None:
        sftp, connection = self._sftp, self._connection
        self._sftp = None
        self._connection = None
        self._root = None
        if sftp is not None:
            with suppress(Exception):
                sftp.exit()
        if connection is not None:
            with suppress(Exception):
                connection.close()
                await connection.wait_closed()

    @asynccontextmanager
    async def _session(
        self,
    ) -> AsyncGenerator[
        tuple[asyncssh.SSHClientConnection, asyncssh.SFTPClient, PurePosixPath]
    ]:
        async with self._connection_lock:
            if (
                self._connection is None
                or self._connection.is_closed()
                or self._sftp is None
                or self._root is None
            ):
                await self._close()
                cfg = self.settings
                connect_kwargs: dict[str, Any] = {
                    "port": cfg.port,
                    "username": cfg.user,
                    "known_hosts": cfg.known_hosts,
                    "client_keys": [cfg.key] if cfg.key else (),
                    "config": None,
                    "agent_forwarding": False,
                    "x11_forwarding": False,
                    "keepalive_interval": cfg.keepalive_interval,
                    "connect_timeout": 15,
                }
                if cfg.key_passphrase:
                    connect_kwargs["passphrase"] = cfg.key_passphrase
                if cfg.password:
                    connect_kwargs["password"] = cfg.password

                logger.info(
                    "Connecting AsyncSSH to %s@%s:%d", cfg.user, cfg.host, cfg.port
                )
                try:
                    connection = await asyncssh.connect(cfg.host, **connect_kwargs)
                except FileNotFoundError as exc:
                    raise GhosthandError(
                        "CONFIG_INVALID", "SSH known_hosts or key file does not exist"
                    ) from exc
                except (
                    asyncssh.PermissionDenied,
                    asyncssh.HostKeyNotVerifiable,
                    asyncssh.KeyImportError,
                    asyncssh.KeyEncryptionError,
                    asyncio.TimeoutError,
                ):
                    raise
                except (OSError, asyncssh.Error) as exc:
                    raise GhosthandError(
                        "CONNECTION_FAILED", "SSH connection failed"
                    ) from exc
                except ValueError as exc:
                    raise GhosthandError(
                        "CONFIG_INVALID", "SSH connection configuration is invalid"
                    ) from exc
                self._connection = connection
                try:
                    self._sftp = await connection.start_sftp_client()
                    self._root = PurePosixPath(await self._sftp.realpath(str(cfg.root)))
                    if not self._root.is_absolute() or not await self._sftp.isdir(
                        str(self._root)
                    ):
                        raise GhosthandError(
                            "PATH_NOT_FOUND",
                            "REMOTE_PROJECT_ROOT must resolve to a directory",
                        )
                except BaseException:
                    await self._close()
                    raise
            connection, sftp, root = self._connection, self._sftp, self._root
        try:
            yield connection, sftp, root
        except _RECONNECT_ERRORS:
            async with self._connection_lock:
                if self._connection is connection:
                    await self._close()
            raise

    async def _run_idempotent(
        self,
        operation: Callable[
            [asyncssh.SSHClientConnection, asyncssh.SFTPClient, PurePosixPath],
            Awaitable[T],
        ],
    ) -> T:
        """Execute a read-only operation, transparently reconnecting once if transport drops."""
        for attempt in range(2):
            try:
                async with self._session() as (connection, sftp, root):
                    return await operation(connection, sftp, root)
            except _RECONNECT_ERRORS as exc:
                if attempt == 1:
                    raise
                logger.warning("SSH session lost (%s); reconnecting", exc)
        raise RuntimeError("Unreachable")

    @staticmethod
    def _relative(value: str) -> PurePosixPath:
        if not value or "\0" in value or "\\" in value:
            raise GhosthandError(
                "INVALID_ARGUMENT",
                "Expected a relative POSIX path within REMOTE_PROJECT_ROOT without '..'",
            )
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts:
            raise GhosthandError(
                "PATH_OUTSIDE_ROOT",
                "Expected a relative POSIX path within REMOTE_PROJECT_ROOT without '..'",
            )
        return path

    @staticmethod
    async def _resolve(
        sftp: asyncssh.SFTPClient,
        root: PurePosixPath,
        path: PurePosixPath,
    ) -> PurePosixPath:
        resolved = PurePosixPath(await sftp.realpath(str(root / path)))
        if not resolved.is_relative_to(root) or ".." in resolved.parts:
            raise GhosthandError(
                "PATH_OUTSIDE_ROOT", "Path resolves outside REMOTE_PROJECT_ROOT"
            )
        return resolved

    async def _run(
        self,
        connection: asyncssh.SSHClientConnection,
        command: str,
        cwd: PurePosixPath,
        timeout: int,
        *,
        search: bool = False,
    ) -> dict[str, Any]:
        limit = self.settings.output_limit
        stdout = OutputBuffer(limit)
        stderr = OutputBuffer(limit)

        process = None
        group = None

        async def run() -> int | None:
            nonlocal process, group
            # Wait for the isolated process group ID before starting the command.
            wrapper = (
                'printf "%s\\n" "$$" >&2; '
                'IFS= read -r start && [ "$start" = start ] || exit 125; '
                'exec "${SHELL:-/bin/sh}" -c "$1"'
            )
            process = await connection.create_process(
                f"cd -P {shlex.quote(str(cwd))} || exit; "
                f"exec setsid --wait sh -c {shlex.quote(wrapper)} sh {shlex.quote(command)}",
                request_pty=False,
                encoding="utf-8",
                errors="replace",
            )
            header = (await process.stderr.readline()).rstrip("\n")
            if not header.isascii() or not header.isdecimal() or int(header) <= 1:
                raise GhosthandError(
                    "EXEC_START_FAILED",
                    "Could not start an isolated remote process group",
                )
            group = int(header)
            process.stdin.write("start\n")
            process.stdin.write_eof()
            return await _collect(process, stdout, stderr)

        async def cancel_group() -> str:
            control = await connection.create_process(
                f"sh -c {shlex.quote(_CANCEL_GROUP)} sh {group}",
                request_pty=False,
            )
            try:
                control.stdin.write_eof()
                await control.wait_closed()
                if control.returncode == 0:
                    return "terminated"
                if control.returncode == 1:
                    return "still_running"
                return "unknown"
            finally:
                control.close()

        async with self._exec_slots:
            started = monotonic()
            timed_out = False
            try:
                exit_code = await asyncio.wait_for(run(), timeout)
                state = "exited" if exit_code is not None else "unknown"
            except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
                state = "unknown"
                if group is not None:
                    with (
                        anyio.move_on_after(3, shield=True),
                        suppress(asyncssh.Error, asyncio.TimeoutError, OSError),
                    ):
                        state = await cancel_group()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                await anyio.lowlevel.checkpoint_if_cancelled()
                exit_code = None
                timed_out = True
            finally:
                if process is not None:
                    process.close()

        return {
            "exit_code": exit_code,
            "stdout": stdout.head if search else stdout.display(),
            "stderr": stderr.display(),
            "stdout_truncated": stdout.total > limit,
            "stderr_truncated": stderr.total > limit,
            "duration_ms": round((monotonic() - started) * 1000),
            "timed_out": timed_out,
            "process_state": state,
        }

    @staticmethod
    def _with_exec_details(
        result: dict[str, Any], details: dict[str, Any]
    ) -> dict[str, Any]:
        payload = {**result, **details}
        if result["timed_out"]:
            payload["error_code"] = "TIMEOUT"
        return payload

    async def ssh_exec(
        self, command: str, cwd: str = ".", timeout: int = 30
    ) -> dict[str, Any]:
        """Run a non-interactive shell command from a project-relative directory."""
        async with self._request("cwd", cwd) as details:
            path = self._relative(cwd)
            if timeout < 1 or not command.strip() or "\0" in command:
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    "Provide a nonempty command and a positive timeout",
                )
            async with self._session() as (connection, sftp, root):
                details["cwd"] = str(root / path)
                directory = await self._resolve(sftp, root, path)
                details["cwd"] = str(directory)
                if not await sftp.isdir(str(directory)):
                    raise GhosthandError("PATH_NOT_FOUND", "cwd must be a directory")
                result = await self._run(connection, command, directory, timeout)
            return self._with_exec_details(result, details)

    async def ssh_sudo_exec(
        self, argv: list[str], cwd: str = ".", timeout: int = 30
    ) -> dict[str, Any]:
        """Approve one root command on the local desktop. Supply absolute executable argv only."""
        async with self._request("cwd", cwd) as details:
            details["process_state"] = "not_started"
            if not self.sudo_enabled:
                raise GhosthandError("SUDO_DISABLED", "Desktop sudo approval is disabled")
            path = self._relative(cwd)
            if (
                timeout < 1 or not argv or not argv[0].startswith("/")
                or any("\0" in arg for arg in argv)
            ):
                raise GhosthandError(
                    "INVALID_ARGUMENT", "Provide absolute executable argv and a positive timeout"
                )
            if self._sudo_slot.locked():
                raise GhosthandError("SUDO_BUSY", "Another sudo request is pending")
            async with self._sudo_slot, self._session() as (connection, sftp, root):
                directory = str(await self._resolve(sftp, root, path))
                details["cwd"] = directory
                if not await sftp.isdir(directory):
                    raise GhosthandError("PATH_NOT_FOUND", "cwd must be a directory")
                password = await _approve_sudo({
                    "host": self.settings.host, "port": self.settings.port,
                    "user": self.settings.user, "run_as": "root", "cwd": directory,
                    "argv": argv, "timeout_seconds": timeout,
                })
                auth = "GH-AUTH-" + uuid4().hex
                ready = "GH-READY-" + uuid4().hex
                release = uuid4().hex
                # The reviewed program cannot produce any output until the client disarms
                # password delivery and releases this fixed gate. Its fd 0 is always /dev/null.
                gate = (
                    'cd -P "$1" && [ "$PWD" = "$1" ] || exit 125; '
                    'printf %s "$2" >&2; IFS= read -r ack && [ "$ack" = "$3" ] || exit 125; '
                    'shift 3; exec "$@" </dev/null'
                )
                launch = shlex.join([
                    "/usr/bin/env", "-i", "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
                    "/usr/bin/sudo", "-k", "-S", "-p", auth, "-u", "root", "--",
                    "/bin/dash", "-c", gate, "ghosthand", directory, ready, release, *argv,
                ])
                stdout = OutputBuffer(self.settings.output_limit)
                stderr = OutputBuffer(self.settings.output_limit)
                process = None

                async def run():
                    nonlocal process, password
                    process = await connection.create_process(
                        "exec " + launch, request_pty=False, encoding="utf-8", errors="replace"
                    )
                    expected = (auth, ready)
                    prefix = ""
                    while True:
                        char = await process.stderr.read(1)
                        prefix += char
                        if not char or not any(marker.startswith(prefix) for marker in expected):
                            stderr.append(prefix)
                            break
                        if prefix == ready:
                            details["process_state"] = "unknown"
                            process.stdin.write(release + "\n")
                            break
                        if prefix == auth:
                            process.stdin.write(password.decode("utf-8") + "\n")
                            password = b""
                            expected = (ready,)
                            prefix = ""
                    password = b""
                    process.stdin.write_eof()
                    return await _collect(process, stdout, stderr)

                started = monotonic()
                timed_out = False
                try:
                    code = await asyncio.wait_for(run(), timeout)
                except asyncio.TimeoutError:
                    timed_out, code = True, None
                except _RECONNECT_ERRORS:
                    details.update(
                        exit_code=None, stdout=stdout.display(), stderr=stderr.display(),
                        stdout_truncated=stdout.total > stdout.limit,
                        stderr_truncated=stderr.total > stderr.limit,
                    )
                    raise
                finally:
                    password = b""
                    if process is not None:
                        process.close()
                if code is not None and details["process_state"] == "unknown":
                    details["process_state"] = "exited"
                result = {
                    "exit_code": code,
                    "stdout": stdout.display(),
                    "stderr": stderr.display(),
                    "stdout_truncated": stdout.total > stdout.limit,
                    "stderr_truncated": stderr.total > stderr.limit,
                    "duration_ms": round((monotonic() - started) * 1000),
                    "timed_out": timed_out,
                }
                if code is None and not timed_out:
                    result["error_code"] = "CONNECTION_FAILED"
                elif details["process_state"] == "not_started":
                    result["error_code"] = "SUDO_NOT_STARTED"
                return self._with_exec_details(result, details)

    async def ssh_search(
        self,
        pattern: str,
        sub_path: str = ".",
        max_results: int = 50,
        include_hidden: bool = False,
    ) -> dict[str, Any]:
        """Search literal text. Include hidden files on request while honoring ignore rules."""
        async with self._request("path", sub_path) as details:
            path = self._relative(sub_path)
            if not pattern or "\0" in pattern or "\n" in pattern or max_results < 1:
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    "Provide a nonempty single-line pattern and a positive max_results",
                )
            needle = shlex.quote(pattern)

            async def _op(
                connection: asyncssh.SSHClientConnection,
                sftp: asyncssh.SFTPClient,
                root: PurePosixPath,
            ) -> dict[str, Any]:
                details["path"] = str(root / path)
                resolved = await self._resolve(sftp, root, path)
                details["path"] = str(resolved)
                kind = (await sftp.stat(str(resolved))).type
                if kind not in (FILEXFER_TYPE_REGULAR, FILEXFER_TYPE_DIRECTORY):
                    raise GhosthandError(
                        "INVALID_ARGUMENT",
                        "sub_path must be a regular file or directory",
                    )
                rel = resolved.relative_to(root)
                hidden = " --hidden" if include_hidden else ""
                rg_opts = f"--no-require-git{hidden}"
                rg = "rg --no-config --color=never --null -n -H -F"
                if rel == PurePosixPath("."):
                    rg_command = f"{rg} {rg_opts} -- {needle} ."
                else:
                    # Explicit rg paths bypass ignore rules. Filter root's eligible file list first.
                    scope = shlex.quote(f"./{rel}")
                    select = shlex.quote(
                        r'BEGIN { RS = ORS = "\0"; scope = ENVIRON["GHOSTHAND_SCOPE"] } '
                        '$0 == scope || index($0, scope "/") == 1'
                    )
                    batch = shlex.quote(
                        f'pattern=$1; shift; {rg} -- "$pattern" "$@"; [ "$?" -le 1 ]'
                    )
                    rg_command = (
                        f"rg --no-config {rg_opts} --files -0 . | GHOSTHAND_SCOPE={scope} awk {select} | "
                        f"xargs -0 -r sh -c {batch} sh {needle}"
                    )
                exclusions = (
                    ""
                    if include_hidden
                    else " ':(glob,exclude)**/.*' ':(glob,exclude)**/.*/**'"
                )
                literal_target = shlex.quote(":(literal)" + str(rel))
                git = (
                    "git grep --no-index --exclude-standard --no-color --no-column "
                    f"--null -n -F -I -e {needle} -- {literal_target}{exclusions}"
                )
                command = (
                    f"if command -v rg >/dev/null 2>&1; then {rg_command}; "
                    f"elif command -v git >/dev/null 2>&1; then {git}; "
                    f"else exit {_SEARCH_BACKEND_UNAVAILABLE}; fi"
                )
                return await self._run(
                    connection, command, root, timeout=30, search=True
                )

            result = await self._run_idempotent(_op)
            if result["exit_code"] == _SEARCH_BACKEND_UNAVAILABLE:
                raise GhosthandError(
                    "SEARCH_BACKEND_MISSING",
                    "Remote search requires ripgrep (rg) or Git",
                )
            output = result.pop("stdout")
            truncated = result.pop("stdout_truncated")
            matches = []
            while output and len(matches) <= max_results:
                filename, separator, record = output.partition("\0")
                row, newline, output = record.partition("\n")
                if not separator or not newline:
                    break
                line, _, text = row.replace("\0", ":", 1).partition(":")
                if (
                    line.isdecimal()
                    and "\\" not in filename
                    and "\ufffd" not in filename
                ):
                    matches.append(
                        {
                            "path": str(PurePosixPath(filename)),
                            "line": int(line),
                            "text": text.removesuffix("\r"),
                        }
                    )
            if not matches and not truncated and result["exit_code"] == 0:
                result["exit_code"] = 1
            result["matches"] = matches[:max_results]
            result["truncated"] = truncated or len(matches) > max_results
            return self._with_exec_details(result, details)

    async def ssh_read_file(
        self, rel_path: str, start_line: int = 1, end_line: int = 200
    ) -> dict[str, Any]:
        """Read a 1-based inclusive range with capped content and full-file SHA-256 and line count."""
        async with self._request("path", rel_path) as details:
            path = self._relative(rel_path)
            if start_line < 1 or end_line < start_line:
                raise GhosthandError(
                    "INVALID_ARGUMENT", "Expected 1 <= start_line <= end_line"
                )

            async def _op(
                _connection: asyncssh.SSHClientConnection,
                sftp: asyncssh.SFTPClient,
                root: PurePosixPath,
            ) -> dict[str, Any]:
                details["path"] = str(root / path)
                resolved = str(await self._resolve(sftp, root, path))
                details["path"] = resolved
                if not await sftp.isfile(resolved):
                    raise GhosthandError(
                        "PATH_NOT_FOUND", "rel_path must be a regular file"
                    )
                async with sftp.open(resolved, "rb") as file:
                    return await _read_file_range(
                        file, start_line, end_line, self.settings.output_limit
                    )

            return {**await self._run_idempotent(_op), **details}

    async def _ensure_parent_dir(
        self,
        sftp: asyncssh.SFTPClient,
        root: PurePosixPath,
        rel_parent: PurePosixPath,
    ) -> PurePosixPath:
        """Resolve an existing parent directory within root, or create missing segments safely."""
        try:
            parent = await self._resolve(sftp, root, rel_parent)
            if (await sftp.stat(str(parent))).type != FILEXFER_TYPE_DIRECTORY:
                raise GhosthandError(
                    "PATH_NOT_FOUND", "Parent path component is not a directory"
                )
            return parent
        except _MISSING_PATH:
            current = root
            for part in rel_parent.parts:
                if part in ("", "."):
                    continue
                next_path = current / part
                try:
                    attrs = await sftp.lstat(str(next_path))
                    if attrs.type != FILEXFER_TYPE_DIRECTORY:
                        raise GhosthandError(
                            "PATH_NOT_FOUND", "Parent path component is not a directory"
                        )
                except _MISSING_PATH:
                    try:
                        await sftp.mkdir(str(next_path))
                    except (asyncssh.SFTPFileAlreadyExists, asyncssh.SFTPFailure):
                        if (
                            await sftp.lstat(str(next_path))
                        ).type != FILEXFER_TYPE_DIRECTORY:
                            raise
                current = next_path
            return await self._resolve(sftp, root, rel_parent)

    async def ssh_write_file(
        self,
        rel_path: str,
        content: str,
        expected_sha256: str | None = None,
        create_only: bool = False,
    ) -> dict[str, Any]:
        """Write UTF-8 atomically with optional SHA-256 or create-only protection."""
        async with self._request("path", rel_path) as details:
            path = self._relative(rel_path)
            if path == PurePosixPath("."):
                raise GhosthandError("INVALID_ARGUMENT", "rel_path must name a file")
            if create_only and expected_sha256 is not None:
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    "create_only and expected_sha256 are mutually exclusive",
                )
            if expected_sha256 is not None and not re.fullmatch(
                r"[0-9a-fA-F]{64}", expected_sha256
            ):
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    "expected_sha256 must be a 64-digit hexadecimal hash",
                )
            data = content.encode("utf-8")

            async with self._write_lock, self._session() as (_, sftp, root):
                details["path"] = str(root / path)
                parent = await self._ensure_parent_dir(sftp, root, path.parent)
                destination = str(parent / path.name)
                details["path"] = destination
                existing = None
                with suppress(*_MISSING_PATH):
                    existing = await sftp.lstat(destination)

                if create_only and existing is not None:
                    raise GhosthandError("TARGET_EXISTS", "Destination already exists")
                if existing is not None and existing.type != FILEXFER_TYPE_REGULAR:
                    raise GhosthandError(
                        "INVALID_ARGUMENT",
                        "Existing destination must be a regular file",
                    )
                if expected_sha256 is not None:
                    current_sha256 = None
                    if existing is not None:
                        digest = sha256()
                        async with sftp.open(destination, "rb") as file:
                            while chunk := await file.read(_SFTP_READ_SIZE):
                                digest.update(chunk)
                        current_sha256 = digest.hexdigest()
                    if current_sha256 != expected_sha256.lower():
                        raise GhosthandError(
                            "SHA256_CONFLICT",
                            "SHA-256 conflict: destination has changed or is missing",
                            current_sha256=current_sha256,
                        )

                temporary = str(parent / f".ssh-mcp-{uuid4().hex}.tmp")
                created = False
                try:
                    async with sftp.open(
                        temporary, "xb", attrs=asyncssh.SFTPAttrs(permissions=0o600)
                    ) as file:
                        created = True
                        if await file.write(data) != len(data):
                            raise GhosthandError("IO_ERROR", "Incomplete SFTP write")
                    if existing is not None and existing.permissions is not None:
                        with suppress(asyncssh.SFTPOpUnsupported):
                            await sftp.chmod(temporary, S_IMODE(existing.permissions))
                    try:
                        if create_only:
                            try:
                                await sftp.link(temporary, destination)
                                atomic_method = "hardlink"
                            except asyncssh.SFTPOpUnsupported:
                                await sftp.rename(temporary, destination)
                                atomic_method = "rename"
                        elif existing is None:
                            await sftp.rename(temporary, destination)
                            atomic_method = "rename"
                        else:
                            await sftp.posix_rename(temporary, destination)
                            atomic_method = "posix_rename"
                    except asyncssh.SFTPFileAlreadyExists as exc:
                        if existing is not None:
                            raise
                        raise GhosthandError(
                            "TARGET_EXISTS", "Destination already exists"
                        ) from exc
                    except asyncssh.SFTPFailure as exc:
                        if existing is None:
                            with suppress(*_MISSING_PATH):
                                await sftp.lstat(destination)
                                raise GhosthandError(
                                    "TARGET_EXISTS", "Destination already exists"
                                ) from exc
                        raise
                    except asyncssh.SFTPOpUnsupported as exc:
                        raise GhosthandError(
                            "ATOMIC_UNSUPPORTED",
                            "Server does not support the required atomic write operation",
                        ) from exc
                    created = atomic_method == "hardlink"
                finally:
                    if created:
                        with suppress(asyncssh.SFTPError):
                            await sftp.remove(temporary)

            return {
                "bytes_written": len(data),
                "sha256": sha256(data).hexdigest(),
                "atomic_method": atomic_method,
                **details,
            }


def _summarize_result(name: str, payload: dict[str, Any]) -> str:
    if name in ("ssh_exec", "ssh_sudo_exec"):
        return (
            f"target={payload['target']} cwd={payload['cwd']} "
            f"exit_code={payload['exit_code']} process_state={payload['process_state']} "
            f"timed_out={payload['timed_out']} duration_ms={payload['duration_ms']}"
        )
    if name == "ssh_search":
        return (
            f"target={payload['target']} path={payload['path']} "
            f"matches={len(payload['matches'])} truncated={payload['truncated']} "
            f"exit_code={payload['exit_code']}"
        )
    if name == "ssh_read_file":
        return (
            f"target={payload['target']} path={payload['path']} "
            f"total_lines={payload['total_lines']} sha256={payload['sha256']} "
            f"content_truncated={payload['content_truncated']}"
        )
    if name == "ssh_write_file":
        return (
            f"target={payload['target']} path={payload['path']} "
            f"bytes_written={payload['bytes_written']} sha256={payload['sha256']} "
            f"atomic_method={payload['atomic_method']}"
        )
    return json.dumps(payload, ensure_ascii=False)


class GhosthandMCP(FastMCP):
    def __init__(self, project: SSHProject, **kwargs: Any):
        self.project = project
        super().__init__("ghosthand-mcp", **kwargs)

    async def call_tool(self, name: str, arguments: dict[str, Any]):  # type: ignore[override]
        try:
            result = await super().call_tool(name, arguments)
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, GhosthandError):
                payload = cause.payload()
            elif isinstance(cause, ValidationError):
                path_param = {"ssh_exec": "cwd", "ssh_sudo_exec": "cwd", "ssh_search": "sub_path"}.get(
                    name, "rel_path"
                )
                location = "cwd" if path_param == "cwd" else "path"
                path = arguments.get(
                    path_param, "." if path_param != "rel_path" else None
                )
                details = self.project._request_details(
                    location, path if isinstance(path, str) else None, load=True
                )
                details["fields"] = [
                    list(error["loc"]) for error in cause.errors(include_input=False)
                ]
                payload = GhosthandError(
                    "INVALID_ARGUMENT", "Invalid tool arguments", **details
                ).payload()
            else:
                raise
            return CallToolResult(
                content=[
                    TextContent(
                        type="text", text=json.dumps(payload, ensure_ascii=False)
                    )
                ],
                structuredContent=payload,
                isError=True,
            )

        if not isinstance(result, tuple) or not isinstance(result[1], dict):
            return result
        payload = result[1]
        cfg = self.project.__dict__.get("settings")
        compat_full = cfg.compat_full_content if cfg is not None else False
        summary = (
            json.dumps(payload, ensure_ascii=False)
            if compat_full
            else _summarize_result(name, payload)
        )
        return CallToolResult(
            content=[TextContent(type="text", text=summary)],
            structuredContent=payload,
            isError=name == "ssh_sudo_exec" and "error_code" in payload,
        )


def create_server(project: SSHProject | None = None) -> FastMCP:
    target = project if project is not None else SSHProject()

    @asynccontextmanager
    async def lifespan(_server: FastMCP):
        try:
            yield
        finally:
            await target._close()

    tools = []
    functions = [
        target.ssh_exec,
        target.ssh_search,
        target.ssh_read_file,
        target.ssh_write_file,
    ]
    if target.sudo_enabled:
        functions.append(target.ssh_sudo_exec)
    for fn in functions:
        tool = Tool.from_function(fn)
        model = tool.fn_metadata.arg_model
        model.model_config["extra"] = "forbid"
        model.model_rebuild(force=True)
        tool.parameters = model.model_json_schema(by_alias=True)
        tools.append(tool)
    return GhosthandMCP(target, tools=tools, lifespan=lifespan)


if __name__ == "__main__":
    logging.basicConfig(
        level=(os.environ.get("SSH_MCP_LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    level = logging.getLogger().getEffectiveLevel()
    asyncssh.set_log_level(
        level if level == logging.DEBUG else max(level, logging.WARNING)
    )
    create_server().run(transport="stdio")
