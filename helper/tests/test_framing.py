import io
import struct
import unittest

from bvd.framing import MAX_OUTGOING, FramingError, MessageTooLarge, read_message, write_message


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

    def test_truncated_body_raises(self):
        with self.assertRaises(FramingError):
            read_message(io.BytesIO(struct.pack("=I", 10) + b"{}"))

    def test_outgoing_limit(self):
        buf = io.BytesIO()
        with self.assertRaises(MessageTooLarge):
            write_message(buf, {"x": "a" * MAX_OUTGOING})
        self.assertEqual(buf.getvalue(), b"")


if __name__ == "__main__":
    unittest.main()
