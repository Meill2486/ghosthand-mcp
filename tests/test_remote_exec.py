# pyright: standard
import asyncio
import os
import shlex
import shutil
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import cast

import anyio
import asyncssh
import pytest
from asyncssh.constants import FILEXFER_TYPE_REGULAR
from mcp.types import CallToolResult

from ghosthand.mcp_server import create_server
from ghosthand.project import SSHProject
from ghosthand.remote_exec import run_command
from ghosthand.settings import OUTPUT_LIMIT, Settings


async def test_exec_captures_independent_streams_and_quotes_cwd(
    remote, process, remote_root
):
    project, _, connection, _ = remote
    running = process("start:" + "x" * OUTPUT_LIMIT + ":end", "diagnostic", 7)
    connection.create_process.side_effect = None
    connection.create_process.return_value = running
    cwd = "it's here"
    result = await project.ssh_exec("work; more", cwd=cwd)
    assert result["exit_code"] == 7
    assert result["process_state"] == "exited"
    assert result["stderr"] == "diagnostic"
    assert not result["stderr_truncated"]
    assert not result["timed_out"]
    assert result["stdout_truncated"]
    assert len(result["stdout"]) == OUTPUT_LIMIT
    before, marker, after = result["stdout"].split("\n")
    assert before.startswith("start:") and after.endswith(":end")
    assert f"{OUTPUT_LIMIT + 10 - len(before + after)} characters omitted" in marker
    assert result["cwd"] == f"{remote_root}/{cwd}"
    assert result["request_id"]
    assert result["target"] == "developer@example.com:22"
    command = connection.create_process.call_args.args[0]
    assert command.startswith(
        f"cd -P {shlex.quote(f'{remote_root}/{cwd}')} || exit; exec setsid --wait "
    )
    assert shlex.split(command)[-1] == "work; more"
    running.stdin.write.assert_called_once_with("start\n")
    running.stdin.write_eof.assert_called_once()
    running.close.assert_called_once()


@pytest.mark.parametrize(
    ("status", "state"),
    [(0, "terminated"), (1, "still_running"), (2, "unknown")],
)
async def test_exec_timeout_cancels_group_and_keeps_partial_output(
    remote, status, state, process
):
    project, _, connection, _ = remote
    running = process()

    async def stdout(_size):
        if running.stdout.read.await_count == 1:
            return "working\rpartial DB_PASS\x1b[0mWORD=synthetic\r"
        await asyncio.Event().wait()

    running.stdout.read.side_effect = stdout
    control = process(exit_code=status)
    connection.create_process.side_effect = [running, control]
    result = await project.ssh_exec("long-running", timeout=1)
    running.close.assert_called_once()
    assert result["exit_code"] is None
    assert result["timed_out"]
    assert result["error_code"] == "TIMEOUT"
    assert result["process_state"] == state
    assert result["request_id"]
    assert result["stdout"] == "partial DB_PASSWORD=[REDACTED]"
    control.close.assert_called_once()
    cancel = shlex.split(connection.create_process.call_args.args[0])
    assert cancel[-1] == "123"
    assert cancel[2].index("kill -TERM") < cancel[2].index("kill -KILL")


async def test_timeout_before_group_id_does_not_start_command(remote, process):
    project, _, connection, _ = remote
    running = process()

    async def await_group():
        await asyncio.Event().wait()

    running.stderr.readline.side_effect = await_group
    connection.create_process.side_effect = None
    connection.create_process.return_value = running
    result = await project.ssh_exec("long-running", timeout=1)
    assert result["timed_out"]
    assert result["process_state"] == "unknown"
    connection.create_process.assert_awaited_once()
    running.stdin.write.assert_not_called()
    running.close.assert_called_once()


