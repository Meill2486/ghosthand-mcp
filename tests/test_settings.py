# pyright: standard
import asyncio
import json
import os
from pathlib import PurePosixPath
from unittest.mock import Mock

import pytest

from ghosthand.errors import GhosthandError
from ghosthand.project import SSHProject
from ghosthand.settings import Settings


def test_command_blacklist_precedence(project_env, monkeypatch):
    monkeypatch.setenv("SSH_HOST", "example.invalid")
    monkeypatch.setenv("SSH_USER", "tester")
    monkeypatch.setenv("REMOTE_PROJECT_ROOT", "/srv/project")
    assert Settings.from_env().command_blacklist == ()
    (project_env / ".env").write_text("""SSH_COMMAND_BLACKLIST='["a{2,4}"]'""")
    (rule,) = Settings.from_env().command_blacklist
    assert rule.search("prefix aaa")
    (project_env / ".ghosthand.env").write_text("SSH_COMMAND_BLACKLIST=")
    assert Settings.from_env().command_blacklist == ()
    monkeypatch.setenv("SSH_COMMAND_BLACKLIST", '["process"]')
    assert Settings.from_env().command_blacklist[0].pattern == "process"


@pytest.mark.parametrize(
    "raw",
    ["private[", '"private"', '["private",0]', '["private",""]', '["(?P<private>"]'],
)
def test_invalid_command_blacklist(project_env, monkeypatch, raw):
    monkeypatch.setenv("SSH_HOST", "example.invalid")
    monkeypatch.setenv("SSH_USER", "tester")
    monkeypatch.setenv("REMOTE_PROJECT_ROOT", "/srv/project")
    monkeypatch.setenv("SSH_COMMAND_BLACKLIST", raw)
    with pytest.raises(GhosthandError) as error:
        Settings.from_env()
    assert error.value.error_code == "CONFIG_INVALID"
    assert "private" not in json.dumps(error.value.payload())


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

    with pytest.raises(
        GhosthandError, match="Missing required SSH configuration"
    ) as error:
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
