from __future__ import annotations

import io
import json
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass
from threading import Lock
from typing import Final

_OBJECT_OPEN: Final = ord("{")
_OBJECT_CLOSE: Final = ord("}")
_ARRAY_OPEN: Final = ord("[")
_ARRAY_CLOSE: Final = ord("]")
_STRING_QUOTE: Final = ord('"')
_ESCAPE: Final = ord("\\")
_COLON: Final = ord(":")
_COMMA: Final = ord(",")
_WHITESPACE_BYTES: Final = frozenset(b" \t\r\n")

JSON_STREAM_CHUNK_BYTES: Final = 64 * 1024
INLINE_REPLAY_THRESHOLD_BYTES: Final = 256 * 1024
MAX_REPLAY_BODY_BYTES: Final = 32 * 1024 * 1024
MAX_POD_REPLAY_BYTES: Final = 512 * 1024 * 1024


class ReplayBodyLimitExceeded(Exception):
    """Raised when a request body replay spool exceeds its configured byte cap."""


@dataclass(frozen=True, slots=True)
class TopLevelMember:
    key: str
    value_start: int
    value_end: int


@dataclass(frozen=True, slots=True)
class TopLevelObjectScan:
    members: tuple[TopLevelMember, ...]
    close_index: int


def _iter_chunked_bytes(data: bytes, chunk_size: int) -> Iterator[bytes]:
    view: Final = memoryview(data)
    for offset in range(0, len(view), chunk_size):
        yield bytes(view[offset : offset + chunk_size])


def iter_json_bytes(value: object, *, chunk_size: int = JSON_STREAM_CHUNK_BYTES) -> Iterator[bytes]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    pending: Final = bytearray()
    for part in json.JSONEncoder().iterencode(value):
        encoded = part.encode("utf-8")
        if not encoded:
            continue
        if len(pending) + len(encoded) < chunk_size:
            pending.extend(encoded)
            continue
        if pending:
            needed = chunk_size - len(pending)
            pending.extend(encoded[:needed])
            yield bytes(pending)
            pending.clear()
            encoded = encoded[needed:]
        if len(encoded) >= chunk_size:
            yield from _iter_chunked_bytes(encoded, chunk_size)
        elif encoded:
            pending.extend(encoded)
    if pending:
        yield bytes(pending)


async def aiter_json_bytes(value: object, *, chunk_size: int = JSON_STREAM_CHUNK_BYTES) -> AsyncIterator[bytes]:
    for chunk in iter_json_bytes(value, chunk_size=chunk_size):
        yield chunk


def _iter_payload_strings(value: object) -> Iterator[str]:
    stack: Final[list[object]] = [value]  # mutable-ok: iterative walk avoids recursion depth limits
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
            continue
        if isinstance(item, Mapping):
            stack.extend(item.keys())
            stack.extend(item.values())
            continue
        if isinstance(item, (list, tuple, set, frozenset)):
            stack.extend(item)


def _contains_string_longer_than(value: object, max_chars: int) -> bool:
    return any(len(text) > max_chars for text in _iter_payload_strings(value))


def json_payload_requires_streaming(value: object, *, threshold_chars: int = JSON_STREAM_CHUNK_BYTES) -> bool:
    """Return whether JSON string content is large enough to warrant chunked provider encoding."""
    total_chars = 0  # rebind-ok: running string-size total while walking the payload
    for text in _iter_payload_strings(value):
        total_chars += len(text)
        if total_chars > threshold_chars:
            return True
    return False


def bounded_json_dumps(
    value: object,
    *,
    max_chars: int,
    default: Callable[[object], object] | None = None,
) -> str | None:
    """Serialize to JSON text only while it fits within ``max_chars``, else return None."""
    if max_chars < 0 or _contains_string_longer_than(value, max_chars):
        return None
    encoder: Final = json.JSONEncoder(default=default)
    output: Final = io.StringIO()
    for part in encoder.iterencode(value):
        if output.tell() + len(part) > max_chars:
            return None
        output.write(part)
    return output.getvalue()


def _skip_whitespace(body: bytes, index: int) -> int:
    cursor = index  # rebind-ok: scan cursor
    while cursor < len(body) and body[cursor] in _WHITESPACE_BYTES:
        cursor += 1
    return cursor


def _scan_string_end(body: bytes, index: int) -> int | None:
    cursor = index + 1  # rebind-ok: scan cursor
    while cursor < len(body):
        byte = body[cursor]
        if byte == _ESCAPE:
            cursor += 2
            continue
        if byte == _STRING_QUOTE:
            return cursor + 1
        cursor += 1
    return None


