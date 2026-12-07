from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import anyio

from . import sudo_prompt
from .errors import RECONNECT_ERRORS, GhosthandError
from .exec_output import TerminalOutputBuffer, collect_streams
from .remote_exec import with_exec_details
from .remote_files import relative_path, resolve_path

if TYPE_CHECKING:
    from .project import SSHProject


async def _approve_sudo(review: dict[str, Any]) -> bytes:
    if os.name != "nt":
        raise GhosthandError(
            "APPROVAL_UNAVAILABLE", "An interactive Windows desktop is required"
        )
    script = Path(sudo_prompt.__file__).resolve()
    try:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            str(script),
            cwd=script.parent,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError:
        raise GhosthandError(
            "APPROVAL_UNAVAILABLE", "Could not open the local password dialog"
        ) from None
    try:
        data, _ = await asyncio.wait_for(
            child.communicate(
                json.dumps(review, ensure_ascii=True, indent=2).encode("ascii")
            ),
            timeout=sudo_prompt.TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        raise GhosthandError(
            "APPROVAL_TIMEOUT", "The 120-second approval period expired"
        ) from None
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
            with anyio.CancelScope(shield=True):
                await child.wait()
    if child.returncode == sudo_prompt.CANCELLED_EXIT_CODE:
        raise GhosthandError("APPROVAL_CANCELLED", "User cancelled sudo approval")
    if child.returncode == 3:
        raise GhosthandError(
            "APPROVAL_TIMEOUT", "The 120-second approval period expired"
        )
    if child.returncode != 0 or not sudo_prompt.valid_password(data):
        raise GhosthandError(
            "APPROVAL_UNAVAILABLE", "Local password dialog unavailable or invalid"
        )
    return data


async def execute(
    project: SSHProject,
    details: dict[str, Any],
    argv: list[str],
    cwd: str,
    timeout: int,
) -> dict[str, Any]:
    details["process_state"] = "not_started"
    if not project.sudo_enabled:
        raise GhosthandError("SUDO_DISABLED", "Desktop sudo approval is disabled")
    path = relative_path(cwd)
    if (
        timeout < 1
        or not argv
        or not argv[0].startswith("/")
        or any("\0" in arg for arg in argv)
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "Provide absolute executable argv and a positive timeout",
        )
    if project._sudo_slot.locked():
        raise GhosthandError("SUDO_BUSY", "Another sudo request is pending")
    async with project._sudo_slot, project._session() as (connection, sftp, root):
        directory = str(await resolve_path(sftp, root, path))
        details["cwd"] = directory
        if not await sftp.isdir(directory):
            raise GhosthandError("PATH_NOT_FOUND", "cwd must be a directory")
        password = await _approve_sudo(
            {
                "host": project.settings.host,
                "port": project.settings.port,
                "user": project.settings.user,
                "run_as": "root",
                "cwd": directory,
                "argv": argv,
                "timeout_seconds": timeout,
            }
        )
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
        launch = shlex.join(
            [
                "/usr/bin/env",
                "-i",
                "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
                "/usr/bin/sudo",
                "-k",
                "-S",
                "-p",
                auth,
                "-u",
                "root",
                "--",
                "/bin/dash",
                "-c",
                gate,
                "ghosthand",
                directory,
                ready,
                release,
                *argv,
            ]
        )
        stdout = TerminalOutputBuffer(project.settings.output_limit)
        stderr = TerminalOutputBuffer(project.settings.output_limit)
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
                if not char or not any(
                    marker.startswith(prefix) for marker in expected
                ):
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
            return await collect_streams(process, stdout, stderr)

        started = monotonic()
        timed_out = False
        try:
            try:
                code = await asyncio.wait_for(run(), timeout)
            finally:
                stdout.append("", final=True)
                stderr.append("", final=True)
        except asyncio.TimeoutError:
            timed_out, code = True, None
        except RECONNECT_ERRORS:
            details.update(
                exit_code=None,
                stdout=stdout.display(),
                stderr=stderr.display(),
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
        return with_exec_details(result, details)
