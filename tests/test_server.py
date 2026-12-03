import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import anyio
import asyncssh
import pytest
from asyncssh.constants import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SYMLINK,
)
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from server import GhosthandError, OUTPUT_LIMIT, SSHProject, Settings, create_server
from ghosthand_sudo.prompt import valid_password


ROOT = "/srv/project"
PROJECT_DIR = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.asyncio


def process(stdout="", stderr="", exit_code=0):
    return SimpleNamespace(
        stdin=SimpleNamespace(write=Mock(), write_eof=Mock()),
        stdout=SimpleNamespace(read=AsyncMock(side_effect=[stdout, ""] if stdout else [""])),
        stderr=SimpleNamespace(
            readline=AsyncMock(return_value="123\n"),
            read=AsyncMock(side_effect=[stderr, ""] if stderr else [""]),
        ),
        wait_closed=AsyncMock(),
        returncode=exit_code,
        close=Mock(),
    )


@pytest.fixture
def remote(monkeypatch):
    sftp = SimpleNamespace(
        realpath=AsyncMock(side_effect=lambda path: path),
        isdir=AsyncMock(return_value=True),
        isfile=AsyncMock(return_value=True),
        stat=AsyncMock(return_value=asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)),
        lstat=AsyncMock(
            return_value=asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR, permissions=0o640)
        ),
        mkdir=AsyncMock(),
        open=Mock(),
        chmod=AsyncMock(),
        posix_rename=AsyncMock(),
        rename=AsyncMock(),
        link=AsyncMock(),
        remove=AsyncMock(),
        exit=Mock(),
    )
    connection = SimpleNamespace(
        is_closed=Mock(return_value=False),
        close=Mock(),
        wait_closed=AsyncMock(),
        start_sftp_client=AsyncMock(return_value=sftp),
        create_process=AsyncMock(side_effect=lambda *args, **kwargs: process()),
    )
    connect = AsyncMock(return_value=connection)
    monkeypatch.setattr(asyncssh, "connect", connect)
    settings = Settings("example.com", "developer", PurePosixPath(ROOT), "verified_hosts")
    return SSHProject(settings), connect, connection, sftp


def binary_reader(data):
    stream = BytesIO(data)

    async def read(size):
        assert size > 0
        return stream.read(size)

    return SimpleNamespace(read=read)


def mock_files(sftp, original=b""):
    events = Mock()
    writer = SimpleNamespace(write=AsyncMock(side_effect=len))

    @asynccontextmanager
    async def open_file(path, mode, **kwargs):
        events.open(path, mode, **kwargs)
        if mode == "rb":
            yield binary_reader(original)
        else:
            yield writer
        events.close(path)

    sftp.open.side_effect = open_file
    sftp.chmod.side_effect = events.chmod
    sftp.posix_rename.side_effect = events.posix_rename
    sftp.rename.side_effect = events.rename
    sftp.remove.side_effect = events.remove
    return events, writer


async def test_connection_reused_and_reconnected(remote):
    project, connect, connection, sftp = remote
    replacement = SimpleNamespace(**vars(connection))
    replacement.is_closed = Mock(return_value=False)
    replacement.start_sftp_client = AsyncMock(return_value=sftp)
    connect.side_effect = [connection, replacement]

    await asyncio.gather(*(project.ssh_exec("true") for _ in range(10)))
    connect.assert_awaited_once_with(
        "example.com",
        port=22,
        username="developer",
        known_hosts="verified_hosts",
        client_keys=(),
        config=None,
        agent_forwarding=False,
        x11_forwarding=False,
        keepalive_interval=30,
        connect_timeout=15,
    )
    connection.start_sftp_client.assert_awaited_once()
    connection.is_closed.return_value = True
    await project.ssh_exec("true")
    assert connect.await_count == 2
    connection.close.assert_called_once()
    replacement.start_sftp_client.assert_awaited_once()


async def test_lost_sftp_session_reconnects_on_next_exec(remote):
    project, connect, connection, sftp = remote
    await project.ssh_exec("true")
    sftp.realpath.side_effect = asyncssh.SFTPConnectionLost("closed")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_exec("true")
    assert error.value.error_code == "CONNECTION_FAILED"
    assert connect.await_count == 1
    connection.close.assert_called_once()
    sftp.realpath.side_effect = lambda path: path
    await project.ssh_exec("true")
    assert connect.await_count == 2


