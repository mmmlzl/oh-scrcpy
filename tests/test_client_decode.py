"""Decode-path test without a real device.

A local TCP server plays the device side: it sends the 0x02 config packet
(SPS/PPS from tests/assets/fake.h264) followed by 0x03 frame packets.
The client-side H264Decoder must produce frames with the expected size.

Skips (with a clear message) when numpy / ffmpeg / the asset is missing;
regenerate the asset with scripts/gen_fake_stream.sh.
"""

import json
import os
import shutil
import socket
import sys
import threading
import time
import unittest

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client")
)

import protocol as P  # noqa: E402

try:
    import numpy as np  # noqa: F401
    HAVE_NUMPY = True
except ImportError:
    HAVE_NUMPY = False

ASSET = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "assets", "fake.h264")
META = ASSET[:-len(".h264")] + ".meta"
HAVE_FFMPEG = shutil.which(os.environ.get("FFMPEG", "ffmpeg")) is not None


def load_meta():
    try:
        with open(META, "r") as fp:
            return json.load(fp)
    except (OSError, ValueError):
        return {"width": 160, "height": 120, "fps": 10}


def split_annexb(data):
    """Split an Annex-B buffer into NAL units (start code included)."""
    positions = []
    index = 0
    while True:
        index = data.find(b"\x00\x00\x01", index)
        if index < 0:
            break
        start = index - 1 if index > 0 and data[index - 1] == 0 else index
        positions.append(start)
        index += 3
    positions = sorted(set(positions))
    nals = []
    for i, start in enumerate(positions):
        end = positions[i + 1] if i + 1 < len(positions) else len(data)
        if end > start:
            nals.append(data[start:end])
    return nals


def nal_type(nal):
    offset = 4 if nal.startswith(b"\x00\x00\x00\x01") else 3
    if len(nal) <= offset:
        return -1
    return nal[offset] & 0x1F


@unittest.skipUnless(
    HAVE_NUMPY, "numpy 未安装（pip install -r client/requirements.txt）"
)
@unittest.skipUnless(
    HAVE_FFMPEG, "未找到 ffmpeg（安装后加入 PATH，或设置 FFMPEG 环境变量）"
)
@unittest.skipUnless(
    os.path.isfile(ASSET),
    "缺少 tests/assets/fake.h264（运行 scripts/gen_fake_stream.sh 生成）",
)
class TestClientDecode(unittest.TestCase):
    def test_decode_simulated_device_stream(self):
        from decoder import H264Decoder

        meta = load_meta()
        width, height = int(meta["width"]), int(meta["height"])

        with open(ASSET, "rb") as fp:
            data = fp.read()
        nals = split_annexb(data)
        sps = next(n for n in nals if nal_type(n) == 7)
        pps = next(n for n in nals if nal_type(n) == 8)
        frames = [n for n in nals if nal_type(n) not in (7, 8)]
        self.assertGreaterEqual(len(frames), 5, "素材中可播放帧过少")

        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        device_errors = []
        device_done = threading.Event()

        def fake_device():
            try:
                conn, _ = server.accept()
                try:
                    conn.sendall(P.Protocol.video_config(width, height, sps, pps))
                    pts = 0
                    for nal in frames:
                        flags = P.FLAG_KEYFRAME if nal_type(nal) == 5 else 0
                        conn.sendall(P.Protocol.video_frame(flags, pts, nal))
                        pts += 33
                    time.sleep(1.5)  # give the decoder time to flush
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001 - reported to test
                device_errors.append(exc)
            finally:
                device_done.set()

        thread = threading.Thread(target=fake_device, daemon=True)
        thread.start()

        decoder = H264Decoder()
        sock = None
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            sock.settimeout(5)
            decoder.configure(width, height, sps, pps)

            buf = b""
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and decoder.frames_decoded < 5:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                packets, buf = P.Protocol.unpack(buf)
                for pkt in packets:
                    if pkt.type == P.PKT_VIDEO_FRAME:
                        flags, pts, nal = P.Protocol.parse_video_frame(pkt.payload)
                        decoder.feed(nal, bool(flags & P.FLAG_KEYFRAME), pts)

            self.assertGreaterEqual(
                decoder.frames_decoded, 5,
                "解码帧数不足（收到 %d 帧），检查 ffmpeg 是否支持 H.264 解码"
                % decoder.frames_decoded,
            )
            frame = decoder.get_frame()
            self.assertIsNotNone(frame)
            self.assertEqual(frame.shape[0], height)
            self.assertEqual(frame.shape[1], width)
            self.assertEqual(frame.shape[2], 3)
        finally:
            decoder.close()
            if sock is not None:
                sock.close()
            server.close()
            device_done.wait(timeout=5)

        self.assertFalse(device_errors, "模拟设备端线程异常: %r" % device_errors)


if __name__ == "__main__":
    unittest.main()
