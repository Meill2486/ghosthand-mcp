from __future__ import annotations

import asyncio
import io
import re
from typing import Any, Literal
from uuid import uuid4

from .errors import GhosthandError

_OUTPUT_CAPTURE_CHARS = 200_000
_OUTPUT_CACHE_SIZE = 8
_FRAME_LIMIT = 64 * 1024
OUTPUT_PAGE_CHARS = 8_000
_PRIVATE_KEY_BEGIN = re.compile(
    r"-----BEGIN ([A-Z0-9 -]{0,64}PRIVATE KEY(?: BLOCK)?)-----"
)
_CREDENTIAL_PREFIX = re.compile(
    r"(?<=[^a-z0-9])(?:bearer[ \t]|(?:aws_secret_access_key|openai_api_key|"
    r"""anthropic_api_key|github_token|password|secret(?:_key)?)['"]?[ \t]*[:=])""",
    re.IGNORECASE | re.ASCII,
)


class OutputBuffer:
    """Bounded stream collector keeping head (40%) and tail (60%) when truncated."""

    def __init__(self, limit: int):
        self.limit = limit
        self.total = 0
        self.head = ""
        self.tail = ""

    def append(self, chunk: str) -> None:
        self.total += len(chunk)
        remaining = self.limit - len(self.head)
        self.head += chunk[:remaining]
        self.tail = (self.tail + chunk)[-self.limit :]

    def display(self) -> str:
        if self.total <= self.limit:
            return self.head
        omitted = self.total - self.limit
        while True:
            marker = f"\n[... {omitted} characters omitted ...]\n"
            kept = self.limit - len(marker)
            if omitted == self.total - kept:
                break
            omitted = self.total - kept
        head_size = kept * 2 // 5
        tail_size = kept - head_size
        return self.head[:head_size] + marker + self.tail[-tail_size:]


class RedactedOutputBuffer(OutputBuffer):
    """Filter private key blocks and credential lines before collecting output."""

    def __init__(self, limit: int):
        super().__init__(limit)
        self._pending = ""
        self._key_end = ""
        self._context: str | None = "\n"
        self._hide_line = False
        self._escape: str = ""

    def _plain_text(self, chunk: str) -> str:
        if not self._escape and not re.search(r"[\x1b\x07\x08\x9b\x9d]", chunk):
            return chunk
        visible: list[str] = []
        for char in chunk:
            if char in "\r\n":
                self._escape = ""
            elif self._escape in ("osc", "osc-esc"):
                if char in "\a\x9c" or (self._escape == "osc-esc" and char == "\\"):
                    self._escape = ""
                else:
                    self._escape = "osc-esc" if char == "\x1b" else "osc"
                continue
            elif char == "\x1b":
                self._escape = "esc"
                continue
            elif char == "\x9b" or (self._escape == "esc" and char == "["):
                self._escape = "csi"
                continue
            elif char == "\x9d" or (self._escape == "esc" and char == "]"):
                self._escape = "osc"
                continue
            elif self._escape in ("esc", "intermediate") and " " <= char <= "~":
                self._escape = "intermediate" if char <= "/" else ""
                continue
            elif self._escape == "csi" and " " <= char <= "~":
                if char >= "@":
                    self._escape = ""
                continue
            else:
                self._escape = ""
                if char in "\a\b":
                    continue
            visible.append(char)
        return "".join(visible)

    def _append_visible(self, text: str) -> None:
        super().append(text)

    def _filter_credentials(self, text: str) -> None:
        visible: list[str] = []
        for part in re.finditer(r"[^\r\n]+|[\r\n]+", text):
            segment = part[0]
            if segment[0] in "\r\n":
                visible.append(segment)
                self._context = "\n"
                self._hide_line = False
                continue
            if self._hide_line:
                continue
            if self._context is not None:
                data = self._context + segment
                match = _CREDENTIAL_PREFIX.search(data)
                if match is None:
                    visible.append(segment)
                    # Keep a full field name and its boundary, even across runs of spaces.
                    compact = re.sub(r"[ \t]+", " ", data)
                    self._context = compact[-32:]
                    continue
                prefix_end = match.end() - len(self._context)
                visible.append(segment[:prefix_end])
                segment = segment[prefix_end:]
                self._context = None  # The prefix is complete; wait for a value.
            value = segment.lstrip()
            visible.append(segment[: len(segment) - len(value)])
            if value:
                visible.append("[REDACTED]")
                self._hide_line = True
        self._append_visible("".join(visible))

    def append(self, chunk: str, *, final: bool = False) -> None:
        data = self._pending + self._plain_text(chunk)
        start = 0
        while start < len(data):
            if self._key_end:
                end = data.find(self._key_end, start)
                if end < 0:
                    break
                start = end + len(self._key_end)
                self._key_end = ""
            else:
                match = _PRIVATE_KEY_BEGIN.search(data, start)
                if match is None:
                    break
                self._filter_credentials(
                    data[start : match.start()] + "[REDACTED PRIVATE KEY]"
                )
                self._key_end = f"-----END {match[1]}-----"
                start = match.end()

        # Retain enough characters to recognize an armor marker split across reads.
        end = len(data) if final else max(start, len(data) - 100)
        if not self._key_end:
            self._filter_credentials(data[start:end])
        self._pending = data[end:]


