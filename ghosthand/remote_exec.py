from __future__ import annotations

import asyncio
import shlex
from contextlib import suppress
from pathlib import PurePosixPath
from time import monotonic
from typing import TYPE_CHECKING, Any

import anyio
import asyncssh
from asyncssh.constants import FILEXFER_TYPE_DIRECTORY, FILEXFER_TYPE_REGULAR

from .errors import GhosthandError
from .exec_output import OutputBuffer, PagedOutputBuffer, collect_streams
from .remote_files import relative_path, resolve_path

if TYPE_CHECKING:
    from .project import SSHProject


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


async def run_command(
    project: SSHProject,
    connection: asyncssh.SSHClientConnection,
    command: str,
    cwd: PurePosixPath,
    timeout: int,
    *,
    search: bool = False,
) -> dict[str, Any]:
    limit = project.settings.output_limit
    streams = (
        None
        if search
        else {
            "stdout": PagedOutputBuffer(limit),
            "stderr": PagedOutputBuffer(limit),
        }
    )
    stdout = OutputBuffer(limit) if streams is None else streams["stdout"]
    stderr = OutputBuffer(limit) if streams is None else streams["stderr"]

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
        return await collect_streams(process, stdout, stderr)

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

    async with project._exec_slots:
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

    if streams is not None:
        for stream in streams.values():
            stream.append("", final=True)

    result = {
        "exit_code": exit_code,
        "stdout": stdout.head if search else stdout.display(),
        "stderr": stderr.display(),
        "stdout_truncated": stdout.total > limit,
        "stderr_truncated": stderr.total > limit,
        "duration_ms": round((monotonic() - started) * 1000),
        "timed_out": timed_out,
        "process_state": state,
    }
    if streams is not None and (stdout.total > limit or stderr.total > limit):
        result["output_id"] = project.outputs.store(streams)
    return result


def with_exec_details(
    result: dict[str, Any], details: dict[str, Any]
) -> dict[str, Any]:
    payload = {**result, **details}
    if result["timed_out"]:
        payload["error_code"] = "TIMEOUT"
    return payload


async def execute(
    project: SSHProject,
    details: dict[str, Any],
    command: str,
    cwd: str,
    timeout: int,
) -> dict[str, Any]:
    path = relative_path(cwd)
    if timeout < 1 or not command.strip() or "\0" in command:
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "Provide a nonempty command and a positive timeout",
        )
    project.settings.check_command(command)
    async with project._session() as (connection, sftp, root):
        details["cwd"] = str(root / path)
        directory = await resolve_path(sftp, root, path)
        details["cwd"] = str(directory)
        if not await sftp.isdir(str(directory)):
            raise GhosthandError("PATH_NOT_FOUND", "cwd must be a directory")
        result = await run_command(project, connection, command, directory, timeout)
    return with_exec_details(result, details)


async def search(
    project: SSHProject,
    details: dict[str, Any],
    pattern: str,
    sub_path: str,
    max_results: int,
    include_hidden: bool,
) -> dict[str, Any]:
    path = relative_path(sub_path)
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
        resolved = await resolve_path(sftp, root, path)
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
        return await run_command(
            project, connection, command, root, timeout=30, search=True
        )

    result = await project._run_idempotent(_op)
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
        if line.isdecimal() and "\\" not in filename and "\ufffd" not in filename:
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
    return with_exec_details(result, details)