async def test_read_only_tools_reconnect_transparently(remote):
    project, connect, connection, sftp = remote
    mock_files(sftp, b"hello\n")

    calls = 0

    async def flaky_realpath(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncssh.SFTPConnectionLost("dropped")
        return path

    sftp.realpath.side_effect = flaky_realpath
    result = await project.ssh_read_file("file.txt")
    assert result["content"] == "hello\n"
    assert connect.await_count == 2
    connection.close.assert_called_once()


async def test_rejected_search_channel_preserves_connection_without_retry(remote):
    project, connect, connection, sftp = remote
    connection.create_process.side_effect = [
        asyncssh.ChannelOpenError(asyncssh.OPEN_RESOURCE_SHORTAGE, "no channels"),
        process(stdout="ok"),
    ]
    with pytest.raises(GhosthandError) as error:
        await project.ssh_search("needle")
    assert error.value.error_code == "CONNECTION_FAILED"
    assert error.value.details["request_id"]
    connection.create_process.assert_awaited_once()
    assert (await project.ssh_exec("true"))["stdout"] == "ok"
    connect.assert_awaited_once()
    connection.close.assert_not_called()
    sftp.exit.assert_not_called()


async def test_exec_semaphore_holds_four_channels(remote):
    project, _, connection, _ = remote
    saturated = asyncio.Event()
    finish = asyncio.Event()
    pending = 0
    peak = 0

    async def open_process(*args, **kwargs):
        nonlocal pending, peak
        pending += 1
        peak = max(peak, pending)
        if pending == 4:
            saturated.set()

        async def wait_closed():
            nonlocal pending
            await finish.wait()
            pending -= 1

        running = process()
        running.wait_closed.side_effect = wait_closed
        return running

    connection.create_process.side_effect = open_process
    calls = asyncio.gather(*(project.ssh_exec("true") for _ in range(8)))
    try:
        await asyncio.wait_for(saturated.wait(), 3)
        assert connection.create_process.await_count == 4
    finally:
        finish.set()
        await calls
    assert connection.create_process.await_count == 8
    assert peak == 4


@pytest.mark.parametrize(
    "path",
    ["../private", "inside/../../private", "/etc/passwd", "sub\\file", "\0"],
)
async def test_all_tools_reject_unsafe_relative_paths(remote, path):
    project, connect, _, _ = remote
    for call in (
        project.ssh_exec("true", cwd=path),
        project.ssh_search("needle", sub_path=path),
        project.ssh_read_file(path),
        project.ssh_write_file(path, "text"),
    ):
        with pytest.raises(ValueError, match="relative POSIX path"):
            await call
    connect.assert_not_called()


async def test_canonical_root_blocks_symlink_and_prefix_escape(remote):
    project, _, connection, sftp = remote
    resolved = {
        ROOT: "/canonical/project",
        "/canonical/project/jump": "/canonical/project-other",
        "/canonical/project/ok": "/canonical/project/sub",
    }
    sftp.realpath.side_effect = resolved.__getitem__
    await project.ssh_exec("true", cwd="ok")
    assert connection.create_process.call_args.args[0].startswith(
        "cd -P /canonical/project/sub || exit;"
    )
    for call in (
        project.ssh_exec("true", cwd="jump"),
        project.ssh_search("needle", "jump"),
        project.ssh_read_file("jump"),
        project.ssh_write_file("jump/file", "text"),
    ):
        with pytest.raises(GhosthandError, match="outside") as error:
            await call
        assert error.value.error_code == "PATH_OUTSIDE_ROOT"
        assert error.value.details["target"] == "developer@example.com:22"
    sftp.open.assert_not_called()


async def test_exec_captures_independent_streams_and_quotes_cwd(remote):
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
    assert result["cwd"] == f"{ROOT}/{cwd}"
    assert result["request_id"]
    assert result["target"] == "developer@example.com:22"
    command = connection.create_process.call_args.args[0]
    assert command.startswith(
        f"cd -P {shlex.quote(f'{ROOT}/{cwd}')} || exit; exec setsid --wait "
    )
    assert shlex.split(command)[-1] == "work; more"
    running.stdin.write.assert_called_once_with("start\n")
    running.stdin.write_eof.assert_called_once()
    running.close.assert_called_once()


@pytest.mark.parametrize(
    ("status", "state"),
    [(0, "terminated"), (1, "still_running"), (2, "unknown")],
)
async def test_exec_timeout_cancels_group_and_keeps_partial_output(remote, status, state):
    project, _, connection, _ = remote
    running = process()

    async def stdout(_size):
        if running.stdout.read.await_count == 1:
            return "partial"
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
    assert result["stdout"] == "partial"
    control.close.assert_called_once()
    cancel = shlex.split(connection.create_process.call_args.args[0])
    assert cancel[-1] == "123"
    assert cancel[2].index("kill -TERM") < cancel[2].index("kill -KILL")


async def test_timeout_before_group_id_does_not_start_command(remote):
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

    check = await spawn("command -v setsid >/dev/null && command -v git >/dev/null && pwd")
    cwd, _ = await asyncio.wait_for(check.communicate(), 15)
    if check.returncode:
        pytest.skip("process-group verification requires Linux setsid and git")
    return spawn, cwd.decode().strip()


def shell_connection(spawn):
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

    return SimpleNamespace(create_process=create_process)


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
        result = await project._run(
            shell_connection(spawn), command, PurePosixPath(cwd), timeout=2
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
            await project._run(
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
        f'for tool in {" ".join(commands)}; do '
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
        error = await create_server(project).call_tool("ssh_search", {"pattern": "needle"})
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
        for match in (await project.ssh_search("needle.*", include_hidden=True))["matches"]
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
    assert (await project.ssh_search("needle", "visible"))["matches"][0]["path"] == "visible"


async def test_search_builds_literal_commands_and_limits_structured_matches(remote):
    project, _, connection, sftp = remote
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR)
    connection.create_process.side_effect = None
    connection.create_process.return_value = process(
        "./a:b\0" "1:one:two\n./a:b\0" "2:three\n"
    )
    pattern, path = "-x'; touch dummy", "a:b"
    result = await project.ssh_search(pattern, path, max_results=1, include_hidden=True)
    command = shlex.split(connection.create_process.call_args.args[0])[-1]
    q_pattern = shlex.quote(pattern)
    assert "--no-require-git --hidden --files -0" in command
    assert f"--null -n -F -I -e {q_pattern} -- ':(literal){path}'" in command
    assert result["matches"] == [{"path": path, "line": 1, "text": "one:two"}]
    assert result["path"] == f"{ROOT}/{path}"
    assert result["truncated"]
    mock_files(sftp, b"one:two\n")
    assert (await project.ssh_read_file(result["matches"][0]["path"]))["content"] == "one:two\n"


async def test_search_no_match_is_distinct_from_failure(remote):
    project, _, connection, _ = remote
    connection.create_process.side_effect = [
        process(exit_code=1),
        process(stderr="error", exit_code=2),
    ]
    assert (await project.ssh_search("missing"))["exit_code"] == 1
    result = await project.ssh_search("needle")
    assert result["exit_code"] == 2
    assert result["stderr"] == "error"


async def test_read_returns_slice_and_hash_of_original_bytes(remote):
    project, _, _, sftp = remote
    original = b"one\r\n\xfftwo\nthree"
    events, _ = mock_files(sftp, original)
    result = await project.ssh_read_file("file", 2, 2)
    assert {k: result[k] for k in ("content", "total_lines", "sha256")} == {
        "content": "\ufffdtwo\n",
        "total_lines": 3,
        "sha256": sha256(original).hexdigest(),
    }
    events.open.assert_called_once_with(f"{ROOT}/file", "rb")


@pytest.mark.parametrize("start,end", [(1, 9), (2, 2), (3, 4), (5, 5)])
async def test_read_across_utf8_and_newline_boundaries(remote, monkeypatch, start, end):
    project, _, _, sftp = remote
    monkeypatch.setattr("server._SFTP_READ_SIZE", 1)
    original = "🙂\r\n二\r\r末\u2028".encode() + b"\xe2\x82"
    mock_files(sftp, original)
    result = await project.ssh_read_file("file", start, end)
    lines = original.splitlines(keepends=True)
    assert result["content"] == b"".join(lines[start - 1:end]).decode(errors="replace")
    assert result["content_truncated"] is False
    assert result["total_lines"] == len(lines)
    assert result["sha256"] == sha256(original).hexdigest()


@pytest.mark.parametrize("line_length", [OUTPUT_LIMIT - 2, OUTPUT_LIMIT - 1, 5 * OUTPUT_LIMIT])
async def test_read_long_line_counts_full_file_and_caps_decoded_characters(remote, line_length):
    project, _, _, sftp = remote
    line = "界" * line_length + "\r\n"
    original = ("skip\r\n" + line + "last\r").encode()
    mock_files(sftp, original)
    result = await project.ssh_read_file("file", 2, 2)
    assert result["content"] == line[:OUTPUT_LIMIT]
    assert result["content_truncated"] is (len(line) > OUTPUT_LIMIT)
    assert result["total_lines"] == 3
    assert result["sha256"] == sha256(original).hexdigest()


async def test_existing_write_is_atomic_and_preserves_permissions(remote):
    project, _, _, sftp = remote
    events, writer = mock_files(sftp, b"old")
    new = "新内容"
    result = await project.ssh_write_file("file", new, sha256(b"old").hexdigest())
    temporary = sftp.posix_rename.call_args.args[0]
    assert PurePosixPath(temporary).parent == PurePosixPath(ROOT)
    assert [call[0] for call in events.mock_calls] == [
        "open",
        "close",
        "open",
        "close",
        "chmod",
        "posix_rename",
    ]
    assert events.open.call_args.kwargs["attrs"].permissions == 0o600
    assert events.open.call_args.args == (temporary, "xb")
    sftp.chmod.assert_awaited_once_with(temporary, 0o640)
    sftp.posix_rename.assert_awaited_once_with(temporary, f"{ROOT}/file")
    writer.write.assert_awaited_once_with(new.encode())
    assert {k: result[k] for k in ("bytes_written", "sha256", "atomic_method")} == {
        "bytes_written": len(new.encode()),
        "sha256": sha256(new.encode()).hexdigest(),
        "atomic_method": "posix_rename",
    }
    sftp.remove.assert_not_called()


async def test_write_conflict_never_opens_a_temporary_file(remote):
    project, _, _, sftp = remote
    newer = b"newer" * 50_000
    events, writer = mock_files(sftp, newer)
    with pytest.raises(GhosthandError, match="SHA-256 conflict") as error:
        await project.ssh_write_file("file", "mine", sha256(b"old").hexdigest())
    assert error.value.error_code == "SHA256_CONFLICT"
    assert error.value.details["current_sha256"] == sha256(newer).hexdigest()
    assert error.value.details["path"] == f"{ROOT}/file"
    events.open.assert_called_once_with(f"{ROOT}/file", "rb")
    writer.write.assert_not_called()
    sftp.posix_rename.assert_not_called()


async def test_write_conflict_check_is_serialized(remote):
    project, _, _, sftp = remote
    _, writer = mock_files(sftp, b"initial")
    data = b"initial"

    async def replace(_source, _destination):
        nonlocal data
        data = writer.write.call_args.args[0]

    original_open = sftp.open.side_effect

    @asynccontextmanager
    async def open_file(path, mode, **kwargs):
        if mode == "rb":
            yield binary_reader(data)
        else:
            async with original_open(path, mode, **kwargs) as file:
                yield file

    sftp.open.side_effect = open_file
    sftp.posix_rename.side_effect = replace
    expected = sha256(data).hexdigest()
    first, second = await asyncio.gather(
        project.ssh_write_file("file", "first", expected),
        project.ssh_write_file("file", "second", expected),
        return_exceptions=True,
    )
    assert first["sha256"] == sha256(b"first").hexdigest()
    assert isinstance(second, ValueError)
    assert "SHA-256 conflict" in str(second)
    sftp.posix_rename.assert_awaited_once()


@pytest.mark.parametrize("realpath_accepts_missing", [False, True])
async def test_new_file_creates_missing_parent_dirs_and_uses_rename(remote, realpath_accepts_missing):
    project, _, _, sftp = remote
    mock_files(sftp)
    missing_parent = f"{ROOT}/sub"

    async def realpath(path):
        if not realpath_accepts_missing and path == missing_parent and sftp.mkdir.await_count == 0:
            raise asyncssh.SFTPNoSuchFile("missing")
        return path

    async def lstat(path):
        if path == missing_parent and sftp.mkdir.await_count == 0:
            raise asyncssh.SFTPNoSuchFile("missing")
        if path == missing_parent:
            return asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
        raise asyncssh.SFTPNoSuchFile("missing")

    sftp.realpath.side_effect = realpath
    sftp.stat.side_effect = lstat
    sftp.lstat.side_effect = lstat

    result = await project.ssh_write_file("sub/file.txt", "new")
    sftp.mkdir.assert_awaited_once_with(missing_parent)
    temporary = sftp.rename.call_args.args[0]
    sftp.rename.assert_awaited_once_with(temporary, f"{missing_parent}/file.txt")
    assert result["atomic_method"] == "rename"


async def test_short_write_cleans_temp_without_replacing_destination(remote):
    project, _, _, sftp = remote
    events, writer = mock_files(sftp)
    writer.write.side_effect = None
    writer.write.return_value = 1
    with pytest.raises(GhosthandError, match="Incomplete SFTP write") as error:
        await project.ssh_write_file("file", "new")
    assert error.value.error_code == "IO_ERROR"
    sftp.remove.assert_awaited_once_with(events.open.call_args.args[0])
    sftp.posix_rename.assert_not_called()
    sftp.rename.assert_not_called()


async def test_no_posix_rename_reports_unsupported_and_cleans_temp(remote):
    project, _, _, sftp = remote
    mock_files(sftp)
    sftp.posix_rename.side_effect = asyncssh.SFTPOpUnsupported("unsupported")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("file", "new")
    assert error.value.error_code == "ATOMIC_UNSUPPORTED"
    sftp.rename.assert_not_called()
    sftp.remove.assert_awaited_once_with(sftp.posix_rename.call_args.args[0])


async def test_write_rejects_destination_symlink(remote):
    project, _, _, sftp = remote
    sftp.lstat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_SYMLINK)
    with pytest.raises(ValueError, match="regular file"):
        await project.ssh_write_file("link", "text")
    sftp.open.assert_not_called()


async def test_create_only_conflicts_with_hash_and_an_existing_destination(remote):
    project, connect, _, sftp = remote
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file(
            "file", "new", sha256(b"old").hexdigest(), create_only=True
        )
    assert error.value.error_code == "INVALID_ARGUMENT"
    connect.assert_not_called()
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("file", "new", create_only=True)
    assert error.value.error_code == "TARGET_EXISTS"
    sftp.open.assert_not_called()


@pytest.mark.parametrize("hardlinks_supported", [False, True])
async def test_create_only_maps_sftp_v3_race_and_cleans_temp(remote, hardlinks_supported):
    project, _, _, sftp = remote
    events, _ = mock_files(sftp)
    sftp.lstat.side_effect = [asyncssh.SFTPNoSuchFile("missing"), sftp.lstat.return_value]
    if hardlinks_supported:
        sftp.link.side_effect = asyncssh.SFTPFailure("generic failure")
    else:
        sftp.link.side_effect = asyncssh.SFTPOpUnsupported("no hardlink")
        sftp.rename.side_effect = asyncssh.SFTPFailure("generic failure")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("file", "new", create_only=True)
    assert error.value.error_code == "TARGET_EXISTS"
    sftp.remove.assert_awaited_once_with(events.open.call_args.args[0])


async def test_create_only_falls_back_to_rename_when_hardlink_unsupported(remote):
    project, _, _, sftp = remote
    mock_files(sftp)
    sftp.lstat.side_effect = asyncssh.SFTPNoSuchFile("missing")
    sftp.link.side_effect = asyncssh.SFTPOpUnsupported("no hardlink")
    result = await project.ssh_write_file("file", "new", create_only=True)
    assert result["atomic_method"] == "rename"
    sftp.rename.assert_awaited_once()
    sftp.remove.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (asyncssh.PermissionDenied("denied"), "AUTH_FAILED"),
        (ConnectionRefusedError("refused"), "CONNECTION_FAILED"),
        (FileNotFoundError("key"), "CONFIG_INVALID"),
    ],
)
async def test_connection_errors_include_request_details(remote, failure, code):
    project, connect, _, _ = remote
    connect.side_effect = failure
    with pytest.raises(GhosthandError) as error:
        await project.ssh_exec("true")
    assert error.value.error_code == code
    assert error.value.details["request_id"]
    assert error.value.details["target"] == "developer@example.com:22"
    assert error.value.details["cwd"] == "."