class TerminalOutputBuffer(RedactedOutputBuffer):
    """Collapse CR redraws after redaction so discarded frames cannot hide a key header."""

    def __init__(self, limit: int):
        super().__init__(limit)
        self._frame: io.StringIO = io.StringIO()
        self._cr: bool = False
        self._streaming: bool = False

    def _emit(self, text: str) -> None:
        super()._append_visible(text)

    def _append_visible(self, text: str) -> None:
        committed: list[str] = []
        for match in re.finditer(r"[^\r\n]+|[\r\n]", text):
            part = match[0]
            if part == "\n":
                committed.extend((self._frame.getvalue(), "\r\n" if self._cr else "\n"))
                self._frame = io.StringIO()
                self._streaming = self._cr = False
            elif part == "\r":
                self._cr = True
            else:
                if self._cr:
                    if self._streaming:
                        committed.append("\n")
                    self._frame = io.StringIO()
                    self._streaming = self._cr = False
                # shortcut: stream oversized frames intact, increase the bound for larger redraws.
                if (
                    not self._streaming
                    and self._frame.tell() + len(part) > _FRAME_LIMIT
                ):
                    committed.append(self._frame.getvalue())
                    self._frame = io.StringIO()
                    self._streaming = True
                if self._streaming:
                    committed.append(part)
                else:
                    self._frame.write(part)
        self._emit("".join(committed))

    def append(self, chunk: str, *, final: bool = False) -> None:
        super().append(chunk, final=final)
        if final:
            self._emit(self._frame.getvalue())
            self._frame = io.StringIO()


class PagedOutputBuffer(TerminalOutputBuffer):
    def __init__(self, limit: int):
        super().__init__(limit)
        self.capture = io.StringIO()

    def _emit(self, text: str) -> None:
        super()._emit(text)
        remaining = _OUTPUT_CAPTURE_CHARS - self.capture.tell()
        self.capture.write(text[:remaining])


async def collect_streams(
    process, stdout: OutputBuffer, stderr: OutputBuffer
) -> int | None:
    async def drain(reader, output):
        while chunk := await reader.read(8192):
            output.append(chunk)

    readers = [
        asyncio.create_task(drain(process.stdout, stdout)),
        asyncio.create_task(drain(process.stderr, stderr)),
    ]
    try:
        await asyncio.gather(*readers)
        await process.wait_closed()
        return process.returncode
    finally:
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


class OutputCache:
    def __init__(self):
        self._entries: dict[str, dict[str, tuple[str, int]]] = {}

    def store(self, streams: dict[str, PagedOutputBuffer]) -> str:
        if len(self._entries) >= _OUTPUT_CACHE_SIZE:
            del self._entries[next(iter(self._entries))]
        output_id = uuid4().hex
        self._entries[output_id] = {
            name: (stream.capture.getvalue(), stream.total)
            for name, stream in streams.items()
        }
        return output_id

    def page(
        self,
        output_id: str,
        stream: Literal["stdout", "stderr"],
        offset: int,
        length: int,
        limit: int,
    ) -> dict[str, Any]:
        if offset < 0 or length < 1:
            raise GhosthandError(
                "INVALID_ARGUMENT", "Expected offset >= 0 and length >= 1"
            )
        entry = self._entries.get(output_id)
        if entry is None:
            raise GhosthandError(
                "OUTPUT_NOT_FOUND", "Output ID is unknown or no longer cached"
            )
        content, total = entry[stream]
        end = offset + min(length, OUTPUT_PAGE_CHARS, limit)
        return {
            "stream": stream,
            "offset": offset,
            "content": content[offset:end],
            "next_offset": end if end < len(content) else None,
            "cached_chars": len(content),
            "total_chars": total,
        }
