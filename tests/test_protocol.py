"""Protocol round-trip tests: packing, sticky packets, half packets."""

import os
import struct
import sys
import unittest

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client")
)

import protocol as P  # noqa: E402

FAKE_SPS = bytes([
    0x00, 0x00, 0x00, 0x01, 0x67, 0x42, 0xC0, 0x1E, 0xD9, 0x00, 0x50,
    0x05, 0xBA, 0x10, 0x00, 0x00, 0x03, 0x00, 0x10, 0x00, 0x00, 0x03,
    0x03, 0xC8, 0xF1, 0x83, 0x19, 0x60,
])
FAKE_PPS = bytes([0x00, 0x00, 0x00, 0x01, 0x68, 0xCE, 0x3C, 0x80])
FAKE_IDR = bytes(range(64))  # arbitrary payload, wire-level only


def feed(stream, chunk_size):
    """Feed a stream in fixed-size chunks; return (packets, remainder)."""
    packets = []
    buf = b""
    for i in range(0, len(stream), chunk_size):
        buf += stream[i:i + chunk_size]
        new_packets, buf = P.Protocol.unpack(buf)
        packets.extend(new_packets)
    return packets, buf


class TestProtocolPack(unittest.TestCase):
    def test_heartbeat_roundtrip(self):
        packed = P.Protocol.heartbeat()
        self.assertEqual(len(packed), 8)
        packets, rest = P.Protocol.unpack(packed)
        self.assertEqual(rest, b"")
        self.assertEqual(len(packets), 1)
        self.assertEqual(packets[0].type, P.PKT_HEARTBEAT)
        self.assertEqual(packets[0].payload, b"")

    def test_video_config_roundtrip(self):
        packed = P.Protocol.video_config(1280, 720, FAKE_SPS, FAKE_PPS)
        packets, rest = P.Protocol.unpack(packed)
        self.assertEqual(rest, b"")
        width, height, sps, pps = P.Protocol.parse_video_config(packets[0].payload)
        self.assertEqual((width, height), (1280, 720))
        self.assertEqual(sps, FAKE_SPS)
        self.assertEqual(pps, FAKE_PPS)

    def test_video_frame_roundtrip(self):
        packed = P.Protocol.video_frame(P.FLAG_KEYFRAME, 123456789, FAKE_IDR)
        packets, _ = P.Protocol.unpack(packed)
        flags, pts, data = P.Protocol.parse_video_frame(packets[0].payload)
        self.assertEqual(flags, P.FLAG_KEYFRAME)
        self.assertEqual(pts, 123456789)
        self.assertEqual(data, FAKE_IDR)

    def test_control_touch_roundtrip(self):
        packed = P.Protocol.control_touch(P.CMD_TOUCH_DOWN, 0.5, 0.25)
        packets, _ = P.Protocol.unpack(packed)
        pkt = packets[0]
        self.assertEqual(pkt.type, P.PKT_CONTROL)
        cmd, x, y = struct.unpack(">Bff", pkt.payload)
        self.assertEqual(cmd, P.CMD_TOUCH_DOWN)
        self.assertAlmostEqual(x, 0.5, places=6)
        self.assertAlmostEqual(y, 0.25, places=6)

    def test_control_touch_float_precision(self):
        packed = P.Protocol.control_touch(P.CMD_TOUCH_MOVE, 0.1234567, 0.9876543)
        packets, _ = P.Protocol.unpack(packed)
        _, x, y = struct.unpack(">Bff", packets[0].payload)
        self.assertAlmostEqual(x, 0.1234567, places=5)
        self.assertAlmostEqual(y, 0.9876543, places=5)

    def test_control_key_roundtrip(self):
        code = P.KEY_PASSTHROUGH_BASE + 30  # KEY_A
        packed = P.Protocol.control_key(P.CMD_KEY_DOWN, code)
        packets, _ = P.Protocol.unpack(packed)
        cmd, got = struct.unpack(">BI", packets[0].payload)
        self.assertEqual(cmd, P.CMD_KEY_DOWN)
        self.assertEqual(got, code)

    def test_control_invalid_cmd_rejected(self):
        with self.assertRaises(P.ProtocolError):
            P.Protocol.control_touch(99, 0.5, 0.5)
        with self.assertRaises(P.ProtocolError):
            P.Protocol.control_key(P.CMD_TOUCH_DOWN, 1)

    def test_pack_rejects_bad_payload_type(self):
        with self.assertRaises(P.ProtocolError):
            P.Protocol.pack(P.PKT_HEARTBEAT, "not-bytes")


class TestProtocolUnpack(unittest.TestCase):
    def _stream(self):
        return (
            P.Protocol.heartbeat()
            + P.Protocol.video_config(640, 480, FAKE_SPS, FAKE_PPS)
            + P.Protocol.video_frame(P.FLAG_KEYFRAME, 42, FAKE_IDR)
        )

    def test_sticky_packets_single_read(self):
        stream = self._stream()
        packets, rest = P.Protocol.unpack(stream)
        self.assertEqual(rest, b"")
        self.assertEqual([p.type for p in packets],
                         [P.PKT_HEARTBEAT, P.PKT_VIDEO_CONFIG, P.PKT_VIDEO_FRAME])

    def test_fragmented_feeds(self):
        stream = self._stream()
        for chunk in (1, 3, 7, 13):
            packets, rest = feed(stream, chunk)
            self.assertEqual(rest, b"", "chunk=%d" % chunk)
            self.assertEqual(
                [p.type for p in packets],
                [P.PKT_HEARTBEAT, P.PKT_VIDEO_CONFIG, P.PKT_VIDEO_FRAME],
                "chunk=%d" % chunk,
            )
            _, pts, data = P.Protocol.parse_video_frame(packets[2].payload)
            self.assertEqual(pts, 42)
            self.assertEqual(data, FAKE_IDR)

    def test_half_packet_split(self):
        stream = self._stream()
        cut = len(stream) - 5  # frame packet missing its last 5 bytes
        packets, rest = P.Protocol.unpack(stream[:cut])
        self.assertEqual(len(packets), 2)
        self.assertGreater(len(rest), 0)
        packets2, rest2 = P.Protocol.unpack(rest + stream[cut:])
        self.assertEqual(rest2, b"")
        self.assertEqual(len(packets2), 1)
        self.assertEqual(packets2[0].type, P.PKT_VIDEO_FRAME)

    def test_partial_header_needs_more(self):
        packets, rest = P.Protocol.unpack(b"\x00\x00")
        self.assertEqual(packets, [])
        self.assertEqual(rest, b"\x00\x00")

    def test_empty_buffer(self):
        packets, rest = P.Protocol.unpack(b"")
        self.assertEqual(packets, [])
        self.assertEqual(rest, b"")

    def test_oversized_length_rejected(self):
        header = struct.pack(">II", P.PKT_VIDEO_FRAME, P.MAX_PAYLOAD + 1)
        with self.assertRaises(P.ProtocolError):
            P.Protocol.unpack(header)

    def test_unknown_packet_type_passthrough(self):
        stream = P.Protocol.pack(0x77, b"abc")
        packets, rest = P.Protocol.unpack(stream)
        self.assertEqual(rest, b"")
        self.assertEqual(packets[0].type, 0x77)
        self.assertEqual(packets[0].payload, b"abc")


if __name__ == "__main__":
    unittest.main()