async def test_missing_path_and_missing_sha256_are_distinct(remote):
    project, _, _, sftp = remote
    sftp.isfile.return_value = False
    sftp.lstat.side_effect = asyncssh.SFTPNoSuchFile("missing")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_read_file("missing.txt")
    assert error.value.error_code == "PATH_NOT_FOUND"
    assert error.value.details["path"] == f"{ROOT}/missing.txt"
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("missing.txt", "", sha256(b"").hexdigest())
    assert error.value.error_code == "SHA256_CONFLICT"
    assert error.value.details["current_sha256"] is None


@pytest.mark.parametrize(
    ("name", "arguments", "unknown"),
    [
        ("ssh_exec", {"command": "true"}, "timeOut"),
        ("ssh_search", {"pattern": "text"}, "includeHidden"),
        ("ssh_read_file", {"rel_path": "file.txt"}, "startLine"),
        ("ssh_write_file", {"rel_path": "file.txt", "content": "new"}, "createOnly"),
        ("ssh_write_file", {"rel_path": "file.txt", "content": "new"}, "expectedSha256"),
    ],
)
async def test_unknown_tool_argument_rejected_before_ssh(remote, name, arguments, unknown):
    project, connect, _, sftp = remote
    server = create_server(project)
    result = await server.call_tool(name, {**arguments, unknown: True})
    assert result.isError
    assert result.structuredContent["error_code"] == "INVALID_ARGUMENT"
    assert result.structuredContent["details"]["fields"] == [[unknown]]
    connect.assert_not_awaited()
    sftp.open.assert_not_called()