def _scan_container_end(body: bytes, index: int) -> int | None:
    depth = 0  # rebind-ok: nesting counter
    cursor = index  # rebind-ok: scan cursor
    while cursor < len(body):
        byte = body[cursor]
        if byte == _STRING_QUOTE:
            string_end = _scan_string_end(body, cursor)
            if string_end is None:
                return None
            cursor = string_end
            continue
        if byte in (_OBJECT_OPEN, _ARRAY_OPEN):
            depth += 1
        elif byte in (_OBJECT_CLOSE, _ARRAY_CLOSE):
            depth -= 1
            if depth == 0:
                return cursor + 1
            if depth < 0:
                return None
        cursor += 1
    return None


def _scan_value_end(body: bytes, index: int) -> int | None:
    cursor = _skip_whitespace(body, index)  # rebind-ok: scan cursor
    if cursor >= len(body):
        return None
    byte: Final = body[cursor]
    if byte == _STRING_QUOTE:
        return _scan_string_end(body, cursor)
    if byte in (_OBJECT_OPEN, _ARRAY_OPEN):
        return _scan_container_end(body, cursor)
    while (
        cursor < len(body)
        and body[cursor] not in _WHITESPACE_BYTES
        and body[cursor] not in (_COMMA, _OBJECT_CLOSE, _ARRAY_CLOSE)
    ):
        cursor += 1
    return cursor if cursor > index else None


def scan_top_level_object(body: bytes) -> TopLevelObjectScan | None:
    """Locate every top-level member of a JSON object without parsing the values."""
    cursor = _skip_whitespace(body, 0)  # rebind-ok: scan cursor
    if cursor >= len(body) or body[cursor] != _OBJECT_OPEN:
        return None
    cursor = _skip_whitespace(body, cursor + 1)
    if cursor < len(body) and body[cursor] == _OBJECT_CLOSE:
        return TopLevelObjectScan(members=(), close_index=cursor)

    members: Final[list[TopLevelMember]] = []  # mutable-ok: scanner accumulates members in order
    while True:
        if cursor >= len(body) or body[cursor] != _STRING_QUOTE:
            return None
        key_end = _scan_string_end(body, cursor)
        if key_end is None:
            return None
        try:
            key = json.loads(body[cursor:key_end])
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(key, str):
            return None
        cursor = _skip_whitespace(body, key_end)
        if cursor >= len(body) or body[cursor] != _COLON:
            return None
        value_start = _skip_whitespace(body, cursor + 1)
        value_end = _scan_value_end(body, value_start)
        if value_end is None:
            return None
        members.append(TopLevelMember(key=key, value_start=value_start, value_end=value_end))
        cursor = _skip_whitespace(body, value_end)
        if cursor >= len(body):
            return None
        if body[cursor] == _OBJECT_CLOSE:
            return TopLevelObjectScan(members=tuple(members), close_index=cursor)
        if body[cursor] != _COMMA:
            return None
        cursor = _skip_whitespace(body, cursor + 1)


def rewrite_top_level_string_member(body: bytes, key: str, value: str) -> bytes | None:
    """Rewrite one top-level string member in place, avoiding a full body re-serialization.

    Returns ``None`` when ``body`` is not a JSON object this scanner can splice, so the
    caller can fall back to its previous serialization path.
    """
    scan: Final = scan_top_level_object(body)
    if scan is None:
        return None
    encoded_value: Final = json.dumps(value).encode("utf-8")
    matches: Final = tuple(member for member in scan.members if member.key == key)
    if matches:
        target: Final = matches[-1]
        return body[: target.value_start] + encoded_value + body[target.value_end :]
    encoded_key: Final = json.dumps(key).encode("utf-8")
    separator: Final = b", " if scan.members else b""
    return body[: scan.close_index] + separator + encoded_key + b": " + encoded_value + body[scan.close_index :]


class _ProcessSpoolBudget:
    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._used_bytes = 0
        self._lock = Lock()

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    def try_reserve(self, byte_count: int) -> bool:
        with self._lock:
            if self._used_bytes + byte_count > self._max_bytes:
                return False
            self._used_bytes += byte_count
            return True

    def release(self, byte_count: int) -> None:
        with self._lock:
            self._used_bytes = max(0, self._used_bytes - byte_count)


_PROCESS_SPOOL_BUDGET: Final = _ProcessSpoolBudget(MAX_POD_REPLAY_BYTES)


