# pyright: standard
import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import PurePosixPath
from unittest.mock import Mock

import asyncssh
import pytest
from asyncssh.constants import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SYMLINK,
)

from ghosthand.errors import GhosthandError
from ghosthand.settings import OUTPUT_LIMIT


@pytest.mark.parametrize(
    "path",
    ["../private", "inside/../../private", "/etc/passwd", "sub\\file", "\0"],
)
async def test_all_tools_reject_unsafe_relative_paths(remote, path):
    project, connect, _, _ = remote
    for call in (
        project.ssh_exec("true", cwd=path),
        project.ssh_search("needle", sub_path=path),
        project.ssh_ls(path),
        project.ssh_read_file(path),
        project.ssh_write_file(path, "text"),
    ):
        with pytest.raises(ValueError, match="relative POSIX path"):
            await call
    connect.assert_not_called()


async def test_canonical_root_blocks_symlink_and_prefix_escape(remote, remote_root):
    project, _, connection, sftp = remote
    resolved = {
        remote_root: "/canonical/project",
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
        project.ssh_ls("jump"),
        project.ssh_read_file("jump"),
        project.ssh_write_file("jump/file", "text"),
    ):
        with pytest.raises(GhosthandError, match="outside") as error:
            await call
        assert error.value.error_code == "PATH_OUTSIDE_ROOT"
        assert error.value.details["target"] == "developer@example.com:22"
    sftp.open.assert_not_called()
    sftp.scandir.assert_not_called()


async def test_ls_returns_project_relative_entries_and_caps_results(
    remote, remote_root
):
    project, _, connection, sftp = remote
    finished = Mock()

    async def listing(_path):
        try:
            for name, kind, size in (
                (b".", FILEXFER_TYPE_DIRECTORY, None),
                (b"..", FILEXFER_TYPE_DIRECTORY, None),
                (b"../invalid", FILEXFER_TYPE_REGULAR, 0),
                (b".hidden", FILEXFER_TYPE_REGULAR, 5),
                (b"legacy-\xff.txt", FILEXFER_TYPE_REGULAR, 1),
                (b"invalid\\name", FILEXFER_TYPE_REGULAR, 2),
                (b"link", FILEXFER_TYPE_SYMLINK, 3),
                ("子目录".encode(), FILEXFER_TYPE_DIRECTORY, None),
            ):
                yield asyncssh.SFTPName(
                    name, attrs=asyncssh.SFTPAttrs(type=kind, size=size)
                )
        finally:
            finished()

    sftp.scandir.side_effect = listing
    result = await project.ssh_ls("sub", max_entries=2)
    assert result["path"] == f"{remote_root}/sub"
    assert result["entries"] == [
        {"path": "sub/.hidden", "type": "file", "size": 5},
        {"path": "sub/link", "type": "symlink", "size": 3},
    ]
    assert result["truncated"]
    assert result["skipped_entries"] == 3
    finished.assert_called_once()
    result = await project.ssh_ls("sub", max_entries=3)
    assert result["entries"][-1] == {
        "path": "sub/子目录",
        "type": "directory",
        "size": None,
    }
    assert not result["truncated"]
    assert result["skipped_entries"] == 3
    sftp.scandir.assert_called_with(f"{remote_root}/sub".encode())
    connection.create_process.assert_not_called()


async def test_read_returns_slice_and_hash_of_original_bytes(
    remote, mock_files, remote_root
):
    project, _, _, sftp = remote
    original = b"one\r\n\xfftwo\nthree"
    events, _ = mock_files(sftp, original)
    result = await project.ssh_read_file("file", 2, 2)
    assert {k: result[k] for k in ("content", "total_lines", "sha256")} == {
        "content": "\ufffdtwo\n",
        "total_lines": 3,
        "sha256": sha256(original).hexdigest(),
    }
    events.open.assert_called_once_with(f"{remote_root}/file", "rb")


@pytest.mark.parametrize("start,end", [(1, 9), (2, 2), (3, 4), (5, 5)])
async def test_read_across_utf8_and_newline_boundaries(
    remote, monkeypatch, start, end, mock_files
):
    project, _, _, sftp = remote
    monkeypatch.setattr("ghosthand.remote_files._SFTP_READ_SIZE", 1)
    original = "🙂\r\n二\r\r末\u2028".encode() + b"\xe2\x82"
    mock_files(sftp, original)
    result = await project.ssh_read_file("file", start, end)
    lines = original.splitlines(keepends=True)
    assert result["content"] == b"".join(lines[start - 1 : end]).decode(
        errors="replace"
    )
    assert result["content_truncated"] is False
    assert result["total_lines"] == len(lines)
    assert result["sha256"] == sha256(original).hexdigest()


@pytest.mark.parametrize(
    "line_length", [OUTPUT_LIMIT - 2, OUTPUT_LIMIT - 1, 5 * OUTPUT_LIMIT]
)
async def test_read_long_line_counts_full_file_and_caps_decoded_characters(
    remote, line_length, mock_files
):
    project, _, _, sftp = remote
    line = "界" * line_length + "\r\n"
    original = ("skip\r\n" + line + "last\r").encode()
    mock_files(sftp, original)
    result = await project.ssh_read_file("file", 2, 2)
    assert result["content"] == line[:OUTPUT_LIMIT]
    assert result["content_truncated"] is (len(line) > OUTPUT_LIMIT)
    assert result["total_lines"] == 3
    assert result["sha256"] == sha256(original).hexdigest()