async def test_stdio_lists_four_tools(project_env):
    (project_env / ".ghosthand.env").write_text("SSH_MCP_ENABLE_SUDO=1\n")
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(PROJECT_DIR / "server.py")],
        cwd=project_env,
        env={
            "SSH_HOST": "example.invalid",
            "SSH_USER": "developer",
            "REMOTE_PROJECT_ROOT": ROOT,
        },
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert all(tool.inputSchema["additionalProperties"] is False for tool in tools.tools)
            assert {tool.name for tool in tools.tools} == {
                "ssh_exec",
                "ssh_search",
                "ssh_read_file",
                "ssh_write_file",
            }
            result = await session.call_tool("ssh_read_file", {"rel_path": "../outside"})
            assert result.isError
            assert result.structuredContent["error_code"] == "PATH_OUTSIDE_ROOT"
            assert result.structuredContent == json.loads(result.content[0].text)
            invalid = await session.call_tool("ssh_exec", {"timeout": [1]})
            assert invalid.isError
            assert invalid.structuredContent["error_code"] == "INVALID_ARGUMENT"
            assert invalid.structuredContent["details"]["cwd"] == "."


async def test_stdio_lists_sudo_guidance_when_enabled(project_env):
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(PROJECT_DIR / "server.py")],
        cwd=project_env,
        env={"SSH_MCP_ENABLE_SUDO": "1"},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = await session.list_tools()

    descriptions = {tool.name: tool.description for tool in tools.tools}
    assert set(descriptions) == {
        "ssh_exec", "ssh_search", "ssh_read_file", "ssh_write_file", "ssh_sudo_exec",
    }
    for phrase in (
        "argv as an argument array", "first item is the absolute path to the executable",
        "Only this tool requires the MCP server process", "Windows with an interactive desktop",
        "Linux or WSL cannot display the approval window", "Each approval covers one command",
        "review the command in the local Windows approval window", "enter their password only there",
        "Never include the password in chat, tool arguments, or the command",
        "process_state=unknown", "read-only check of the remote state before deciding whether to retry",
        "Never retry automatically",
    ):
        assert phrase in descriptions["ssh_sudo_exec"]


