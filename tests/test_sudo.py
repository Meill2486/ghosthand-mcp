# pyright: standard
import asyncio
import json
import os
import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest
from mcp.types import CallToolResult

from ghosthand.errors import GhosthandError
from ghosthand.mcp_server import create_server
from ghosthand.project import SSHProject
from ghosthand.sudo_prompt import valid_password


@pytest.mark.parametrize(
    "mode", ["password", "nopasswd", "wrong", "pam", "forged", "partial"]
)
async def test_sudo_protocol(remote, monkeypatch, caplog, mode, process, remote_root):
    project, _, connection, _ = remote
    project.sudo_enabled = True
    secret = "synthetic-秘密"
    approve = AsyncMock(return_value=secret.encode())
    monkeypatch.setattr("ghosthand.sudo._approve_sudo", approve)
    writes = []
    reviewed = ["/bin/printf", "quote';\n$HOME", ""]

    async def open_process(command, **opts):
        assert secret not in command and not opts["request_pty"]
        words = shlex.split(command)
        assert words[:7] == [
            "exec",
            "/usr/bin/env",
            "-i",
            "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
            "/usr/bin/sudo",
            "-k",
            "-S",
        ]
        assert words[-len(reviewed) :] == reviewed
        auth = words[words.index("-p") + 1]
        ready, release = words[-len(reviewed) - 2 : -len(reviewed)]
        proc = process(
            stdout="out", exit_code=0 if mode in ("password", "nopasswd") else 1
        )
        reader = asyncio.StreamReader()

        # Production reads decoded UTF-8; split every protocol marker at every character.
        async def read(size):
            return (await reader.read(size)).decode()

        proc.stderr = SimpleNamespace(read=read)
        first = {
            "password": auth,
            "wrong": auth,
            "nopasswd": ready,
            "pam": "OTP: ",
            "forged": "diagnostic " + auth,
            "partial": auth[:-1],
        }[mode]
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
    assert isinstance(result, CallToolResult)
    payload = result.structuredContent
    assert payload is not None
    approve.assert_awaited_once_with(
        {
            "host": "example.com",
            "port": 22,
            "user": "developer",
            "run_as": "root",
            "cwd": remote_root,
            "argv": reviewed,
            "timeout_seconds": 30,
        }
    )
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

    monkeypatch.setattr("ghosthand.sudo._approve_sudo", pending)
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


async def test_sudo_only_enabled_by_server_environment(
    remote, monkeypatch, project_env
):
    (project_env / ".ghosthand.env").write_text("SSH_MCP_ENABLE_SUDO=1\n")
    assert not SSHProject().sudo_enabled
    monkeypatch.setenv("SSH_MCP_ENABLE_SUDO", "1")
    project, connect, _, _ = remote
    server = create_server(SSHProject(project.settings))
    tool = next(t for t in await server.list_tools() if t.name == "ssh_sudo_exec")
    assert set(tool.inputSchema["properties"]) == {"argv", "cwd", "timeout"}
    assert not tool.inputSchema["additionalProperties"]
    for args in [
        {"argv": ["true"]},
        {"argv": []},
        {"argv": ["/bin/id"], "password": "dummy"},
    ]:
        result = await server.call_tool(tool.name, args)
        assert isinstance(result, CallToolResult)
        assert result.structuredContent is not None
        assert result.structuredContent["error_code"] == "INVALID_ARGUMENT"
    connect.assert_not_awaited()
    assert valid_password(b"x" * 127)
    assert not any(
        valid_password(bad) for bad in (b"", b"x" * 128, b"a\rb", b"\n", b"\0")
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows child process flags")
@pytest.mark.parametrize(
    ("status", "data", "error"),
    [
        (0, b"synthetic-ui", None),
        (0, b"bad\ninput", "APPROVAL_UNAVAILABLE"),
        (1, b"", "APPROVAL_UNAVAILABLE"),
        (2, b"", "APPROVAL_UNAVAILABLE"),
        (4, b"", "APPROVAL_CANCELLED"),
        (None, b"", "APPROVAL_TIMEOUT"),
    ],
)
async def test_private_approval_pipe(remote, monkeypatch, status, data, error):
    from ghosthand import sudo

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
    monkeypatch.setattr(sudo.sudo_prompt, "TIMEOUT_SECONDS", 0.02)
    if error:
        with pytest.raises(GhosthandError) as caught:
            await project.ssh_sudo_exec(**review)
        assert caught.value.error_code == error
        assert caught.value.details["process_state"] == "not_started"
        conn.create_process.assert_not_awaited()
    else:
        assert await sudo._approve_sudo(review) == data
    assert "review-only-marker" not in repr(spawn.call_args)
    assert "synthetic-ui" not in repr(spawn.call_args)
    assert (
        spawn.call_args.kwargs["stdin"]
        == spawn.call_args.kwargs["stdout"]
        == asyncio.subprocess.PIPE
    )
    assert child.kill.called == (status is None)


@pytest.mark.parametrize("failure", ["timeout", "disconnect", "cancel"])
async def test_sudo_interrupted_after_release(remote, monkeypatch, failure, process):
    project, connect, connection, _ = remote
    project.sudo_enabled = True
    monkeypatch.setattr(
        "ghosthand.sudo._approve_sudo", AsyncMock(return_value=b"synthetic")
    )
    released = asyncio.Event()
    proc = process("working\rpartial Bea\x1b[0mrer synthetic\r")

    async def open_process(command, **_):
        marker = shlex.split(command)[-3]
        proc.stderr.read.side_effect = [
            *marker,
            "-----BEGIN PRIVATE KEY-----synthetic",
            "",
        ]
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
        assert result["process_state"] == "unknown"
        assert result["stdout"] == "partial Bearer [REDACTED]"
        assert result["stderr"] == "[REDACTED PRIVATE KEY]"
    elif failure == "disconnect":
        with pytest.raises(GhosthandError) as caught:
            await task
        assert caught.value.details["process_state"] == "unknown"
        assert caught.value.error_code == "CONNECTION_FAILED"
        assert (
            caught.value.details["stdout"] == "partial Bearer [REDACTED]"
            and caught.value.details["exit_code"] is None
        )
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    connect.assert_awaited_once()
    connection.create_process.assert_awaited_once()
    proc.close.assert_called_once()
    assert not project._sudo_slot.locked()
