"""OHScrcpy wire protocol (client side).

Frame layout, all integers big-endian:

    +--------+--------+------------------+
    | type   | length | payload          |
    | u32    | u32    | <length> bytes   |
    +--------+--------+------------------+

Packet types:
    0x01 HEARTBEAT    empty payload. Device echoes it back.
    0x02 VIDEO_CONFIG u32 width, u32 height, u32 sps_len, u32 pps_len,
                      sps bytes, pps bytes.
    0x03 VIDEO_FRAME  u32 flags (bit0 = key frame), u64 pts_ms,
                      Annex-B H.264 data.
    0x04 AUDIO_CONFIG u32 sample_rate, u32 channels, u32 format
                      (1 = S16LE PCM).
    0x05 AUDIO_FRAME  u32 flags (bit0 = microphone source), u64 pts_ms,
                      raw PCM S16LE data.
    0x06 DISPLAY_INFO u32 width, u32 height, u32 rotation (0..3,
                      NativeDisplayManager_Rotation). 显示逻辑尺寸与
                      绝对旋转角；随会话开始（0x02 之后）发送，屏幕旋转时
                      重发。编码流尺寸不变（正方形画布）。采集带的方向以
                      会话起始方向为准，SessionRunner 把首个 0x06 的旋转角
                      作为基线归一成相对旋转角再交给解码器裁剪/转正与旋窗。
    0x10 CONTROL      u8 cmd, then:
                        TOUCH_*: f32 x, f32 y   (normalized 0..1)
                        KEY_*:   u32 key code
    0x11 VIDEO_PARAM  u32 bitrate_bps (big-endian). Client asks the device
                      encoder to switch bitrate at runtime (device clamps
                      500000..200000000).

Key code space for 0x10 KEY_*:
    1 BACK, 2 HOME, 3 POWER, 4 VOLUME_UP, 5 VOLUME_DOWN.
    Values >= 0x100 are raw Linux evdev key codes offset by 0x100
    (KEY_A=30 is sent as 0x11E, KEY_LEFTCTRL=29 as 0x11D, ...).
    The offset keeps them distinguishable from the logical 1..5 values
    (evdev KEY_ESC is 1, so a bare pass-through would alias BACK).
    Shift state is preserved by the client sending shift key events
    like any other key.
"""

import struct

PKT_HEARTBEAT = 0x01
PKT_VIDEO_CONFIG = 0x02
PKT_VIDEO_FRAME = 0x03
PKT_AUDIO_CONFIG = 0x04
PKT_AUDIO_FRAME = 0x05
PKT_DISPLAY_INFO = 0x06
PKT_CONTROL = 0x10
PKT_VIDEO_PARAM = 0x11

FLAG_KEYFRAME = 0x01
AUDIO_FLAG_MIC = 0x01
AUDIO_FMT_S16LE = 1

CMD_TOUCH_DOWN = 1
CMD_TOUCH_MOVE = 2
CMD_TOUCH_UP = 3
CMD_KEY_DOWN = 4
CMD_KEY_UP = 5

KEY_BACK = 1
KEY_HOME = 2
KEY_POWER = 3
KEY_VOLUME_UP = 4
KEY_VOLUME_DOWN = 5

# Raw Linux evdev key codes are sent as KEY_PASSTHROUGH_BASE + code.
KEY_PASSTHROUGH_BASE = 0x100

MAX_PAYLOAD = 16 * 1024 * 1024

_HEADER = struct.Struct(">II")
_CONFIG_HEAD = struct.Struct(">IIII")
_FRAME_HEAD = struct.Struct(">IQ")
_AUDIO_CONFIG_HEAD = struct.Struct(">III")
_TOUCH_BODY = struct.Struct(">Bff")
_KEY_BODY = struct.Struct(">BI")


class ProtocolError(Exception):
    """Raised when a packet cannot be encoded or decoded."""


class Packet(object):
    __slots__ = ("type", "payload")

    def __init__(self, pkt_type, payload):
        self.type = pkt_type
        self.payload = payload

    def __repr__(self):
        return "Packet(type=0x%02x, payload_len=%d)" % (self.type, len(self.payload))