async def test_loopback_ssh_and_sftp_verify_host_key_and_replace(tmp_path):
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    private_key = tmp_path / "client_key"
    private_key.write_bytes(client_key.export_private_key())
    known_hosts = tmp_path / "verified_hosts"
    project_dir = tmp_path / "remote"
    project_dir.mkdir()

    class LocalSSH(asyncssh.SSHServer):
        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return username == "developer" and key == client_key.convert_to_public()

    async def run(proc):
        proc.stderr.write("123\n")
        assert await proc.stdin.readline() == "start\n"
        proc.stdout.write(shlex.split(proc.command)[-1])
        proc.stderr.write("separate stderr")
        proc.exit(0)

    async with await asyncssh.listen(
        "127.0.0.1",
        0,
        config=None,
        server_factory=LocalSSH,
        server_host_keys=[host_key],
        process_factory=run,
        sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(project_dir)),
    ) as listener:
        port = listener.get_port()
        project = SSHProject(
            Settings(
                "127.0.0.1",
                "developer",
                PurePosixPath("/"),
                str(known_hosts),
                port,
                str(private_key),
            )
        )
        wrong_key = asyncssh.generate_private_key("ssh-ed25519")
        known_hosts.write_bytes(
            f"[127.0.0.1]:{port} ".encode() + wrong_key.export_public_key()
        )
        with pytest.raises(GhosthandError) as error:
            await project.ssh_exec("true")
        assert error.value.error_code == "HOST_KEY_FAILED"

        known_hosts.write_bytes(
            f"[127.0.0.1]:{port} ".encode() + host_key.export_public_key()
        )
        try:
            result = await project.ssh_exec("true")
            assert (result["exit_code"], result["stdout"], result["stderr"]) == (
                0,
                "true",
                "separate stderr",
            )
            first = await project.ssh_write_file("sample.txt", "old\n")
            read = await project.ssh_read_file("sample.txt")
            assert {k: read[k] for k in ("content", "total_lines", "sha256")} == {
                "content": "old\n",
                "total_lines": 1,
                "sha256": first["sha256"],
            }
            await project.ssh_write_file("sample.txt", "new\n", first["sha256"])
            assert (project_dir / "sample.txt").read_bytes() == b"new\n"
            await project.ssh_write_file("a/b/sample.txt", "nested")
            assert (project_dir / "a/b/sample.txt").read_bytes() == b"nested"

            other_project = SSHProject(project.settings)
            try:
                writes = await asyncio.gather(
                    project.ssh_write_file("created.txt", "first", create_only=True),
                    other_project.ssh_write_file("created.txt", "second", create_only=True),
                    return_exceptions=True,
                )
                assert sum(isinstance(item, dict) for item in writes) == 1
                assert (
                    sum(
                        isinstance(item, GhosthandError) and item.error_code == "TARGET_EXISTS"
                        for item in writes
                    )
                    == 1
                )
                assert (project_dir / "created.txt").read_text() == (
                    "first" if isinstance(writes[0], dict) else "second"
                )
                assert not list(project_dir.glob(".ssh-mcp-*.tmp"))
            finally:
                await other_project._close()

            params = StdioServerParameters(
                command=sys.executable,
                args=[str(PROJECT_DIR / "server.py")],
                cwd=tmp_path,
                env={
                    "SSH_HOST": "127.0.0.1",
                    "SSH_PORT": str(port),
                    "SSH_USER": "developer",
                    "SSH_TARGET_NAME": "loopback-test",
                    "REMOTE_PROJECT_ROOT": "/",
                    "SSH_KEY_PATH": str(private_key),
                    "SSH_KNOWN_HOSTS": str(known_hosts),
                },
            )
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    res = await session.call_tool("ssh_exec", {"command": "echo verified"})
                    assert not res.isError
                    payload = res.structuredContent
                    assert "target=loopback-test" in res.content[0].text
                    assert "echo verified" not in res.content[0].text
                    assert payload["stdout"] == "echo verified"
                    assert payload["target"] == "loopback-test"
                    assert payload["cwd"] == "/"
                    assert payload["request_id"]
                    conflict = await session.call_tool(
                        "ssh_write_file",
                        {
                            "rel_path": "sample.txt",
                            "content": "third",
                            "expected_sha256": first["sha256"],
                        },
                    )
                    assert conflict.isError
                    err = conflict.structuredContent
                    assert err["error_code"] == "SHA256_CONFLICT"
                    assert err["details"]["current_sha256"] == sha256(b"new\n").hexdigest()
                    assert err["details"]["target"] == "loopback-test"
                    assert err["details"]["path"] == "/sample.txt"
                    typo = await session.call_tool(
                        "ssh_write_file",
                        {"rel_path": "sample.txt", "content": "third", "createOnly": True},
                    )
                    assert typo.isError
                    assert typo.structuredContent["error_code"] == "INVALID_ARGUMENT"
                    assert (project_dir / "sample.txt").read_bytes() == b"new\n"

            compat_params = StdioServerParameters(
                command=sys.executable,
                args=[str(PROJECT_DIR / "server.py")],
                cwd=tmp_path,
                env={
                    **params.env,
                    "SSH_MCP_COMPAT_FULL_CONTENT": "1",
                },
            )
            log_path = tmp_path / "server.stderr"
            with log_path.open("w") as errlog:
                async with stdio_client(compat_params, errlog=errlog) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        res = await session.call_tool("ssh_exec", {"command": "echo command_marker"})
                        assert not res.isError
                        assert res.structuredContent == json.loads(res.content[0].text)
                        res = await session.call_tool("ssh_search", {"pattern": "search_marker"})
                        assert not res.isError
            stderr = log_path.read_text(encoding="utf-8", errors="replace")
            assert "Connecting AsyncSSH" in stderr
            assert "command_marker" not in stderr
            assert "search_marker" not in stderr
        finally:
            await project._close()


