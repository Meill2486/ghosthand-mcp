from __future__ import annotations

import json
import re
import shlex
from contextlib import AbstractAsyncContextManager
from pathlib import Path, PurePosixPath
from typing import Any

import asyncssh

from .errors import GhosthandError
from .exec_output import OUTPUT_PAGE_CHARS, RedactedOutputBuffer
from .linux_job import LOG_LIMIT
from .remote_files import relative_path, resolve_path
from .settings import Settings


async def perform(
    session: AbstractAsyncContextManager[
        tuple[asyncssh.SSHClientConnection, asyncssh.SFTPClient, PurePosixPath]
    ],
    settings: Settings,
    details: dict[str, Any],
    action: str,
    job_id: str,
    *,
    log_prefixes: dict[str, bytes] | None = None,
    command: str = "",
    cwd: str = ".",
    offset: int = 0,
    length: int = OUTPUT_PAGE_CHARS,
) -> dict[str, Any]:
    if not re.fullmatch("[0-9a-f]{32}", job_id) or offset < 0 or length < 1:
        raise GhosthandError("INVALID_ARGUMENT", "Invalid job ID or log range")
    if action == "start" and (not command.strip() or "\0" in command):
        raise GhosthandError("INVALID_ARGUMENT", "Provide a nonempty shell command")
    path = relative_path(cwd)
    if action == "start":
        settings.check_command(command)
    details["job_id"] = job_id
    async with session as (connection, sftp, root):
        request = {"action": action, "job_id": job_id, "root": str(root)}
        if action == "start":
            directory = await resolve_path(sftp, root, path)
            if not await sftp.isdir(str(directory)):
                raise GhosthandError("PATH_NOT_FOUND", "cwd must be a directory")
            details["cwd"] = str(directory)
            request.update(command=command, cwd=str(directory))
        source = Path(__file__).with_name("linux_job.py").read_text(encoding="utf-8")
        reply = await connection.run(
            "python3 -I -c " + shlex.quote(source),
            input=json.dumps(request),
            encoding="utf-8",
            timeout=15,
        )
        if reply.exit_status != 0 or not isinstance(reply.stdout, str):
            raise GhosthandError(
                "JOB_UNAVAILABLE", "Job helper failed; check status before retrying"
            )
        try:
            result = json.loads(reply.stdout)
        except ValueError as exc:
            raise GhosthandError(
                "JOB_UNAVAILABLE", "Invalid job helper response"
            ) from exc
        if result.get("error"):
            raise GhosthandError("JOB_NOT_FOUND", "Job ID is unknown or expired")
        if action == "status":
            assert log_prefixes is not None
            log_path = str(result.pop("log_path"))
            size = min(result.pop("log_size"), LOG_LIMIT + 1)
            raw = log_prefixes.get(log_path, b"")
            if len(raw) < size:
                async with sftp.open(log_path, "rb", encoding=None) as log:
                    raw += await log.read(size - len(raw), offset=len(raw))
            # Another poll may have finished a longer read of this append-only log.
            raw = max(raw, log_prefixes.pop(log_path, b""), key=len)
            if len(log_prefixes) >= 8:
                del log_prefixes[next(iter(log_prefixes))]
            log_prefixes[log_path] = raw
            truncated = len(raw) > LOG_LIMIT
            text = raw[:LOG_LIMIT].decode("utf-8", "replace")
            if result["state"] in ("running", "lost") and not truncated:
                # Publish complete lines so later bytes cannot change a page already read.
                text = text[: max(text.rfind("\n"), text.rfind("\r")) + 1]
            output = RedactedOutputBuffer(LOG_LIMIT * 4)
            output.append(text, final=True)
            content = output.display()
            if offset > len(content):
                raise GhosthandError("INVALID_ARGUMENT", "Offset exceeds available log")
            page = content[
                offset : offset + min(length, OUTPUT_PAGE_CHARS, settings.output_limit)
            ]
            result.update(
                content=page,
                offset=offset,
                next_offset=offset + len(page),
                available_chars=len(content),
                log_truncated=truncated,
            )
        return {**details, **result}
