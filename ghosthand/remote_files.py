from __future__ import annotations

import codecs
import difflib
import io
import re
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from hashlib import sha256
from pathlib import PurePosixPath
from stat import S_IMODE
from typing import TYPE_CHECKING, Annotated, Any, cast
from uuid import uuid4

import asyncssh
from asyncssh.constants import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SYMLINK,
)
from pydantic import ConfigDict, Field, with_config
from typing_extensions import TypedDict

from .errors import MISSING_PATH, GhosthandError

if TYPE_CHECKING:
    from .project import SSHProject


_DIRECTORY_ENTRY_TYPES = {
    FILEXFER_TYPE_DIRECTORY: "directory",
    FILEXFER_TYPE_REGULAR: "file",
    FILEXFER_TYPE_SYMLINK: "symlink",
}
_SFTP_READ_SIZE = 64 * 1024


def relative_path(value: str) -> PurePosixPath:
    if not value or "\0" in value or "\\" in value:
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "Expected a relative POSIX path within REMOTE_PROJECT_ROOT without '..'",
        )
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT",
            "Expected a relative POSIX path within REMOTE_PROJECT_ROOT without '..'",
        )
    return path


async def resolve_path(
    sftp: asyncssh.SFTPClient,
    root: PurePosixPath,
    path: PurePosixPath,
) -> PurePosixPath:
    resolved = PurePosixPath(await sftp.realpath(str(root / path)))
    if not resolved.is_relative_to(root) or ".." in resolved.parts:
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT", "Path resolves outside REMOTE_PROJECT_ROOT"
        )
    return resolved


async def _read_file_range(
    file: asyncssh.SFTPClientFile, start_line: int, end_line: int, limit: int
) -> dict[str, Any]:
    digest = sha256()
    # Carry incomplete UTF-8 and CRLF across reads, preserving the original line endings.
    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder("utf-8")("replace"), translate=False
    )
    content = io.StringIO()
    truncated = False
    complete_lines = 0
    partial_line = False
    while True:
        chunk = await file.read(_SFTP_READ_SIZE)
        digest.update(chunk)
        text = decoder.decode(chunk, final=not chunk)
        for fragment in io.StringIO(text, newline=""):
            if start_line <= complete_lines + 1 <= end_line and not truncated:
                remaining = limit - content.tell()
                content.write(fragment[:remaining])
                truncated = len(fragment) > remaining
            partial_line = not fragment.endswith(("\r", "\n"))
            if not partial_line:
                complete_lines += 1
        if not chunk:
            break
    return {
        "content": content.getvalue(),
        "content_truncated": truncated,
        "total_lines": complete_lines + int(partial_line),
        "sha256": digest.hexdigest(),
    }


async def _ensure_parent_dir(
    sftp: asyncssh.SFTPClient,
    root: PurePosixPath,
    rel_parent: PurePosixPath,
) -> PurePosixPath:
    """Resolve an existing parent directory within root, or create missing segments safely."""
    try:
        parent = await resolve_path(sftp, root, rel_parent)
        if (await sftp.stat(str(parent))).type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "PATH_NOT_FOUND", "Parent path component is not a directory"
            )
        return parent
    except MISSING_PATH:
        current = root
        for part in rel_parent.parts:
            if part in ("", "."):
                continue
            next_path = current / part
            try:
                attrs = await sftp.lstat(str(next_path))
                if attrs.type != FILEXFER_TYPE_DIRECTORY:
                    raise GhosthandError(
                        "PATH_NOT_FOUND", "Parent path component is not a directory"
                    )
            except MISSING_PATH:
                try:
                    await sftp.mkdir(str(next_path))
                except (asyncssh.SFTPFileAlreadyExists, asyncssh.SFTPFailure):
                    if (
                        await sftp.lstat(str(next_path))
                    ).type != FILEXFER_TYPE_DIRECTORY:
                        raise
            current = next_path
        return await resolve_path(sftp, root, rel_parent)


