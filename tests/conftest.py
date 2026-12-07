import os
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest
from asyncssh.constants import FILEXFER_TYPE_DIRECTORY, FILEXFER_TYPE_REGULAR

from ghosthand.project import SSHProject
from ghosthand.settings import Settings


@pytest.fixture
def process():
    def build(stdout="", stderr="", exit_code=0):
        return SimpleNamespace(
            stdin=SimpleNamespace(write=Mock(), write_eof=Mock()),
            stdout=SimpleNamespace(
                read=AsyncMock(side_effect=[stdout, ""] if stdout else [""])
            ),
            stderr=SimpleNamespace(
                readline=AsyncMock(return_value="123\n"),
                read=AsyncMock(side_effect=[stderr, ""] if stderr else [""]),
            ),
            wait_closed=AsyncMock(),
            returncode=exit_code,
            close=Mock(),
        )

    return build


@pytest.fixture
def remote(monkeypatch, process, remote_root):
    sftp = SimpleNamespace(
        realpath=AsyncMock(side_effect=lambda path: path),
        isdir=AsyncMock(return_value=True),
        isfile=AsyncMock(return_value=True),
        scandir=Mock(),
        stat=AsyncMock(return_value=asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)),
        lstat=AsyncMock(
            return_value=asyncssh.SFTPAttrs(
                type=FILEXFER_TYPE_REGULAR, permissions=0o640
            )
        ),
        mkdir=AsyncMock(),
        open=Mock(),
        chmod=AsyncMock(),
        posix_rename=AsyncMock(),
        rename=AsyncMock(),
        link=AsyncMock(),
        remove=AsyncMock(),
        exit=Mock(),
        wait_closed=AsyncMock(),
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
    settings = Settings(
        "example.com", "developer", PurePosixPath(remote_root), "verified_hosts"
    )
    return SSHProject(settings), connect, connection, sftp


@pytest.fixture
def binary_reader():
    def build(data):
        stream = BytesIO(data)

        async def read(size):
            assert size > 0
            return stream.read(size)

        return SimpleNamespace(read=read)

    return build


@pytest.fixture
def mock_files(binary_reader):
    def build(sftp, original=b""):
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

    return build


@pytest.fixture
def project_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in list(os.environ):
        if name.startswith("SSH_") or name == "REMOTE_PROJECT_ROOT":
            monkeypatch.delenv(name)
    return tmp_path


@pytest.fixture
def remote_root():
    return "/srv/project"


@pytest.fixture
def server_script():
    return Path(__file__).resolve().parents[1] / "server.py"
