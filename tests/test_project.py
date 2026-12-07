# pyright: standard
import asyncio
import json
import shlex
import sys
from hashlib import sha256
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest
from asyncssh.constants import OPEN_RESOURCE_SHORTAGE
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from ghosthand.errors import GhosthandError
from ghosthand.project import SSHProject
from ghosthand.settings import OUTPUT_LIMIT, Settings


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
        gss_kex=False,
        x509_trusted_certs=None,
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


async def test_read_only_tools_reconnect_transparently(remote, mock_files):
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


async def test_rejected_search_channel_preserves_connection_without_retry(
    remote, process
):
    project, connect, connection, sftp = remote
    connection.create_process.side_effect = [
        asyncssh.ChannelOpenError(OPEN_RESOURCE_SHORTAGE, "no channels"),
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


async def test_exec_semaphore_holds_four_channels(remote, process):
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


async def test_loopback_ssh_and_sftp_verify_host_key_and_replace(
    tmp_path, server_script
):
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
                    other_project.ssh_write_file(
                        "created.txt", "second", create_only=True
                    ),
                    return_exceptions=True,
                )
                assert sum(isinstance(item, dict) for item in writes) == 1
                assert (
                    sum(
                        isinstance(item, GhosthandError)
                        and item.error_code == "TARGET_EXISTS"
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
                args=[str(server_script)],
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
            async with (
                stdio_client(params) as (reader, writer),
                ClientSession(reader, writer) as session,
            ):
                await session.initialize()
                res = await session.call_tool("ssh_exec", {"command": "echo verified"})
                assert not res.isError
                payload = res.structuredContent
                assert payload is not None
                text = res.content[0]
                assert isinstance(text, TextContent)
                assert "target=loopback-test" in text.text
                assert "echo verified" not in text.text
                assert payload["stdout"] == "echo verified"
                assert payload["target"] == "loopback-test"
                assert payload["cwd"] == "/"
                assert payload["request_id"]
                assert "output_id" not in payload
                listing = await session.call_tool("ssh_ls", {"rel_path": "a/b"})
                assert not listing.isError
                assert listing.structuredContent is not None
                assert listing.structuredContent["entries"] == [
                    {"path": "a/b/sample.txt", "type": "file", "size": 6},
                ]
                command = "x" * OUTPUT_LIMIT + "last"
                long_run = await session.call_tool("ssh_exec", {"command": command})
                assert long_run.structuredContent is not None
                output_id = long_run.structuredContent["output_id"]
                text = long_run.content[0]
                assert isinstance(text, TextContent)
                assert f"output_id={output_id}" in text.text
                page = await session.call_tool(
                    "ssh_output",
                    {
                        "output_id": output_id,
                        "offset": OUTPUT_LIMIT - 1,
                    },
                )
                assert not page.isError
                assert page.structuredContent is not None
                assert page.structuredContent["content"] == "xlast"
                assert page.structuredContent["next_offset"] is None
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
                assert err is not None
                assert err["error_code"] == "SHA256_CONFLICT"
                assert err["details"]["current_sha256"] == sha256(b"new\n").hexdigest()
                assert err["details"]["target"] == "loopback-test"
                assert err["details"]["path"] == "/sample.txt"
                typo = await session.call_tool(
                    "ssh_write_file",
                    {
                        "rel_path": "sample.txt",
                        "content": "third",
                        "createOnly": True,
                    },
                )
                assert typo.isError
                assert typo.structuredContent is not None
                assert typo.structuredContent["error_code"] == "INVALID_ARGUMENT"
                assert (project_dir / "sample.txt").read_bytes() == b"new\n"

            assert params.env is not None
            compat_params = StdioServerParameters(
                command=sys.executable,
                args=[str(server_script)],
                cwd=tmp_path,
                env={
                    **params.env,
                    "SSH_MCP_COMPAT_FULL_CONTENT": "1",
                },
            )
            log_path = tmp_path / "server.stderr"
            with log_path.open("w") as errlog:
                async with (
                    stdio_client(compat_params, errlog=errlog) as (reader, writer),
                    ClientSession(reader, writer) as session,
                ):
                    await session.initialize()
                    res = await session.call_tool(
                        "ssh_exec", {"command": "echo command_marker"}
                    )
                    assert not res.isError
                    text = res.content[0]
                    assert isinstance(text, TextContent)
                    assert res.structuredContent == json.loads(text.text)
                    res = await session.call_tool(
                        "ssh_search", {"pattern": "search_marker"}
                    )
                    assert not res.isError
            stderr = log_path.read_text(encoding="utf-8", errors="replace")
            assert "Connecting AsyncSSH" in stderr
            assert "command_marker" not in stderr
            assert "search_marker" not in stderr
        finally:
            await project._close()