async def list_directory(
    project: SSHProject,
    details: dict[str, Any],
    rel_path: str,
    max_entries: int,
) -> dict[str, Any]:
    path = relative_path(rel_path)
    if not 1 <= max_entries <= 500:
        raise GhosthandError("INVALID_ARGUMENT", "Expected 1 <= max_entries <= 500")

    async def _op(
        _connection: asyncssh.SSHClientConnection,
        sftp: asyncssh.SFTPClient,
        root: PurePosixPath,
    ) -> dict[str, Any]:
        details["path"] = str(root / path)
        resolved = await resolve_path(sftp, root, path)
        details["path"] = str(resolved)
        parent = resolved.relative_to(root)
        entries = []
        skipped_entries = 0
        truncated = False
        # AsyncSSH declares an iterator but implements scandir as an async generator.
        scan = cast(
            AsyncGenerator[asyncssh.SFTPName, None],
            sftp.scandir(str(resolved).encode("utf-8")),
        )
        # Decode each filename separately so one invalid name doesn't abort the listing.
        async with aclosing(scan) as listing:
            async for entry in listing:
                raw_name = cast(
                    bytes, entry.filename
                )  # A bytes path yields bytes names.
                if raw_name in (b".", b".."):
                    continue
                if not raw_name or any(c in raw_name for c in b"/\\\0"):
                    skipped_entries += 1
                    continue
                try:
                    name = raw_name.decode("utf-8")
                except UnicodeDecodeError:
                    skipped_entries += 1
                    continue
                if len(entries) == max_entries:
                    truncated = True
                    break
                entries.append(
                    {
                        "path": str(parent / name),
                        "type": _DIRECTORY_ENTRY_TYPES.get(entry.attrs.type, "other"),
                        "size": entry.attrs.size,
                    }
                )
        return {
            "entries": entries,
            "truncated": truncated,
            "skipped_entries": skipped_entries,
        }

    return {**await project._run_idempotent(_op), **details}


async def read_file(
    project: SSHProject,
    details: dict[str, Any],
    rel_path: str,
    start_line: int,
    end_line: int,
) -> dict[str, Any]:
    path = relative_path(rel_path)
    if start_line < 1 or end_line < start_line:
        raise GhosthandError("INVALID_ARGUMENT", "Expected 1 <= start_line <= end_line")

    async def _op(
        _connection: asyncssh.SSHClientConnection,
        sftp: asyncssh.SFTPClient,
        root: PurePosixPath,
    ) -> dict[str, Any]:
        details["path"] = str(root / path)
        resolved = str(await resolve_path(sftp, root, path))
        details["path"] = resolved
        if not await sftp.isfile(resolved):
            raise GhosthandError("PATH_NOT_FOUND", "rel_path must be a regular file")
        async with sftp.open(resolved, "rb") as file:
            return await _read_file_range(
                file, start_line, end_line, project.settings.output_limit
            )

    return {**await project._run_idempotent(_op), **details}


@with_config(ConfigDict(extra="forbid"))
class TextEdit(TypedDict):
    old_text: Annotated[str, Field(min_length=1)]
    new_text: str


def _apply_patch(
    original: bytearray, edits: list[TextEdit], path: PurePosixPath, limit: int
) -> tuple[bytes, dict[str, Any]]:
    try:
        before = original.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise GhosthandError(
            "INVALID_ARGUMENT", "Destination must contain valid UTF-8"
        ) from None

    after = before
    for index, edit in enumerate(edits, 1):
        old = edit["old_text"]
        start = after.find(old)
        if start < 0 or after.find(old, start + 1) >= 0:
            raise GhosthandError(
                "PATCH_MATCH_FAILED", f"Edit {index} must match exactly once"
            )
        after = after[:start] + edit["new_text"] + after[start + len(old) :]

    encoding = "utf-8-sig" if original.startswith(codecs.BOM_UTF8) else "utf-8"
    try:
        data = after.encode(encoding)
    except UnicodeEncodeError:
        raise GhosthandError(
            "INVALID_ARGUMENT", "Replacement must be valid UTF-8"
        ) from None
    lines = difflib.unified_diff(
        list(io.StringIO(before, newline="")),
        list(io.StringIO(after, newline="")),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=0,
    )
    preview = io.StringIO()
    truncated = False
    for line in lines:
        if not line.endswith(("\r", "\n")):
            line += "\n\\ No newline at end of file\n"
        remaining = limit - preview.tell()
        preview.write(line[:remaining])
        if len(line) > remaining:
            truncated = True
            break
    return data, {"diff": preview.getvalue(), "diff_truncated": truncated}


