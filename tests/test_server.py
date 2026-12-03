import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import shlex
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest
from asyncssh.constants import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SYMLINK,
)
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from server import OUTPUT_LIMIT, SSHProject, Settings


ROOT = "/srv/project"
PROJECT_DIR = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.asyncio


def process(stdout="", stderr="", exit_code=0):
    return SimpleNamespace(
        stdin=SimpleNamespace(write_eof=Mock()),
        stdout=SimpleNamespace(read=AsyncMock(side_effect=[stdout, ""] if stdout else [""])),
        stderr=SimpleNamespace(read=AsyncMock(side_effect=[stderr, ""] if stderr else [""])),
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


def mock_files(sftp, original=b""):
    events = Mock()
    reader = SimpleNamespace(read=AsyncMock(return_value=original))
    writer = SimpleNamespace(write=AsyncMock(side_effect=len))

    @asynccontextmanager
    async def open_file(path, mode, **kwargs):
        events.open(path, mode, **kwargs)
        if mode == "rb":
            yield reader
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
    with pytest.raises(asyncssh.SFTPConnectionLost):
        await project.ssh_exec("true")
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
        with pytest.raises(ValueError, match="outside"):
            await call
    sftp.open.assert_not_called()


async def test_exec_captures_independent_streams_and_quotes_cwd(remote):
    project, _, connection, _ = remote
    running = process("x" * (OUTPUT_LIMIT + 1), "diagnostic", 7)
    connection.create_process.side_effect = None
    connection.create_process.return_value = running
    cwd = "it's here"
    result = await project.ssh_exec("work; more", cwd=cwd)
    assert result == {
        "exit_code": 7,
        "stdout": "x" * OUTPUT_LIMIT,
        "stderr": "diagnostic",
        "stdout_truncated": True,
        "stderr_truncated": False,
        "timed_out": False,
        "duration_ms": result["duration_ms"],
    }
    connection.create_process.assert_awaited_once_with(
        f"cd -P {shlex.quote(f'{ROOT}/{cwd}')} || exit; work; more",
        request_pty=False,
        encoding="utf-8",
        errors="replace",
    )
    running.stdin.write_eof.assert_called_once()
    running.close.assert_called_once()


async def test_exec_timeout_closes_channel_and_keeps_partial_output(remote):
    project, _, connection, _ = remote
    running = process()

    async def stdout(_size):
        if running.stdout.read.await_count == 1:
            return "partial"
        await asyncio.Event().wait()

    running.stdout.read.side_effect = stdout
    connection.create_process.side_effect = None
    connection.create_process.return_value = running
    result = await project.ssh_exec("long-running", timeout=1)
    running.close.assert_called_once()
    assert result["exit_code"] is None
    assert result["timed_out"]
    assert result["stdout"] == "partial"


async def test_search_includes_rg_git_grep_and_grep_fallbacks_and_limits_matches(remote):
    project, _, connection, sftp = remote
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR)
    connection.create_process.side_effect = None
    connection.create_process.return_value = process("file:1:one\nfile:2:two\n")
    pattern, path = "-x'; touch dummy", "a b"
    result = await project.ssh_search(pattern, path, max_results=1)
    command = connection.create_process.call_args.args[0]
    q_pattern = shlex.quote(pattern)
    q_path = shlex.quote(f"./{path}")
    assert f"rg --no-config --color=never -n -H -F -- {q_pattern} {q_path}" in command
    assert f"git grep --no-color -n -F -e {q_pattern} -- {q_path}" in command
    assert f"grep -rnHIF -- {q_pattern} {q_path}" in command
    assert result["matches"] == ["file:1:one"]
    assert result["truncated"]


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
    assert await project.ssh_read_file("file", 2, 2) == {
        "content": "\ufffdtwo\n",
        "total_lines": 3,
        "sha256": sha256(original).hexdigest(),
    }
    events.open.assert_called_once_with(f"{ROOT}/file", "rb")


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
    assert result == {
        "bytes_written": len(new.encode()),
        "sha256": sha256(new.encode()).hexdigest(),
        "atomic_method": "posix_rename",
    }
    sftp.remove.assert_not_called()