@pytest.fixture
async def linux_shell(tmp_path):
    launcher = []
    if os.name == "nt":
        if not shutil.which("wsl.exe"):
            pytest.skip("process-group verification requires Linux or WSL")
        launcher = ["wsl.exe", "--exec"]

    async def spawn(command):
        return await asyncio.create_subprocess_exec(
            *launcher,
            "sh",
            "-c",
            command,
            cwd=tmp_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    check = await spawn(
        "command -v setsid >/dev/null && command -v git >/dev/null && pwd"
    )
    cwd, _ = await asyncio.wait_for(check.communicate(), 15)
    if check.returncode:
        pytest.skip("process-group verification requires Linux setsid and git")
    return spawn, cwd.decode().strip()


def shell_connection(spawn) -> asyncssh.SSHClientConnection:
    async def create_process(command, **_kwargs):
        proc = await spawn(command)

        def text_reader(reader):
            async def read(size):
                return (await reader.read(size)).decode()

            async def readline():
                return (await reader.readline()).decode()

            return SimpleNamespace(read=read, readline=readline)

        class Process:
            stdin = SimpleNamespace(
                write=lambda text: proc.stdin.write(text.encode()),
                write_eof=proc.stdin.close,
            )
            stdout = text_reader(proc.stdout)
            stderr = text_reader(proc.stderr)
            wait_closed = proc.wait
            close = proc.stdin.close

            @property
            def returncode(self):
                return proc.returncode

        return Process()

    # The local shell implements only the connection method used by run_command.
    return cast(
        asyncssh.SSHClientConnection, SimpleNamespace(create_process=create_process)
    )


async def test_exec_timeout_stops_real_linux_group_including_term_resistant_child(
    linux_shell, tmp_path
):
    spawn, cwd = linux_shell
    project = SSHProject(Settings("local", "test", PurePosixPath(cwd), "unused"))
    command = (
        "(trap '' TERM; while [ ! -e stop ]; do echo child >> child.log; sleep 0.05; done) & "
        "while [ ! -e stop ]; do echo parent >> parent.log; sleep 0.05; done"
    )
    try:
        result = await run_command(
            project, shell_connection(spawn), command, PurePosixPath(cwd), timeout=2
        )
        assert result["timed_out"]
        assert result["process_state"] == "terminated"
        paths = [tmp_path / "parent.log", tmp_path / "child.log"]
        contents = [path.read_bytes() for path in paths]
        assert all(contents)
        await asyncio.sleep(0.3)
        assert [path.read_bytes() for path in paths] == contents
    finally:
        (tmp_path / "stop").touch()


async def test_anyio_cancel_stops_running_linux_group(linux_shell, tmp_path):
    spawn, cwd = linux_shell
    project = SSHProject(Settings("local", "test", PurePosixPath(cwd), "unused"))
    heartbeat = tmp_path / "heartbeat"
    cancelled = False

    async def run():
        nonlocal cancelled
        try:
            await run_command(
                project,
                shell_connection(spawn),
                "while [ ! -f stop ]; do echo tick >> heartbeat; sleep 0.05; done",
                PurePosixPath(cwd),
                timeout=30,
            )
        except asyncio.CancelledError:
            cancelled = True
            raise

    try:
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(run)
                while not heartbeat.exists():
                    await anyio.sleep(0.05)
                tasks.cancel_scope.cancel()
        assert cancelled
        contents = heartbeat.read_bytes()
        assert contents
        await anyio.sleep(0.3)
        assert heartbeat.read_bytes() == contents
    finally:
        (tmp_path / "stop").touch()


@pytest.mark.parametrize("backend", ["rg", "git", None])
async def test_search_shell_backends(remote, linux_shell, tmp_path, backend):
    spawn, cwd = linux_shell
    project, _, connection, sftp = remote
    project.settings = Settings("local", "test", PurePosixPath(cwd), "unused")
    if backend == "rg":
        check = await spawn("command -v rg")
        await check.communicate()
        if check.returncode:
            pytest.skip("ripgrep backend verification requires Linux rg")
    (tmp_path / "bin").mkdir()
    commands = ["sh", "setsid", "awk", "xargs", "grep"]
    if backend:
        commands.append(backend)
    setup = await spawn(
        f"for tool in {' '.join(commands)}; do "
        'ln -s "$(command -v "$tool")" "bin/$tool" || exit 1; done'
    )
    _, stderr = await setup.communicate()
    assert setup.returncode == 0, stderr

    async def spawn_backend(command):
        return await spawn(
            f"export PATH={shlex.quote(cwd + '/bin')} SHELL=/bin/sh "
            f"GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=grep.column GIT_CONFIG_VALUE_0=true; {command}"
        )

    local = shell_connection(spawn_backend)
    connection.create_process.side_effect = local.create_process
    if backend is None:
        error = await create_server(project).call_tool(
            "ssh_search", {"pattern": "needle"}
        )
        assert isinstance(error, CallToolResult)
        assert error.structuredContent is not None
        assert error.isError
        assert error.structuredContent["error_code"] == "SEARCH_BACKEND_MISSING"
        return
    (tmp_path / ".gitignore").write_text("ignored\n", encoding="utf-8")
    for name in ("visible", ".hidden", "ignored"):
        (tmp_path / name).write_text("my needle.*:more\n", encoding="utf-8")
    (tmp_path / "decoy").write_text("needle:more\n", encoding="utf-8")
    assert (await project.ssh_search("needle.*"))["matches"] == [
        {"path": "visible", "line": 1, "text": "my needle.*:more"}
    ]
    assert {
        match["path"]
        for match in (await project.ssh_search("needle.*", include_hidden=True))[
            "matches"
        ]
    } == {"visible", ".hidden"}
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "visible").write_text("needle\n", encoding="utf-8")
    assert (await project.ssh_search("needle", "sub"))["matches"] == [
        {"path": "sub/visible", "line": 1, "text": "needle"}
    ]
    sftp.stat.return_value.type = FILEXFER_TYPE_REGULAR
    ignored = await project.ssh_search("needle", "ignored", include_hidden=True)
    assert ignored["exit_code"] == 1
    assert ignored["matches"] == []
    assert (await project.ssh_search("needle", "visible"))["matches"][0][
        "path"
    ] == "visible"


async def test_search_builds_literal_commands_and_limits_structured_matches(
    remote, process, mock_files, remote_root
):
    project, _, connection, sftp = remote
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR)
    connection.create_process.side_effect = None
    connection.create_process.return_value = process(
        "./a:b\x001:one:two\n./a:b\x002:three\n"
    )
    pattern, path = "-x'; touch dummy", "a:b"
    result = await project.ssh_search(pattern, path, max_results=1, include_hidden=True)
    command = shlex.split(connection.create_process.call_args.args[0])[-1]
    q_pattern = shlex.quote(pattern)
    assert "--no-require-git --hidden --files -0" in command
    assert f"--null -n -F -I -e {q_pattern} -- ':(literal){path}'" in command
    assert result["matches"] == [{"path": path, "line": 1, "text": "one:two"}]
    assert result["path"] == f"{remote_root}/{path}"
    assert result["truncated"]
    mock_files(sftp, b"one:two\n")
    assert (await project.ssh_read_file(result["matches"][0]["path"]))[
        "content"
    ] == "one:two\n"


async def test_search_no_match_is_distinct_from_failure(remote, process):
    project, _, connection, _ = remote
    connection.create_process.side_effect = [
        process(exit_code=1),
        process(stderr="error", exit_code=2),
    ]
    assert (await project.ssh_search("missing"))["exit_code"] == 1
    result = await project.ssh_search("needle")
    assert result["exit_code"] == 2
    assert result["stderr"] == "error"
