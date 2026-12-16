import io
import struct
import unittest

from bvd.framing import MAX_INCOMING, MAX_OUTGOING, FramingError, MessageTooLarge, read_message, write_message


class _ChunkedReader:
    def __init__(self, data: bytes, chunk_size: int):
        self._data = data
        self._chunk_size = chunk_size
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._data):
            return b""
        take = self._chunk_size if size < 0 else min(size, self._chunk_size)
        chunk = self._data[self._pos:self._pos + take]
        self._pos += len(chunk)
        return chunk


class FramingTest(unittest.TestCase):
    def test_roundtrip_utf8(self):
        buf = io.BytesIO()
        write_message(buf, {"id": 1, "type": "hello", "t": "会員限定"})
        buf.seek(0)
        self.assertEqual(read_message(buf), {"id": 1, "type": "hello", "t": "会員限定"})

    def test_prefix_is_native_endian_uint32_of_body_length(self):
        buf = io.BytesIO()
        write_message(buf, {"a": 1})
        raw = buf.getvalue()
        self.assertEqual(struct.unpack("=I", raw[:4])[0], len(raw) - 4)

    def test_eof_returns_none(self):
        self.assertIsNone(read_message(io.BytesIO(b"")))

    def test_truncated_header_raises(self):
        with self.assertRaises(FramingError):
            read_message(io.BytesIO(b"\x01\x02"))

    def test_zero_length_raises(self):
        with self.assertRaises(FramingError):
            read_message(io.BytesIO(struct.pack("=I", 0)))

    def test_truncated_body_raises(self):
        with self.assertRaises(FramingError):
            read_message(io.BytesIO(struct.pack("=I", 10) + b"{}"))

    def test_incoming_limit_rejects_without_reading_body(self):
        for declared in (MAX_INCOMING + 1, 0xFFFFFFFF):
            buf = io.BytesIO(struct.pack("=I", declared) + b"should-not-be-read")
            with self.assertRaises(MessageTooLarge):
                read_message(buf)
            self.assertEqual(buf.tell(), 4)

    def test_incoming_limit_accepts_max_size(self):
        prefix = b'{"x":"'
        suffix = b'"}'
        pad = "a" * (MAX_INCOMING - len(prefix) - len(suffix))
        body = prefix + pad.encode("ascii") + suffix
        self.assertEqual(len(body), MAX_INCOMING)
        msg = read_message(io.BytesIO(struct.pack("=I", len(body)) + body))
        self.assertEqual(msg, {"x": pad})

    def test_chunked_reads_reassemble_message(self):
        buf = io.BytesIO()
        payload = {"id": 42, "type": "probe", "data": "x" * 100}
        write_message(buf, payload)
        reader = _ChunkedReader(buf.getvalue(), chunk_size=3)
        self.assertEqual(read_message(reader), payload)

    def test_outgoing_limit(self):
        buf = io.BytesIO()
        with self.assertRaises(MessageTooLarge):
            write_message(buf, {"x": "a" * MAX_OUTGOING})
        self.assertEqual(buf.getvalue(), b"")


if __name__ == "__main__":
    unittest.main()
