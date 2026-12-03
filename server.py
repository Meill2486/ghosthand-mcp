"""Lightweight AsyncSSH MCP Server for Windows local agents targeting Linux hosts."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
from pathlib import Path, PurePosixPath
from stat import S_IMODE
from time import monotonic
from typing import Any, TypeVar
from uuid import uuid4

import asyncssh
from asyncssh.constants import FILEXFER_TYPE_DIRECTORY, FILEXFER_TYPE_REGULAR
from dotenv import dotenv_values
from mcp.server.fastmcp import FastMCP

logger = logging.getLogger("ghosthand-mcp")

T = TypeVar("T")
OUTPUT_LIMIT = 20_000
_RECONNECT_ERRORS = (
    asyncssh.ConnectionLost,
    asyncssh.DisconnectError,
    asyncssh.ChannelOpenError,
    asyncssh.SFTPConnectionLost,
    asyncssh.SFTPNoConnection,
    ConnectionError,
)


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

    @classmethod
    def from_env(cls, cwd: Path | None = None) -> Settings:
        base_dir = cwd or Path.cwd()
        project_values: dict[str, str] = {}
        for filename in (".ghosthand.env", ".env"):
            env_path = base_dir / filename
            if env_path.is_file():
                for name, value in dotenv_values(
                    env_path, encoding="utf-8", interpolate=False
                ).items():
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
            raise ValueError(
                f"Missing required SSH configuration: {', '.join(missing)}. "
                "Set them via environment variables or .ghosthand.env / .env "
                "in the current project directory"
            )
        if not root.startswith("/") or "\0" in root:
            raise ValueError(
                "REMOTE_PROJECT_ROOT must be an absolute POSIX path (e.g. /srv/project)"
            )

        port = int(get("SSH_PORT") or "22")
        if not 1 <= port <= 65535:
            raise ValueError("SSH_PORT must be between 1 and 65535")

        keepalive_interval = int(get("SSH_KEEPALIVE_INTERVAL") or "30")
        if keepalive_interval < 0:
            raise ValueError("SSH_KEEPALIVE_INTERVAL must be >= 0")

        max_concurrent_exec = int(get("SSH_MAX_CONCURRENT_EXEC") or "4")
        if max_concurrent_exec < 1:
            raise ValueError("SSH_MAX_CONCURRENT_EXEC must be >= 1")

        output_limit = int(get("SSH_MAX_OUTPUT_CHARS") or str(OUTPUT_LIMIT))
        if output_limit < 100:
            raise ValueError("SSH_MAX_OUTPUT_CHARS must be >= 100")

        known_hosts = get("SSH_KNOWN_HOSTS").strip() or "~/.ssh/known_hosts"
        key = get("SSH_KEY_PATH").strip()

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
        )


class SSHProject:
    """Single multiplexed AsyncSSH connection + persistent SFTP channel scoped to REMOTE_PROJECT_ROOT."""

    def __init__(self, settings: Settings | None = None):
        if settings is not None:
            self.settings = settings
        self._connection_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._connection: asyncssh.SSHClientConnection | None = None
        self._sftp: asyncssh.SFTPClient | None = None
        self._root: PurePosixPath | None = None

    @cached_property
    def settings(self) -> Settings:
        return Settings.from_env()

    @cached_property
    def _exec_slots(self) -> asyncio.Semaphore:
        return asyncio.Semaphore(self.settings.max_concurrent_exec)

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
    ) -> AsyncIterator[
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
                connection = await asyncssh.connect(cfg.host, **connect_kwargs)
                self._connection = connection
                try:
                    self._sftp = await connection.start_sftp_client()
                    self._root = PurePosixPath(await self._sftp.realpath(str(cfg.root)))
                    if not self._root.is_absolute() or not await self._sftp.isdir(
                        str(self._root)
                    ):
                        raise ValueError(
                            "REMOTE_PROJECT_ROOT must resolve to a directory"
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
            raise ValueError(
                "Expected a relative POSIX path within REMOTE_PROJECT_ROOT without '..'"
            )
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(
                "Expected a relative POSIX path within REMOTE_PROJECT_ROOT without '..'"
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
            raise ValueError("Path resolves outside REMOTE_PROJECT_ROOT")
        return resolved

    async def _run(
        self,
        connection: asyncssh.SSHClientConnection,
        command: str,
        cwd: PurePosixPath,
        timeout: int,
    ) -> dict[str, Any]:
        limit = self.settings.output_limit
        stdout: list[str] = []
        stderr: list[str] = []

        async def drain(reader: asyncssh.SSHReader, output: list[str]) -> None:
            remaining = limit + 1
            while chunk := await reader.read(8192):
                if remaining:
                    output.append(chunk[:remaining])
                    remaining -= len(output[-1])

        process = None

        async def run() -> int | None:
            nonlocal process
            process = await connection.create_process(
                f"cd -P {shlex.quote(str(cwd))} || exit; {command}",
                request_pty=False,
                encoding="utf-8",
                errors="replace",
            )
            process.stdin.write_eof()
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

        async with self._exec_slots:
            started = monotonic()
            timed_out = False
            try:
                exit_code = await asyncio.wait_for(run(), timeout)
            except asyncio.TimeoutError:
                exit_code = None
                timed_out = True
            finally:
                if process is not None:
                    process.close()

        out, err = "".join(stdout), "".join(stderr)
        return {
            "exit_code": exit_code,
            "stdout": out[:limit],
            "stderr": err[:limit],
            "stdout_truncated": len(out) > limit,
            "stderr_truncated": len(err) > limit,
            "duration_ms": round((monotonic() - started) * 1000),
            "timed_out": timed_out,
        }

    async def ssh_exec(
        self, command: str, cwd: str = ".", timeout: int = 30
    ) -> dict[str, Any]:
        """Run a non-interactive shell command from a project-relative directory."""
        path = self._relative(cwd)
        if timeout < 1 or not command.strip() or "\0" in command:
            raise ValueError("Provide a nonempty command and a positive timeout")
        async with self._session() as (connection, sftp, root):
            directory = await self._resolve(sftp, root, path)
            if not await sftp.isdir(str(directory)):
                raise ValueError("cwd must be a directory")
            return await self._run(connection, command, directory, timeout)

    async def ssh_search(
        self, pattern: str, sub_path: str = ".", max_results: int = 50
    ) -> dict[str, Any]:
        """Search literal text within a project path using rg, falling back to git grep or grep."""
        path = self._relative(sub_path)
        if not pattern or "\0" in pattern or "\n" in pattern or max_results < 1:
            raise ValueError(
                "Provide a nonempty single-line pattern and a positive max_results"
            )
        needle = shlex.quote(pattern)

        async def _op(
            connection: asyncssh.SSHClientConnection,
            sftp: asyncssh.SFTPClient,
            root: PurePosixPath,
        ) -> dict[str, Any]:
            resolved = await self._resolve(sftp, root, path)
            if (await sftp.stat(str(resolved))).type not in (
                FILEXFER_TYPE_REGULAR,
                FILEXFER_TYPE_DIRECTORY,
            ):
                raise ValueError("sub_path must be a regular file or directory")
            rel = str(resolved.relative_to(root))
            target = shlex.quote("." if rel == "." else f"./{rel}")
            command = (
                "if command -v rg >/dev/null 2>&1; then "
                f"rg --no-config --color=never -n -H -F -- {needle} {target}; "
                "elif command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
                f"git grep --no-color -n -F -e {needle} -- {target}; "
                "else "
                f"grep -rnHIF -- {needle} {target}; "
                "fi"
            )
            return await self._run(connection, command, root, timeout=30)

        result = await self._run_idempotent(_op)
        output = result.pop("stdout")
        matches = output.splitlines()
        truncated = result.pop("stdout_truncated")
        if truncated and matches and not output.endswith("\n"):
            matches.pop()
        result["matches"] = matches[:max_results]
        result["truncated"] = truncated or len(matches) > max_results
        return result

    async def ssh_read_file(
        self, rel_path: str, start_line: int = 1, end_line: int = 200
    ) -> dict[str, Any]:
        """Read a 1-based inclusive line range and return full-file sha256 and total line count."""
        path = self._relative(rel_path)
        if start_line < 1 or end_line < start_line:
            raise ValueError("Expected 1 <= start_line <= end_line")

        async def _op(
            _connection: asyncssh.SSHClientConnection,
            sftp: asyncssh.SFTPClient,
            root: PurePosixPath,
        ) -> bytes:
            resolved = str(await self._resolve(sftp, root, path))
            if not await sftp.isfile(resolved):
                raise ValueError("rel_path must be a regular file")
            async with sftp.open(resolved, "rb") as file:
                data = await file.read()
            return data.encode("utf-8") if isinstance(data, str) else bytes(data)

        raw_bytes = await self._run_idempotent(_op)
        lines = raw_bytes.splitlines(keepends=True)
        return {
            "content": b"".join(lines[start_line - 1 : end_line]).decode(
                "utf-8", errors="replace"
            ),
            "total_lines": len(lines),
            "sha256": sha256(raw_bytes).hexdigest(),
        }

    async def _atomic_replace(
        self,
        sftp: asyncssh.SFTPClient,
        temporary: str,
        destination: str,
        existed: bool,
    ) -> str:
        if not existed:
            await sftp.rename(temporary, destination)
            return "rename"
        try:
            await sftp.posix_rename(temporary, destination)
            return "posix_rename"
        except asyncssh.SFTPOpUnsupported:
            # Fallback for SFTP servers lacking posix-rename@openssh.com: swap via temporary backup.
            backup = f"{destination}.bak.{uuid4().hex[:8]}"
            await sftp.rename(destination, backup)
            try:
                await sftp.rename(temporary, destination)
            except Exception:
                with suppress(Exception):
                    await sftp.rename(backup, destination)
                raise
            with suppress(Exception):
                await sftp.remove(backup)
            return "rename_fallback"

    async def _ensure_parent_dir(
        self,
        sftp: asyncssh.SFTPClient,
        root: PurePosixPath,
        rel_parent: PurePosixPath,
    ) -> PurePosixPath:
        """Resolve an existing parent directory within root, or create missing segments safely."""
        try:
            return await self._resolve(sftp, root, rel_parent)
        except asyncssh.SFTPNoSuchFile:
            current = root
            for part in rel_parent.parts:
                if part in ("", "."):
                    continue
                next_path = current / part
                try:
                    attrs = await sftp.lstat(str(next_path))
                    if attrs.type != FILEXFER_TYPE_DIRECTORY:
                        raise ValueError("Parent path component is not a directory")
                except asyncssh.SFTPNoSuchFile:
                    await sftp.mkdir(str(next_path))
                current = next_path
            return await self._resolve(sftp, root, rel_parent)

    async def ssh_write_file(
        self,
        rel_path: str,
        content: str,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Write UTF-8 atomically with optional SHA-256 conflict protection."""
        path = self._relative(rel_path)
        if path == PurePosixPath("."):
            raise ValueError("rel_path must name a file")
        data = content.encode("utf-8")

        async with self._write_lock, self._session() as (_, sftp, root):
            parent = await self._ensure_parent_dir(sftp, root, path.parent)
            destination = str(parent / path.name)
            try:
                existing = await sftp.lstat(destination)
            except asyncssh.SFTPNoSuchFile:
                existing = None

            if existing is not None and existing.type != FILEXFER_TYPE_REGULAR:
                raise ValueError("Existing destination must be a regular file")
            if expected_sha256 is not None:
                if existing is None:
                    raise ValueError("SHA-256 conflict: destination does not exist")
                async with sftp.open(destination, "rb") as file:
                    raw = await file.read()
                current_bytes = (
                    raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
                )
                if sha256(current_bytes).hexdigest() != expected_sha256:
                    raise ValueError("SHA-256 conflict: destination has changed")

            temporary = str(parent / f".ssh-mcp-{uuid4().hex}.tmp")
            created = False
            try:
                async with sftp.open(
                    temporary, "xb", attrs=asyncssh.SFTPAttrs(permissions=0o600)
                ) as file:
                    created = True
                    if await file.write(data) != len(data):
                        raise OSError("Incomplete SFTP write")
                if existing is not None and existing.permissions is not None:
                    with suppress(asyncssh.SFTPOpUnsupported):
                        await sftp.chmod(temporary, S_IMODE(existing.permissions))
                atomic_method = await self._atomic_replace(
                    sftp, temporary, destination, existing is not None
                )
                created = False
            finally:
                if created:
                    with suppress(asyncssh.SFTPError):
                        await sftp.remove(temporary)

        return {
            "bytes_written": len(data),
            "sha256": sha256(data).hexdigest(),
            "atomic_method": atomic_method,
        }


def create_server(project: SSHProject | None = None) -> FastMCP:
    target = project if project is not None else SSHProject()

    @asynccontextmanager
    async def lifespan(_server: FastMCP):
        try:
            yield
        finally:
            await target._close()

    server = FastMCP("ghosthand-mcp", lifespan=lifespan)
    for tool in (
        target.ssh_exec,
        target.ssh_search,
        target.ssh_read_file,
        target.ssh_write_file,
    ):
        server.add_tool(tool)
    return server


if __name__ == "__main__":
    logging.basicConfig(
        level=(os.environ.get("SSH_MCP_LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    create_server().run(transport="stdio")
