from __future__ import annotations

import asyncio
import io
import re
from typing import Any, Literal
from uuid import uuid4

from .errors import GhosthandError

_OUTPUT_CAPTURE_CHARS = 200_000
_OUTPUT_CACHE_SIZE = 8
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
        self._context = "\n"
        self._hide_line = False

    def _append_visible(self, text: str) -> None:
        super().append(text)

    def _filter_credentials(self, text: str) -> None:
        visible = []
        for part in re.finditer(r"[^\r\n]+|[\r\n]+", text):
            segment = part[0]
            if segment[0] in "\r\n":
                visible.append(segment)
                self._context = "\n"
                self._hide_line = False
            elif not self._hide_line:
                data = self._context + segment
                match = _CREDENTIAL_PREFIX.search(data)
                if match:
                    visible.extend(
                        (segment[: match.end() - len(self._context)], "[REDACTED]")
                    )
                    self._hide_line = True
                    self._context = ""
                else:
                    visible.append(segment)
                    # Keep a full field name and its boundary, even across runs of spaces.
                    compact = re.sub(r"[ \t]+", " ", data)
                    self._context = compact[-32:]
        self._append_visible("".join(visible))

    def append(self, chunk: str, *, final: bool = False) -> None:
        data = self._pending + chunk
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


class PagedOutputBuffer(RedactedOutputBuffer):
    def __init__(self, limit: int):
        super().__init__(limit)
        self.capture = io.StringIO()

    def _append_visible(self, text: str) -> None:
        super()._append_visible(text)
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