async def test_write_conflict_never_opens_a_temporary_file(remote):
    project, _, _, sftp = remote
    events, writer = mock_files(sftp, b"newer")
    with pytest.raises(ValueError, match="SHA-256 conflict"):
        await project.ssh_write_file("file", "mine", sha256(b"old").hexdigest())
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
            yield SimpleNamespace(read=AsyncMock(return_value=data))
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


async def test_new_file_creates_missing_parent_dirs_and_uses_rename(remote):
    project, _, _, sftp = remote
    mock_files(sftp)
    missing_parent = f"{ROOT}/sub"

    async def realpath(path):
        if path == missing_parent and sftp.mkdir.await_count == 0:
            raise asyncssh.SFTPNoSuchFile("missing")
        return path

    async def lstat(path):
        if path == missing_parent and sftp.mkdir.await_count == 0:
            raise asyncssh.SFTPNoSuchFile("missing")
        if path == missing_parent:
            return asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
        raise asyncssh.SFTPNoSuchFile("missing")

    sftp.realpath.side_effect = realpath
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
    with pytest.raises(OSError, match="Incomplete SFTP write"):
        await project.ssh_write_file("file", "new")
    sftp.remove.assert_awaited_once_with(events.open.call_args.args[0])
    sftp.posix_rename.assert_not_called()
    sftp.rename.assert_not_called()


async def test_no_posix_rename_uses_backup_fallback_and_cleans_backup(remote):
    project, _, _, sftp = remote
    mock_files(sftp)
    sftp.posix_rename.side_effect = asyncssh.SFTPOpUnsupported("unsupported")
    result = await project.ssh_write_file("file", "new")
    assert result["atomic_method"] == "rename_fallback"
    assert sftp.rename.await_count == 2
    backup_path = sftp.rename.call_args_list[0].args[1]
    assert backup_path.startswith(f"{ROOT}/file.bak.")
    sftp.remove.assert_awaited_once_with(backup_path)


async def test_write_rejects_destination_symlink(remote):
    project, _, _, sftp = remote
    sftp.lstat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_SYMLINK)
    with pytest.raises(ValueError, match="regular file"):
        await project.ssh_write_file("link", "text")
    sftp.open.assert_not_called()


async def test_stdio_lists_four_tools():
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(PROJECT_DIR / "server.py")],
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
            assert {tool.name for tool in tools.tools} == {
                "ssh_exec",
                "ssh_search",
                "ssh_read_file",
                "ssh_write_file",
            }
            result = await session.call_tool("ssh_read_file", {"rel_path": "../outside"})
            assert result.isError
            assert "relative POSIX path" in result.content[0].text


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
        proc.stdout.write(proc.command)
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
        with pytest.raises(asyncssh.HostKeyNotVerifiable):
            await project.ssh_exec("true")

        known_hosts.write_bytes(
            f"[127.0.0.1]:{port} ".encode() + host_key.export_public_key()
        )
        try:
            result = await project.ssh_exec("true")
            assert (result["exit_code"], result["stdout"], result["stderr"]) == (
                0,
                "cd -P / || exit; true",
                "separate stderr",
            )
            first = await project.ssh_write_file("sample.txt", "old\n")
            read = await project.ssh_read_file("sample.txt")
            assert read == {
                "content": "old\n",
                "total_lines": 1,
                "sha256": first["sha256"],
            }
            await project.ssh_write_file("sample.txt", "new\n", first["sha256"])
            assert (project_dir / "sample.txt").read_bytes() == b"new\n"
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

    with pytest.raises(ValueError, match="Missing required SSH configuration"):
        await project.ssh_exec("true")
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
                text = result.content[0].text
                assert "Missing required SSH configuration" in text
                assert ".ghosthand.env" in text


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
            assert "relative POSIX path" in result.content[0].text