def _open_spool(inline_threshold_bytes: int) -> tempfile.SpooledTemporaryFile[bytes]:
    return tempfile.SpooledTemporaryFile(  # closed by RequestBodySpool.close
        max_size=inline_threshold_bytes
    )


class RequestBodySpool:
    """Request-scoped temp file holding an opaque request body for replay across retries.

    Small bodies stay in memory (``SpooledTemporaryFile`` rolls to disk past the inline
    threshold). Callers must close the spool on completion, disconnect, or error.
    """

    def __init__(
        self,
        *,
        inline_threshold_bytes: int = INLINE_REPLAY_THRESHOLD_BYTES,
        max_bytes: int = MAX_REPLAY_BODY_BYTES,
        budget: _ProcessSpoolBudget = _PROCESS_SPOOL_BUDGET,
    ) -> None:
        if inline_threshold_bytes < 0 or max_bytes < 0:
            raise ValueError("spool byte limits must be non-negative")
        self._max_bytes = max_bytes
        self._budget = budget
        self._spool: tempfile.SpooledTemporaryFile[bytes] = _open_spool(inline_threshold_bytes)
        self._size = 0
        self._closed = False

    @property
    def size(self) -> int:
        return self._size

    @property
    def closed(self) -> bool:
        return self._closed

    def write(self, chunk: bytes) -> None:
        if self._closed:
            raise ValueError("cannot write to a closed request body spool")
        if self._size + len(chunk) > self._max_bytes:
            raise ReplayBodyLimitExceeded(f"request body replay exceeds the {self._max_bytes}-byte spool limit")
        if not self._budget.try_reserve(len(chunk)):
            raise ReplayBodyLimitExceeded(
                f"request body replay exceeds the {self._budget.max_bytes}-byte process spool limit"
            )
        try:
            self._spool.write(chunk)
        except BaseException:
            self._budget.release(len(chunk))
            raise
        self._size += len(chunk)

    def iter_chunks(self, *, chunk_size: int = JSON_STREAM_CHUNK_BYTES) -> Iterator[bytes]:
        if self._closed:
            raise ValueError("cannot read from a closed request body spool")
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self._spool.seek(0)
        while True:
            chunk = self._spool.read(chunk_size)
            if not chunk:
                break
            yield chunk

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._spool.close()
        finally:
            self._budget.release(self._size)
            self._size = 0

    def __enter__(self) -> RequestBodySpool:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()


class ReiterableJSONBody:
    """Async JSON body that restarts from the beginning for every consumer, including HTTP retries."""

    def __init__(self, value: object) -> None:
        self._value = value

    def __aiter__(self) -> AsyncIterator[bytes]:
        return aiter_json_bytes(self._value)


class SyncReiterableJSONBody:
    """Sync JSON body that restarts from the beginning for every consumer, including HTTP retries."""

    def __init__(self, value: object) -> None:
        self._value = value

    def __iter__(self) -> Iterator[bytes]:
        return iter_json_bytes(self._value)


class ReplayableJSONBody:
    """Streams a JSON value while spooling it, so a retry can replay the same bytes."""

    def __init__(
        self,
        value: object,
        *,
        spool: RequestBodySpool | None = None,
        max_bytes: int = MAX_REPLAY_BODY_BYTES,
    ) -> None:
        self._value = value
        self._spool = spool if spool is not None else RequestBodySpool(max_bytes=max_bytes)
        self._spooled = False

    def _stream_and_spool(self) -> Iterator[bytes]:
        try:
            for chunk in iter_json_bytes(self._value):
                self._spool.write(chunk)
                yield chunk
        except BaseException:
            self.close()
            raise
        self._spooled = True

    def iter_content(self) -> Iterator[bytes]:
        if self._spooled:
            return self._spool.iter_chunks()
        return self._stream_and_spool()

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self.aiter_content()

    async def aiter_content(self) -> AsyncIterator[bytes]:
        iterator = self.iter_content()  # rebind-ok: local iteration handle
        try:
            for chunk in iterator:
                yield chunk
        except BaseException:
            close = getattr(iterator, "close", None)
            if callable(close):
                close()
            self.close()
            raise

    def iter_replay(self) -> Iterator[bytes]:
        if not self._spooled:
            raise RuntimeError("the request body has not finished spooling")
        return self._spool.iter_chunks()

    def close(self) -> None:
        self._spool.close()

    def __enter__(self) -> ReplayableJSONBody:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()
