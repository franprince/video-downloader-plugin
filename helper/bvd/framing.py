"""Native messaging framing: JSON bodies behind a 4-byte native-endian length."""

import json
import struct
from typing import BinaryIO

MAX_OUTGOING = 1024 * 1024  # Brave drops host-to-browser messages above 1 MB.
MAX_INCOMING = 4 * 1024 * 1024  # Cap incoming frames to prevent memory exhaustion.

_HEADER = struct.Struct("=I")


class FramingError(Exception):
    pass


class MessageTooLarge(FramingError):
    pass


def read_exact(stream: BinaryIO, size: int) -> bytes:
    """Read up to size bytes from stream, looping until size bytes are read or EOF is reached."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_message(stream: BinaryIO) -> dict | None:
    """Read one message. Returns None on a clean EOF."""
    header = read_exact(stream, _HEADER.size)
    if not header:
        return None
    if len(header) < _HEADER.size:
        raise FramingError("truncated length prefix")
    (length,) = _HEADER.unpack(header)
    if length == 0:
        raise FramingError("empty message")
    if length > MAX_INCOMING:
        raise MessageTooLarge(f"incoming message is {length} bytes, limit is {MAX_INCOMING}")
    body = read_exact(stream, length)
    if len(body) < length:
        raise FramingError(f"truncated body: expected {length} bytes, got {len(body)}")
    return json.loads(body.decode("utf-8"))


def encode_message(obj: dict) -> bytes:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_OUTGOING:
        raise MessageTooLarge(f"message is {len(body)} bytes, limit is {MAX_OUTGOING}")
    return body


def write_encoded_message(stream: BinaryIO, body: bytes) -> None:
    if len(body) > MAX_OUTGOING:
        raise MessageTooLarge(f"message is {len(body)} bytes, limit is {MAX_OUTGOING}")
    stream.write(_HEADER.pack(len(body)))
    stream.write(body)
    stream.flush()


def write_message(stream: BinaryIO, obj: dict) -> None:
    write_encoded_message(stream, encode_message(obj))