@pytest.mark.parametrize("patch", [False, True])
async def test_existing_write_is_atomic_and_preserves_permissions(
    remote, mock_files, remote_root, patch
):
    project, _, _, sftp = remote
    events, writer = mock_files(sftp, b"old")
    new = "新内容"
    expected = sha256(b"old").hexdigest()
    if patch:
        result = await project.ssh_patch_file(
            "file", [{"old_text": "old", "new_text": new}], expected
        )
    else:
        result = await project.ssh_write_file("file", new, expected)
    temporary = sftp.posix_rename.call_args.args[0]
    assert PurePosixPath(temporary).parent == PurePosixPath(remote_root)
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
    sftp.posix_rename.assert_awaited_once_with(temporary, f"{remote_root}/file")
    writer.write.assert_awaited_once_with(new.encode())
    assert {k: result[k] for k in ("bytes_written", "sha256", "atomic_method")} == {
        "bytes_written": len(new.encode()),
        "sha256": sha256(new.encode()).hexdigest(),
        "atomic_method": "posix_rename",
    }
    sftp.remove.assert_not_called()


@pytest.mark.parametrize("patch", [False, True])
async def test_write_conflict_never_opens_a_temporary_file(
    remote, mock_files, remote_root, patch
):
    project, _, _, sftp = remote
    newer = b"newer" * 50_000
    events, writer = mock_files(sftp, newer)
    with pytest.raises(GhosthandError, match="SHA-256 conflict") as error:
        expected = sha256(b"old").hexdigest()
        if patch:
            await project.ssh_patch_file(
                "file", [{"old_text": "old", "new_text": "mine"}], expected
            )
        else:
            await project.ssh_write_file("file", "mine", expected)
    assert error.value.error_code == "SHA256_CONFLICT"
    assert error.value.details["current_sha256"] == sha256(newer).hexdigest()
    assert error.value.details["path"] == f"{remote_root}/file"
    events.open.assert_called_once_with(f"{remote_root}/file", "rb")
    writer.write.assert_not_called()
    sftp.posix_rename.assert_not_called()


async def test_write_conflict_check_is_serialized(remote, mock_files, binary_reader):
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
async def test_new_file_creates_missing_parent_dirs_and_uses_rename(
    remote, realpath_accepts_missing, mock_files, remote_root
):
    project, _, _, sftp = remote
    mock_files(sftp)
    missing_parent = f"{remote_root}/sub"

    async def realpath(path):
        if (
            not realpath_accepts_missing
            and path == missing_parent
            and sftp.mkdir.await_count == 0
        ):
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


async def test_short_write_cleans_temp_without_replacing_destination(
    remote, mock_files
):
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


async def test_no_posix_rename_reports_unsupported_and_cleans_temp(remote, mock_files):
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
    with pytest.raises(ValueError, match="regular file"):
        await project.ssh_patch_file(
            "link", [{"old_text": "a", "new_text": ""}], "0" * 64
        )
    sftp.open.assert_not_called()


@pytest.mark.parametrize(
    ("original", "old", "code"),
    [
        (b"start aaa", "aa", "PATCH_MATCH_FAILED"),
        (b"start", "missing", "PATCH_MATCH_FAILED"),
        (b"start\xff", "a", "INVALID_ARGUMENT"),
        (None, "missing", "SHA256_CONFLICT"),
    ],
)
async def test_failed_patch_never_publishes(remote, mock_files, original, old, code):
    project, _, _, sftp = remote
    if original is None:
        sftp.lstat.side_effect = asyncssh.SFTPNoSuchFile("missing")
    _, writer = mock_files(sftp, original or b"")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_patch_file(
            "file",
            [
                {"old_text": "start", "new_text": "private replacement"},
                {"old_text": old, "new_text": ""},
            ],
            sha256(original or b"").hexdigest(),
        )
    assert error.value.error_code == code
    assert "private replacement" not in str(error.value.payload())
    writer.write.assert_not_called()
    sftp.mkdir.assert_not_called()
    sftp.posix_rename.assert_not_called()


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
async def test_create_only_maps_sftp_v3_race_and_cleans_temp(
    remote, hardlinks_supported, mock_files
):
    project, _, _, sftp = remote
    events, _ = mock_files(sftp)
    sftp.lstat.side_effect = [
        asyncssh.SFTPNoSuchFile("missing"),
        sftp.lstat.return_value,
    ]
    if hardlinks_supported:
        sftp.link.side_effect = asyncssh.SFTPFailure("generic failure")
    else:
        sftp.link.side_effect = asyncssh.SFTPOpUnsupported("no hardlink")
        sftp.rename.side_effect = asyncssh.SFTPFailure("generic failure")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("file", "new", create_only=True)
    assert error.value.error_code == "TARGET_EXISTS"
    sftp.remove.assert_awaited_once_with(events.open.call_args.args[0])


async def test_create_only_falls_back_to_rename_when_hardlink_unsupported(
    remote, mock_files
):
    project, _, _, sftp = remote
    mock_files(sftp)
    sftp.lstat.side_effect = asyncssh.SFTPNoSuchFile("missing")
    sftp.link.side_effect = asyncssh.SFTPOpUnsupported("no hardlink")
    result = await project.ssh_write_file("file", "new", create_only=True)
    assert result["atomic_method"] == "rename"
    sftp.rename.assert_awaited_once()
    sftp.remove.assert_not_called()


async def test_missing_path_and_missing_sha256_are_distinct(remote, remote_root):
    project, _, _, sftp = remote
    sftp.isfile.return_value = False
    sftp.lstat.side_effect = asyncssh.SFTPNoSuchFile("missing")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_read_file("missing.txt")
    assert error.value.error_code == "PATH_NOT_FOUND"
    assert error.value.details["path"] == f"{remote_root}/missing.txt"
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("missing.txt", "", sha256(b"").hexdigest())
    assert error.value.error_code == "SHA256_CONFLICT"
    assert error.value.details["current_sha256"] is None