@pytest.fixture
def project_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in list(os.environ):
        if name.startswith("SSH_") or name == "REMOTE_PROJECT_ROOT":
            monkeypatch.delenv(name)
    return tmp_path


async def test_settings_merge_project_files_and_process_env(project_env, monkeypatch):
    with pytest.raises(ValueError) as exc_info:
        Settings.from_env()
    message = str(exc_info.value)
    assert "SSH_HOST" in message
    assert "SSH_USER" in message
    assert "REMOTE_PROJECT_ROOT" in message
    assert ".ghosthand.env" in message

    (project_env / ".ghosthand.env").write_text(
        "SSH_HOST=project.example\nSSH_USER=project-user\nSSH_PASSWORD=\nSSH_PORT=\n",
        encoding="utf-8",
    )
    (project_env / ".env").write_text(
        "SSH_HOST=fallback.example\nSSH_USER=fallback-user\nSSH_PASSWORD=fallback\n"
        "REMOTE_PROJECT_ROOT=/fallback\nSSH_PORT=2222\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SSH_HOST", "")
    monkeypatch.setenv("SSH_USER", "process-user")

    settings = Settings.from_env()
    assert settings.host == "project.example"
    assert settings.user == "process-user"
    assert settings.root == PurePosixPath("/fallback")
    assert settings.port == 22
    assert settings.password is None
    assert os.environ["SSH_HOST"] == ""
    assert "REMOTE_PROJECT_ROOT" not in os.environ

    monkeypatch.setenv("SSH_PORT", "2223")
    assert Settings.from_env().port == 2223