async def update_file(
    project: SSHProject,
    details: dict[str, Any],
    rel_path: str,
    content: bytes | list[TextEdit],
    expected_sha256: str | None,
    create_only: bool,
) -> dict[str, Any]:
    path = relative_path(rel_path)
    if path == PurePosixPath("."):
        raise GhosthandError("INVALID_ARGUMENT", "rel_path must name a file")
    if create_only and expected_sha256 is not None:
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "create_only and expected_sha256 are mutually exclusive",
        )
    if isinstance(content, list) and expected_sha256 is None:
        raise GhosthandError("INVALID_ARGUMENT", "Patching requires expected_sha256")
    if expected_sha256 is not None and not re.fullmatch(
        r"[0-9a-fA-F]{64}", expected_sha256
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "expected_sha256 must be a 64-digit hexadecimal hash",
        )
    if isinstance(content, list) and (
        not content or any(not edit["old_text"] for edit in content)
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT", "Expected non-empty edits and old_text"
        )
    preview = {}

    async with project._write_lock, project._session() as (_, sftp, root):
        details["path"] = str(root / path)
        if isinstance(content, bytes):
            parent = await _ensure_parent_dir(sftp, root, path.parent)
        else:
            parent = await resolve_path(sftp, root, path.parent)
        destination = str(parent / path.name)
        details["path"] = destination
        existing = None
        with suppress(*MISSING_PATH):
            existing = await sftp.lstat(destination)

        if create_only and existing is not None:
            raise GhosthandError("TARGET_EXISTS", "Destination already exists")
        if existing is not None and existing.type != FILEXFER_TYPE_REGULAR:
            raise GhosthandError(
                "INVALID_ARGUMENT",
                "Existing destination must be a regular file",
            )
        original = bytearray()
        if expected_sha256 is not None:
            current_sha256 = None
            if existing is not None:
                digest = sha256()
                async with sftp.open(destination, "rb") as file:
                    while chunk := await file.read(_SFTP_READ_SIZE):
                        digest.update(chunk)
                        if isinstance(content, list):
                            original.extend(chunk)
                current_sha256 = digest.hexdigest()
            if current_sha256 != expected_sha256.lower():
                raise GhosthandError(
                    "SHA256_CONFLICT",
                    "SHA-256 conflict: destination has changed or is missing",
                    current_sha256=current_sha256,
                )

        if isinstance(content, list):
            data, preview = _apply_patch(
                original, content, path, project.settings.output_limit
            )
        else:
            data = content

        temporary = str(parent / f".ssh-mcp-{uuid4().hex}.tmp")
        created = False
        try:
            async with sftp.open(
                temporary, "xb", attrs=asyncssh.SFTPAttrs(permissions=0o600)
            ) as file:
                created = True
                if await file.write(data) != len(data):
                    raise GhosthandError("IO_ERROR", "Incomplete SFTP write")
            if existing is not None and existing.permissions is not None:
                with suppress(asyncssh.SFTPOpUnsupported):
                    await sftp.chmod(temporary, S_IMODE(existing.permissions))
            try:
                if create_only:
                    try:
                        await sftp.link(temporary, destination)
                        atomic_method = "hardlink"
                    except asyncssh.SFTPOpUnsupported:
                        await sftp.rename(temporary, destination)
                        atomic_method = "rename"
                elif existing is None:
                    await sftp.rename(temporary, destination)
                    atomic_method = "rename"
                else:
                    await sftp.posix_rename(temporary, destination)
                    atomic_method = "posix_rename"
            except asyncssh.SFTPFileAlreadyExists as exc:
                if existing is not None:
                    raise
                raise GhosthandError(
                    "TARGET_EXISTS", "Destination already exists"
                ) from exc
            except asyncssh.SFTPFailure as exc:
                if existing is None:
                    with suppress(*MISSING_PATH):
                        await sftp.lstat(destination)
                        raise GhosthandError(
                            "TARGET_EXISTS", "Destination already exists"
                        ) from exc
                raise
            except asyncssh.SFTPOpUnsupported as exc:
                raise GhosthandError(
                    "ATOMIC_UNSUPPORTED",
                    "Server does not support the required atomic write operation",
                ) from exc
            created = atomic_method == "hardlink"
        finally:
            if created:
                with suppress(asyncssh.SFTPError):
                    await sftp.remove(temporary)

    return {
        "bytes_written": len(data),
        "sha256": sha256(data).hexdigest(),
        "atomic_method": atomic_method,
        **preview,
        **details,
    }