class Protocol(object):
    """Stateless pack/unpack helpers shared by the client and the tests."""

    @staticmethod
    def pack(pkt_type, payload=b""):
        if not isinstance(payload, (bytes, bytearray)):
            raise ProtocolError("payload must be bytes")
        if len(payload) > MAX_PAYLOAD:
            raise ProtocolError(
                "payload too large: %d > %d" % (len(payload), MAX_PAYLOAD)
            )
        return _HEADER.pack(int(pkt_type), len(payload)) + bytes(payload)

    @staticmethod
    def unpack(buffer):
        """Parse as many complete packets as possible.

        Returns (packets, remainder). ``remainder`` is the bytes of a
        trailing partial packet and must be fed back into the next call.
        Raises ProtocolError when the stream cannot be resynchronized
        (declared length above MAX_PAYLOAD).
        """
        packets = []
        offset = 0
        total = len(buffer)
        while total - offset >= _HEADER.size:
            pkt_type, length = _HEADER.unpack_from(buffer, offset)
            if length > MAX_PAYLOAD:
                raise ProtocolError(
                    "declared payload length %d exceeds limit %d (stream desync?)"
                    % (length, MAX_PAYLOAD)
                )
            end = offset + _HEADER.size + length
            if end > total:
                break
            payload = bytes(buffer[offset + _HEADER.size:end])
            packets.append(Packet(pkt_type, payload))
            offset = end
        return packets, bytes(buffer[offset:])

    # ---- builders -------------------------------------------------

    @staticmethod
    def heartbeat():
        return Protocol.pack(PKT_HEARTBEAT)

    @staticmethod
    def video_config(width, height, sps, pps):
        sps = bytes(sps)
        pps = bytes(pps)
        payload = _CONFIG_HEAD.pack(
            int(width) & 0xFFFFFFFF,
            int(height) & 0xFFFFFFFF,
            len(sps),
            len(pps),
        ) + sps + pps
        return Protocol.pack(PKT_VIDEO_CONFIG, payload)

    @staticmethod
    def video_frame(flags, pts_ms, data):
        payload = _FRAME_HEAD.pack(
            int(flags) & 0xFFFFFFFF, int(pts_ms) & 0xFFFFFFFFFFFFFFFF
        ) + bytes(data)
        return Protocol.pack(PKT_VIDEO_FRAME, payload)

    @staticmethod
    def audio_config(sample_rate, channels, fmt=AUDIO_FMT_S16LE):
        payload = _AUDIO_CONFIG_HEAD.pack(
            int(sample_rate) & 0xFFFFFFFF,
            int(channels) & 0xFFFFFFFF,
            int(fmt) & 0xFFFFFFFF,
        )
        return Protocol.pack(PKT_AUDIO_CONFIG, payload)

    @staticmethod
    def audio_frame(flags, pts_ms, data):
        payload = _FRAME_HEAD.pack(
            int(flags) & 0xFFFFFFFF, int(pts_ms) & 0xFFFFFFFFFFFFFFFF
        ) + bytes(data)
        return Protocol.pack(PKT_AUDIO_FRAME, payload)

    @staticmethod
    def control_touch(cmd, x, y):
        if cmd not in (CMD_TOUCH_DOWN, CMD_TOUCH_MOVE, CMD_TOUCH_UP):
            raise ProtocolError("not a touch command: %d" % cmd)
        return Protocol.pack(PKT_CONTROL, _TOUCH_BODY.pack(cmd, float(x), float(y)))

    @staticmethod
    def control_key(cmd, code):
        if cmd not in (CMD_KEY_DOWN, CMD_KEY_UP):
            raise ProtocolError("not a key command: %d" % cmd)
        return Protocol.pack(PKT_CONTROL, _KEY_BODY.pack(cmd, int(code) & 0xFFFFFFFF))

    @staticmethod
    def set_bitrate(bitrate_bps):
        body = struct.pack(">I", int(bitrate_bps) & 0xFFFFFFFF)
        return Protocol.pack(PKT_VIDEO_PARAM, body)

    # ---- parsers (device -> client video packets) ------------------

    @staticmethod
    def parse_video_config(payload):
        if len(payload) < _CONFIG_HEAD.size:
            raise ProtocolError("video config payload truncated")
        width, height, sps_len, pps_len = _CONFIG_HEAD.unpack_from(payload, 0)
        need = _CONFIG_HEAD.size + sps_len + pps_len
        if len(payload) < need:
            raise ProtocolError(
                "video config payload truncated (want %d, got %d)"
                % (need, len(payload))
            )
        sps = bytes(payload[_CONFIG_HEAD.size:_CONFIG_HEAD.size + sps_len])
        pps = bytes(payload[_CONFIG_HEAD.size + sps_len:need])
        return width, height, sps, pps

    @staticmethod
    def parse_video_frame(payload):
        if len(payload) < _FRAME_HEAD.size:
            raise ProtocolError("video frame payload truncated")
        flags, pts_ms = _FRAME_HEAD.unpack_from(payload, 0)
        data = bytes(payload[_FRAME_HEAD.size:])
        return flags, pts_ms, data

    @staticmethod
    def parse_audio_config(payload):
        if len(payload) < _AUDIO_CONFIG_HEAD.size:
            raise ProtocolError("audio config payload truncated")
        return _AUDIO_CONFIG_HEAD.unpack_from(payload, 0)

    @staticmethod
    def parse_audio_frame(payload):
        if len(payload) < _FRAME_HEAD.size:
            raise ProtocolError("audio frame payload truncated")
        flags, pts_ms = _FRAME_HEAD.unpack_from(payload, 0)
        data = bytes(payload[_FRAME_HEAD.size:])
        return flags, pts_ms, data

    @staticmethod
    def parse_display_info(payload):
        if len(payload) < 12:
            raise ProtocolError("display info payload truncated")
        width, height, rotation = struct.unpack_from(">III", payload, 0)
        return width, height, rotation


def nal_is_idr(data):
    """按 Annex-B NAL 类型识别 IDR。

    实测部分 HarmonyOS 编码器不置 AVCODEC_BUFFER_FLAGS_SYNC_FRAME，
    设备侧 keyframe 标志可能恒为 0；不能只在标志为真时才补 SPS/PPS，
    否则 ffmpeg 永远拿不到参数集，表现为黑屏。
    """
    i = 0
    n = len(data)
    while i + 3 < n:
        j = data.find(b"\x00\x00\x01", i)
        if j < 0 or j + 3 >= n:
            return False
        if (data[j + 3] & 0x1F) == 5:
            return True
        i = j + 3
    return False