async def test_lazy_settings_retry_and_cache(project_env, monkeypatch, remote):
    _, connect, _, _ = remote
    load_settings = Mock(wraps=Settings.from_env)
    monkeypatch.setattr(Settings, "from_env", load_settings)
    project = SSHProject()
    load_settings.assert_not_called()

    with pytest.raises(GhosthandError, match="Missing required SSH configuration") as error:
        await project.ssh_exec("true")
    assert error.value.error_code == "CONFIG_MISSING"
    connect.assert_not_called()

    (project_env / ".ghosthand.env").write_text(
        "SSH_HOST=project.example\nSSH_USER=developer\nREMOTE_PROJECT_ROOT=/srv/project\n",
        encoding="utf-8",
    )
    await asyncio.gather(*(project.ssh_exec("true") for _ in range(4)))
    assert load_settings.call_count == 2
    connect.assert_awaited_once()


async def test_stdio_defers_missing_settings_until_tool_call(project_env):
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(PROJECT_DIR / "server.py")],
        cwd=project_env,
        env={},
    )
    calls = {
        "ssh_exec": {"command": "true"},
        "ssh_search": {"pattern": "needle"},
        "ssh_read_file": {"rel_path": "file.txt"},
        "ssh_write_file": {"rel_path": "file.txt", "content": "text"},
    }
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {tool.name for tool in tools.tools} == set(calls)

            for name, arguments in calls.items():
                result = await session.call_tool(name, arguments)
                assert result.isError
                payload = result.structuredContent
                assert payload["error_code"] == "CONFIG_MISSING"
                assert "Missing required SSH configuration" in payload["message"]
                assert ".ghosthand.env" in payload["message"]


