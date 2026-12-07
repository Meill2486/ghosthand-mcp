# pyright: standard
import json
import os
import subprocess
import sys
from contextlib import AsyncExitStack
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import asyncssh
import pytest
from mcp.types import CallToolResult

from ghosthand.linux_job import LOG_LIMIT
from ghosthand.mcp_server import create_server
from ghosthand.project import SSHProject
from ghosthand.settings import Settings


def test_linux_jobs():
    fixture = Path(__file__).parent / "fixtures" / "linux_jobs.py"
    if sys.platform == "linux":
        cmd = [sys.executable, str(fixture)]
    else:
        distro = os.environ.get("GHOSTHAND_JOB_TEST_WSL")
        if not distro:
            pytest.skip("set GHOSTHAND_JOB_TEST_WSL for the Linux process-group test")
        wsl = ["wsl.exe", "-d", distro, "--exec"]
        path = subprocess.check_output(
            [*wsl, "wslpath", "-a", fixture.as_posix()], text=True
        ).strip()
        cmd = [*wsl, "python3", path]
    source = Path(__file__).resolve().parents[1] / "ghosthand" / "linux_job.py"
    subprocess.run(cmd, input=source.read_bytes(), timeout=45, check=True)


async def test_paged_running_job(project_env):
    log = project_env / "log"
    initial = ("λ" * 4094 + "\npa\x1b[31mss").encode()
    log.write_bytes(initial)
    reads = []
    state = "running"

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return False

    class LogSFTP(asyncssh.SFTPServer):
        def read(self, file_obj, offset, size):
            reads.append((offset, size))
            return super().read(file_obj, offset, size)

    async def status(process):
        request = json.loads(await process.stdin.read())
        assert request["action"] == "status"
        process.stdout.write(
            json.dumps(
                {
                    "log_path": "/log",
                    "log_size": log.stat().st_size,
                    "state": state,
                    "exit_code": None if state == "running" else 0,
                    "duration_ms": 1,
                }
            )
        )
        process.exit(0)

    async with AsyncExitStack() as stack:
        key = asyncssh.generate_private_key("ssh-ed25519")
        listener = await stack.enter_async_context(
            await asyncssh.listen(
                "127.0.0.1",
                0,
                config=None,
                server_factory=Server,
                server_host_keys=[key],
                sftp_factory=lambda channel: LogSFTP(channel, chroot=str(project_env)),
                process_factory=status,
            )
        )
        port = listener.get_port()
        hosts = project_env / "known_hosts"
        hosts.write_bytes(f"[127.0.0.1]:{port} ".encode() + key.export_public_key())
        cfg = Settings("127.0.0.1", "test", PurePosixPath("/"), str(hosts), port=port)
        project = SSHProject(cfg)
        stack.push_async_callback(project._close)
        job = "b" * 32
        first = await project.ssh_job_status(job, offset=4093)
        assert first["content"] == "λ\n" and first["next_offset"] == 4095
        assert reads == [(0, len(initial))]

        delta = (
            b"word=synthetic-value\n-----BEGIN OPENSSH PRIVATE KEY-----\nprivate-body\n"
        )
        with log.open("ab") as stream:
            stream.write(delta)
        await project._close()
        page = await project.ssh_job_status(job, offset=first["next_offset"], length=12)
        assert page["content"] == "password=[RE"
        assert reads == [(0, len(initial)), (len(initial), len(delta))]
        reads.clear()
        same = await project.ssh_job_status(job, offset=page["available_chars"])
        assert same["content"] == "" and not reads

        with log.open("ab") as stream:
            stream.write(b"-----END OPENSSH PRIVATE KEY-----\nnext")
        another = SSHProject(cfg)
        stack.push_async_callback(another._close)
        reply = await create_server(another).call_tool(
            "ssh_job_status", {"job_id": job, "offset": page["next_offset"]}
        )
        assert isinstance(reply, CallToolResult) and reply.structuredContent
        tail = reply.structuredContent
        assert tail["content"] == "DACTED]\n[REDACTED PRIVATE KEY]\n"
        previous_size = log.stat().st_size
        assert reads == [(0, previous_size)]
        reads.clear()
        with log.open("ab") as stream:
            stream.write(b"x" * LOG_LIMIT)
        state = "exited"
        truncated = await another.ssh_job_status(
            job, offset=tail["next_offset"], length=5
        )
        assert truncated["content"] == "nextx" and truncated["log_truncated"]
        assert sum(size for _, size in reads) == LOG_LIMIT + 1 - previous_size
        reads.clear()
        end = await another.ssh_job_status(job, offset=truncated["available_chars"])
        assert end["content"] == "" and end["log_truncated"] and not reads


@pytest.mark.parametrize(
    ("tool", "args", "code"),
    [
        ("ssh_job_status", {"job_id": "../etc"}, "INVALID_ARGUMENT"),
        ("ssh_job_status", {"job_id": "b" * 32, "offset": -1}, "INVALID_ARGUMENT"),
        ("ssh_job_kill", {"job_id": "b" * 31}, "INVALID_ARGUMENT"),
        ("ssh_job_start", {"command": "true", "cwd": ".."}, "PATH_OUTSIDE_ROOT"),
    ],
)
async def test_invalid_requests(remote, tool, args, code):
    project, connect, _, _ = remote
    reply = await create_server(project).call_tool(tool, args)
    assert isinstance(reply, CallToolResult) and reply.structuredContent
    assert reply.structuredContent["error_code"] == code
    connect.assert_not_awaited()


async def test_start_rejects_realpath_escape(remote):
    project, _, connection, sftp = remote
    sftp.realpath.side_effect = ["/workspace", "/outside"]
    reply = await create_server(project).call_tool(
        "ssh_job_start", {"command": "true", "cwd": "link"}
    )
    assert isinstance(reply, CallToolResult) and reply.structuredContent
    assert reply.structuredContent["error_code"] == "PATH_OUTSIDE_ROOT"
    connection.create_process.assert_not_called()


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("ssh_job_start", {"command": "true"}),
        ("ssh_job_kill", {"job_id": "c" * 32}),
    ],
)
async def test_uncertain_delivery_includes_id_without_retry(remote, tool, args):
    project, connect, connection, _ = remote
    connection.run = AsyncMock(side_effect=ConnectionResetError)
    reply = await create_server(project).call_tool(tool, args)
    assert isinstance(reply, CallToolResult) and reply.structuredContent
    assert reply.structuredContent["error_code"] == "CONNECTION_FAILED"
    assert len(reply.structuredContent["details"]["job_id"]) == 32
    connect.assert_awaited_once()
    connection.run.assert_awaited_once()
