"""Native messaging framing: JSON bodies behind a 4-byte native-endian length."""

import json
import struct
from typing import BinaryIO

MAX_OUTGOING = 1024 * 1024  # Brave drops host-to-browser messages above 1 MB.

_HEADER = struct.Struct("=I")


class FramingError(Exception):
    pass


class MessageTooLarge(FramingError):
    pass


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            break
        data += chunk
    return data


def read_message(stream: BinaryIO) -> dict | None:
    """Read one message. Returns None on a clean EOF."""
    header = _read_exact(stream, _HEADER.size)
    if not header:
        return None
    if len(header) < _HEADER.size:
        raise FramingError("truncated length prefix")
    (length,) = _HEADER.unpack(header)
    body = _read_exact(stream, length)
    if len(body) < length:
        raise FramingError(f"truncated body: expected {length} bytes, got {len(body)}")
    return json.loads(body.decode("utf-8"))


def write_message(stream: BinaryIO, obj: dict) -> None:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_OUTGOING:
        raise MessageTooLarge(f"message is {len(body)} bytes, limit is {MAX_OUTGOING}")
    stream.write(_HEADER.pack(len(body)) + body)
    stream.flush()