async def test_stdio_loads_project_dotenv_with_precedence(project_env):
    (project_env / ".env").write_text(
        "SSH_HOST=from-dotenv.invalid\n"
        "SSH_USER=dotenv-user\n"
        f"REMOTE_PROJECT_ROOT={ROOT}\n",
        encoding="utf-8",
    )
    (project_env / ".ghosthand.env").write_text(
        "SSH_HOST=from-ghosthand.invalid\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(PROJECT_DIR / "server.py")],
        cwd=project_env,
        env={"SSH_USER": "from-env"},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert len(tools.tools) == 4
            result = await session.call_tool("ssh_read_file", {"rel_path": "../outside"})
            assert result.isError
            assert result.structuredContent["error_code"] == "PATH_OUTSIDE_ROOT"


@pytest.mark.parametrize("mode", ["password", "nopasswd", "wrong", "pam", "forged", "partial"])
async def test_sudo_protocol(remote, monkeypatch, caplog, mode):
    project, _, connection, _ = remote
    project.sudo_enabled = True
    secret = "synthetic-秘密"
    approve = AsyncMock(return_value=secret.encode())
    monkeypatch.setattr("server._approve_sudo", approve)
    writes = []
    reviewed = ["/bin/printf", "quote';\n$HOME", ""]

    async def open_process(command, **opts):
        assert secret not in command and not opts["request_pty"]
        words = shlex.split(command)
        assert words[:7] == ["exec", "/usr/bin/env", "-i", "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
                             "/usr/bin/sudo", "-k", "-S"]
        assert words[-len(reviewed):] == reviewed
        auth = words[words.index("-p") + 1]
        ready, release = words[-len(reviewed)-2:-len(reviewed)]
        proc = process(stdout="out", exit_code=0 if mode in ("password", "nopasswd") else 1)
        reader = asyncio.StreamReader()
        # Production reads decoded UTF-8; split every protocol marker at every character.
        async def read(size):
            return (await reader.read(size)).decode()
        proc.stderr = SimpleNamespace(read=read)
        first = {"password": auth, "wrong": auth, "nopasswd": ready, "pam": "OTP: ",
                 "forged": "diagnostic " + auth, "partial": auth[:-1]}[mode]
        reader.feed_data(first.encode())
        if mode == "partial":
            reader.feed_eof()

        def write(data):
            writes.append(data)
            if data == secret + "\n":
                reader.feed_data((auth if mode == "wrong" else ready).encode())
            else:
                assert data == release + "\n"
                reader.feed_data((auth + "Password:").encode())

        proc.stdin.write.side_effect = write
        proc.stdin.write_eof.side_effect = reader.feed_eof
        return proc

    connection.create_process.side_effect = open_process
    result = await create_server(project).call_tool("ssh_sudo_exec", {"argv": reviewed})
    payload = result.structuredContent
    approve.assert_awaited_once_with(dict(host="example.com", port=22, user="developer",
                                        run_as="root", cwd=ROOT, argv=reviewed, timeout_seconds=30))
    assert writes.count(secret + "\n") == int(mode in ("password", "wrong"))
    assert len(writes) == {"password": 2, "wrong": 1, "nopasswd": 1}.get(mode, 0)
    assert secret not in repr(result) + caplog.text
    assert payload["stdout"] == "out"
    if mode in ("password", "nopasswd"):
        assert not result.isError
        assert payload["process_state"] == "exited" and payload["exit_code"] == 0
        assert payload["stderr"].endswith("Password:")
    else:
        assert result.isError
        assert payload["process_state"] == "not_started"
        assert payload["error_code"] == "SUDO_NOT_STARTED"


async def test_pending_sudo_does_not_block_exec_or_start_on_cancel(remote, monkeypatch):
    project, _, connection, _ = remote
    project.sudo_enabled = True
    waiting = asyncio.Event()

    async def pending(_):
        waiting.set()
        await asyncio.Future()

    monkeypatch.setattr("server._approve_sudo", pending)
    first = asyncio.create_task(project.ssh_sudo_exec(["/bin/true"]))
    await asyncio.wait_for(waiting.wait(), 1)
    with pytest.raises(GhosthandError) as error:
        await project.ssh_sudo_exec(["/bin/true"])
    assert error.value.error_code == "SUDO_BUSY"
    assert (await project.ssh_exec("true"))["exit_code"] == 0
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    connection.create_process.assert_awaited_once()


async def test_sudo_only_enabled_by_server_environment(remote, monkeypatch, project_env):
    (project_env / ".ghosthand.env").write_text("SSH_MCP_ENABLE_SUDO=1\n")
    assert not SSHProject().sudo_enabled
    monkeypatch.setenv("SSH_MCP_ENABLE_SUDO", "1")
    project, connect, _, _ = remote
    server = create_server(SSHProject(project.settings))
    tool = next(t for t in await server.list_tools() if t.name == "ssh_sudo_exec")
    assert set(tool.inputSchema["properties"]) == {"argv", "cwd", "timeout"}
    assert not tool.inputSchema["additionalProperties"]
    for args in [{"argv": ["true"]}, {"argv": []}, {"argv": ["/bin/id"], "password": "dummy"}]:
        assert (await server.call_tool(tool.name, args)).structuredContent["error_code"] == "INVALID_ARGUMENT"
    connect.assert_not_awaited()
    assert valid_password(b"x" * 127)
    assert not any(valid_password(bad) for bad in (b"", b"x" * 128, b"a\rb", b"\n", b"\0"))


@pytest.mark.skipif(os.name != "nt", reason="Windows child process flags")
@pytest.mark.parametrize(
    ("status", "data", "error"),
    [(0, b"synthetic-ui", None), (0, b"bad\ninput", "APPROVAL_UNAVAILABLE"),
     (1, b"", "APPROVAL_CANCELLED"), (2, b"", "APPROVAL_UNAVAILABLE"),
     (None, b"", "APPROVAL_TIMEOUT")],
)
async def test_private_approval_pipe(remote, monkeypatch, status, data, error):
    import server

    project, _, conn, _ = remote
    project.sudo_enabled = True
    child = SimpleNamespace(returncode=status, kill=Mock(), wait=AsyncMock())
    review = {"argv": ["/bin/echo", "review-only-marker"]}

    async def communicate(wire):
        assert json.loads(wire)["argv"] == review["argv"]
        if status is None:
            await asyncio.Future()
        return data, None

    child.communicate = communicate
    spawn = AsyncMock(return_value=child)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(server.prompt, "TIMEOUT_SECONDS", 0.02)
    if error:
        with pytest.raises(GhosthandError) as caught:
            await project.ssh_sudo_exec(**review)
        assert caught.value.error_code == error
        assert caught.value.details["process_state"] == "not_started"
        conn.create_process.assert_not_awaited()
    else:
        assert await server._approve_sudo(review) == data
    assert "review-only-marker" not in repr(spawn.call_args)
    assert "synthetic-ui" not in repr(spawn.call_args)
    assert spawn.call_args.kwargs["stdin"] == spawn.call_args.kwargs["stdout"] == asyncio.subprocess.PIPE
    assert child.kill.called == (status is None)


@pytest.mark.parametrize("failure", ["timeout", "disconnect", "cancel"])
async def test_sudo_interrupted_after_release(remote, monkeypatch, failure):
    project, connect, connection, _ = remote
    project.sudo_enabled = True
    monkeypatch.setattr("server._approve_sudo", AsyncMock(return_value=b"synthetic"))
    released = asyncio.Event()
    proc = process("partial")

    async def open_process(command, **_):
        marker = shlex.split(command)[-3]
        proc.stderr.read.side_effect = [*marker, ""]
        proc.stdin.write_eof.side_effect = released.set
        return proc

    async def wait():
        if failure == "disconnect":
            raise asyncssh.ConnectionLost("dropped")
        await asyncio.Future()

    proc.wait_closed.side_effect = wait
    connection.create_process.side_effect = open_process
    task = asyncio.create_task(project.ssh_sudo_exec(["/bin/sleep"], timeout=1))
    await asyncio.wait_for(released.wait(), 2)
    if failure == "timeout":
        result = await task
        assert result["error_code"] == "TIMEOUT" and result["exit_code"] is None
        assert result["process_state"] == "unknown" and result["stdout"] == "partial"
    elif failure == "disconnect":
        with pytest.raises(GhosthandError) as caught:
            await task
        assert caught.value.details["process_state"] == "unknown"
        assert caught.value.error_code == "CONNECTION_FAILED"
        assert caught.value.details["stdout"] == "partial" and caught.value.details["exit_code"] is None
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    connect.assert_awaited_once()
    connection.create_process.assert_awaited_once()
    proc.close.assert_called_once()
    assert not project._sudo_slot.locked()
