from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from functools import cached_property
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal, TypeVar
from uuid import uuid4

import anyio
import asyncssh
from pydantic import Field

from . import remote_exec, remote_files, remote_jobs, sudo
from .errors import MISSING_PATH, RECONNECT_ERRORS, GhosthandError
from .exec_output import OUTPUT_PAGE_CHARS, OutputCache
from .settings import Settings
from .ssh_config import Endpoint

logger = logging.getLogger("ghosthand-mcp")

T = TypeVar("T")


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
        self._jumps: list[asyncssh.SSHClientConnection] = []
        self._sftp: asyncssh.SFTPClient | None = None
        self._root: PurePosixPath | None = None
        self.outputs = OutputCache()
        self._job_logs: dict[str, bytes] = {}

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
        except MISSING_PATH + (asyncssh.SFTPNotADirectory,) as exc:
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
        except RECONNECT_ERRORS + (asyncssh.ChannelOpenError,) as exc:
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
        connections, self._jumps = self._jumps, []
        if connection is not None:
            connections.append(connection)
        connections.reverse()
        with anyio.CancelScope(shield=True):
            if sftp is not None:
                with suppress(Exception):
                    sftp.exit()
            for conn in connections:
                with suppress(Exception):
                    conn.close()
            if sftp is not None:
                with suppress(Exception):
                    await sftp.wait_closed()
            for conn in connections:
                with suppress(Exception):
                    await conn.wait_closed()

    async def _connect(
        self, endpoint: Endpoint, *, target: bool
    ) -> asyncssh.SSHClientConnection:
        cfg = self.settings
        connect_kwargs: dict[str, Any] = {
            "port": endpoint.port,
            "username": endpoint.user,
            "known_hosts": cfg.known_hosts,
            "client_keys": () if endpoint.keys is None else list(endpoint.keys) or None,
            "config": None,
            "agent_forwarding": False,
            "x11_forwarding": False,
            "gss_kex": False,
            "x509_trusted_certs": None,
            "keepalive_interval": cfg.keepalive_interval,
            "connect_timeout": 15,
        }
        if self._jumps:
            connect_kwargs["tunnel"] = self._jumps[-1]
        if target:
            if cfg.key_passphrase:
                connect_kwargs["passphrase"] = cfg.key_passphrase
            if cfg.password:
                connect_kwargs["password"] = cfg.password
        logger.info(
            "Connecting AsyncSSH to %s@%s:%d",
            endpoint.user,
            endpoint.host,
            endpoint.port,
        )
        try:
            if endpoint.port != 22:
                # AsyncSSH normally retries a missing port-specific key against port 22.
                connect_kwargs["known_hosts"] = asyncssh.read_known_hosts(
                    cfg.known_hosts
                )._match
            return await asyncssh.connect(endpoint.host, **connect_kwargs)
        except FileNotFoundError as exc:
            raise GhosthandError(
                "CONFIG_INVALID",
                "SSH known_hosts or key file does not exist",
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
            raise GhosthandError("CONNECTION_FAILED", "SSH connection failed") from exc
        except ValueError as exc:
            raise GhosthandError(
                "CONFIG_INVALID", "SSH connection configuration is invalid"
            ) from exc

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
                target = Endpoint(
                    cfg.host,
                    cfg.user,
                    cfg.port,
                    (cfg.key,) if cfg.key else cfg.identity_files,
                )
                try:
                    for jump in cfg.jumps:
                        self._jumps.append(await self._connect(jump, target=False))
                    self._connection = await self._connect(target, target=True)
                    self._sftp = await self._connection.start_sftp_client()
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
        except RECONNECT_ERRORS:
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
            except RECONNECT_ERRORS as exc:
                if attempt == 1:
                    raise
                logger.warning("SSH session lost (%s); reconnecting", exc)
        raise RuntimeError("Unreachable")

    async def ssh_exec(
        self, command: str, cwd: str = ".", timeout: int = 30
    ) -> dict[str, Any]:
        """Run a non-interactive shell command; use ssh_output when an output_id is returned."""
        async with self._request("cwd", cwd) as details:
            return await remote_exec.execute(self, details, command, cwd, timeout)

    async def ssh_job_start(self, command: str, cwd: str = ".") -> dict[str, Any]:
        """Explicitly start a persistent background shell job. Never retry automatically."""
        async with self._request("cwd", cwd) as details:
            return await remote_jobs.perform(
                self._session(),
                self.settings,
                details,
                "start",
                uuid4().hex,
                command=command,
                cwd=cwd,
            )

    async def ssh_job_status(
        self, job_id: str, offset: int = 0, length: int = OUTPUT_PAGE_CHARS
    ) -> dict[str, Any]:
        """Read job state and merged redacted log by character offset. Poll using next_offset."""
        async with self._request("job_id", job_id) as details:
            return await remote_jobs.perform(
                self._session(),
                self.settings,
                details,
                "status",
                job_id,
                log_prefixes=self._job_logs,
                offset=offset,
                length=length,
            )

    async def ssh_job_kill(self, job_id: str) -> dict[str, Any]:
        """Request verified group termination. Check status after uncertain delivery."""
        async with self._request("job_id", job_id) as details:
            return await remote_jobs.perform(
                self._session(), self.settings, details, "kill", job_id
            )

    async def ssh_output(
        self,
        output_id: str,
        stream: Literal["stdout", "stderr"] = "stdout",
        offset: int = 0,
        length: int = OUTPUT_PAGE_CHARS,
    ) -> dict[str, Any]:
        """Read cached ssh_exec output by stream and character offset; follow next_offset."""
        async with self._request("output_id", output_id) as details:
            page = self.outputs.page(
                output_id, stream, offset, length, self.settings.output_limit
            )
            return {**details, **page}

    async def ssh_sudo_exec(
        self, argv: list[str], cwd: str = ".", timeout: int = 30
    ) -> dict[str, Any]:
        async with self._request("cwd", cwd) as details:
            return await sudo.execute(self, details, argv, cwd, timeout)

    async def ssh_search(
        self,
        pattern: str,
        sub_path: str = ".",
        max_results: int = 50,
        include_hidden: bool = False,
    ) -> dict[str, Any]:
        """Search literal text. Include hidden files on request while honoring ignore rules."""
        async with self._request("path", sub_path) as details:
            return await remote_exec.search(
                self, details, pattern, sub_path, max_results, include_hidden
            )

    async def ssh_ls(
        self, rel_path: str = ".", max_entries: int = 100
    ) -> dict[str, Any]:
        """List immediate SFTP directory entries with project-relative paths and types."""
        async with self._request("path", rel_path) as details:
            return await remote_files.list_directory(
                self, details, rel_path, max_entries
            )

    async def ssh_read_file(
        self, rel_path: str, start_line: int = 1, end_line: int = 200
    ) -> dict[str, Any]:
        """Read a 1-based inclusive range with capped content and full-file SHA-256 and line count."""
        async with self._request("path", rel_path) as details:
            return await remote_files.read_file(
                self, details, rel_path, start_line, end_line
            )

    async def ssh_write_file(
        self,
        rel_path: str,
        content: str,
        expected_sha256: str | None = None,
        create_only: bool = False,
    ) -> dict[str, Any]:
        """Write UTF-8 atomically with optional SHA-256 or create-only protection."""
        async with self._request("path", rel_path) as details:
            return await remote_files.update_file(
                self,
                details,
                rel_path,
                content.encode("utf-8"),
                expected_sha256,
                create_only,
            )

    async def ssh_patch_file(
        self,
        rel_path: str,
        edits: Annotated[list[remote_files.TextEdit], Field(min_length=1)],
        expected_sha256: str,
    ) -> dict[str, Any]:
        """Atomically apply ordered unique text replacements to an existing UTF-8 file matching the required SHA-256."""
        async with self._request("path", rel_path) as details:
            return await remote_files.update_file(
                self, details, rel_path, edits, expected_sha256, False
            )
