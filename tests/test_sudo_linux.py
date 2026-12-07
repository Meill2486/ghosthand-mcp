# pyright: standard
"""Opt-in real OpenSSH/sudo/PAM test in disposable WSL namespaces."""

import asyncio
import logging
import os
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock

import asyncssh
import pytest

from ghosthand.project import SSHProject
from ghosthand.settings import Settings


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["PASSWD", "NOPASSWD"])
async def test_isolated_sudo(tmp_path, monkeypatch, caplog, policy):
    distro = os.getenv("GHOSTHAND_SUDO_TEST_WSL")
    if not distro:
        pytest.skip(
            "set GHOSTHAND_SUDO_TEST_WSL to a WSL Ubuntu 22.04 test distribution"
        )
    caplog.set_level(logging.DEBUG)
    wsl = ["wsl.exe", "-d", distro, "-u", "root", "--exec"]

    async def wslpath(path):
        proc = await asyncio.create_subprocess_exec(
            *wsl, "wslpath", "-a", path.as_posix(), stdout=asyncio.subprocess.PIPE
        )
        data, _ = await proc.communicate()
        assert proc.returncode == 0
        return data.decode().strip()

    for name in ("client", "host"):
        key = asyncssh.generate_private_key("ssh-ed25519")
        (tmp_path / name).write_bytes(key.export_private_key())
        (tmp_path / (name + ".pub")).write_bytes(key.export_public_key())
    hosts = tmp_path / "known_hosts"
    hosts.write_bytes(b"localhost " + (tmp_path / "host.pub").read_bytes())
    fixture = Path(__file__).parent / "fixtures" / "sudo_sshd.sh"
    proxy = [
        *wsl,
        "unshare",
        "--mount",
        "--net",
        "--pid",
        "--fork",
        "--kill-child",
        "--mount-proc",
        "--propagation",
        "private",
        "sh",
        await wslpath(fixture),
        await wslpath(tmp_path),
        policy,
    ]
    connect = asyncssh.connect
    monkeypatch.setattr(
        asyncssh, "connect", lambda *a, **k: connect(*a, proxy_command=proxy, **k)
    )
    approve = AsyncMock(return_value=b"synthetic-pam-test")
    monkeypatch.setattr("ghosthand.sudo._approve_sudo", approve)
    monkeypatch.setenv("SSH_MCP_ENABLE_SUDO", "1")
    project = SSHProject(
        Settings(
            "localhost",
            "review",
            PurePosixPath("/work"),
            str(hosts),
            key=str(tmp_path / "client"),
        )
    )
    try:
        argv = [
            "/bin/sh",
            "-c",
            (
                'printf "uid=%s cwd=%s\\n" "$(id -u)" "$PWD"; '
                'printf "fake Password:" >&2; cat; exit 17'
            ),
        ]
        result = await project.ssh_sudo_exec(argv)
        assert result["exit_code"] == 17, result
        assert result["stdout"] == "uid=0 cwd=/work\n"
        assert result["stderr"] == "fake Password:"
        if policy == "PASSWD":
            after = await project.ssh_exec("/usr/bin/sudo -n /usr/bin/true")
            assert after["exit_code"] != 0 and "password" in after["stderr"]
            async with project._session() as (connection, _, _):
                await connection.run(
                    "/usr/bin/sudo -S -v", input="synthetic-pam-test\n", check=True
                )
                await connection.run("/usr/bin/sudo -n /usr/bin/true", check=True)
            approve.return_value = b"incorrect-synthetic"
            wrong = await project.ssh_sudo_exec(argv)
            assert wrong["error_code"] == "SUDO_NOT_STARTED" and wrong["exit_code"] != 0
            assert "incorrect-synthetic" not in repr(wrong)
        # Keep an unterminated password prompt separate from the next audit file.
        logs = await project.ssh_exec(r"find logs -type f -exec cat {} \; -printf '\n'")
        assert logs["exit_code"] == 0 and "uid=0" in logs["stdout"], logs
        assert not logs["stdout_truncated"]
        assert not any(
            word in repr(logs) for word in ("synthetic-pam-test", "incorrect-synthetic")
        )
        assert not any(
            word in caplog.text
            for word in ("synthetic-pam-test", "incorrect-synthetic")
        )
    finally:
        await project._close()
