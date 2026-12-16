/*
 * OHScrcpy wire protocol (device side).
 *
 * Same byte layout as client/protocol.py:
 *   u32 type | u32 payload_len (big-endian) | payload
 *
 * proto_send_packet() is NOT thread safe with respect to other senders
 * on the same fd: callers must hold a shared send mutex when a control
 * thread and a video sender thread write to the same socket.
 */
#ifndef OHSCRCPY_PROTOCOL_H
#define OHSCRCPY_PROTOCOL_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define PROTO_PKT_HEARTBEAT 0x01u
#define PROTO_PKT_VIDEO_CONFIG 0x02u
#define PROTO_PKT_VIDEO_FRAME 0x03u
#define PROTO_PKT_AUDIO_CONFIG 0x04u
#define PROTO_PKT_AUDIO_FRAME 0x05u
/* Device -> client: 显示逻辑尺寸与旋转角（NativeDisplayManager_Rotation
 * 0..3）。0x02 之后随会话开始发送，屏幕旋转时重发；编码流尺寸不随之
 * 改变（正方形画布），客户端据此裁剪/转正画面与旋转窗口。
 * Payload 12 B: u32 width, u32 height, u32 rotation. */
#define PROTO_PKT_DISPLAY_INFO 0x06u
#define PROTO_PKT_CONTROL 0x10u
/* Client -> device: runtime video parameter. Payload: u32 bitrate_bps
 * (device clamps 500000..200000000). */
#define PROTO_PKT_VIDEO_PARAM 0x11u
/* Device -> client: control backend capability (12 B payload, see
 * proto_send_control_caps). Sent at session start and on change. */
#define PROTO_PKT_CONTROL_CAPS 0x20u
/* Client -> device: opt into device-side (accessibility) injection.
 * Payload: u32 magic = PROTO_AEA_MAGIC. Without it the device keeps
 * ignoring 0x10 touch events (old GUI behaviour). */
#define PROTO_PKT_AEA_ARM 0x2Fu
#define PROTO_AEA_MAGIC 0x41454131u /* "AEA1" */

#define PROTO_CAPS_TOUCH_AEA 0x01u
#define PROTO_CAPS_REASON_READY 0u
#define PROTO_CAPS_REASON_NO_EXT 1u
#define PROTO_CAPS_REASON_INJECT_ERR 2u
#define PROTO_CAPS_REASON_DISABLED 3u

#define PROTO_FLAG_KEYFRAME 0x01u
#define PROTO_AUDIO_FLAG_MIC 0x01u
#define PROTO_AUDIO_FMT_S16LE 1u

#define PROTO_CMD_TOUCH_DOWN 1u
#define PROTO_CMD_TOUCH_MOVE 2u
#define PROTO_CMD_TOUCH_UP 3u
#define PROTO_CMD_KEY_DOWN 4u
#define PROTO_CMD_KEY_UP 5u

#define PROTO_KEY_BACK 1u
#define PROTO_KEY_HOME 2u
#define PROTO_KEY_POWER 3u
#define PROTO_KEY_VOLUME_UP 4u
#define PROTO_KEY_VOLUME_DOWN 5u

/* Raw Linux evdev codes arrive as PROTO_KEY_PASSTHROUGH_BASE + code.
 * The offset avoids aliasing the logical 1..5 keys (evdev KEY_ESC == 1). */
#define PROTO_KEY_PASSTHROUGH_BASE 0x100u

#define PROTO_MAX_PAYLOAD (16u * 1024u * 1024u)

typedef enum {
    PROTO_UNPACK_ERROR = -1,
    PROTO_UNPACK_NEED_MORE = 0,
    PROTO_UNPACK_OK = 1
} ProtoUnpackResult;

typedef struct {
    uint8_t cmd;      /* PROTO_CMD_* */
    uint8_t is_key;   /* 1 for key events, 0 for touch events */
    float x, y;       /* normalized 0..1, touch only */
    uint32_t code;    /* key code, key only */
} ProtoControlEvent;

/* Allocate header+payload into *out_buf; caller frees with proto_free().
 * Returns 0 on success, negative errno-like value on failure. */
int proto_pack(uint32_t type, const uint8_t *payload, uint32_t payload_len,
               uint8_t **out_buf, uint32_t *out_len);
void proto_free(uint8_t *buf);

/* Blocking write loop. Returns 0 or negative errno-like value. */
int proto_send_all(int fd, const uint8_t *data, size_t len);

/* Convenience senders (caller still owns the send mutex). */
int proto_send_packet(int fd, uint32_t type, const uint8_t *payload,
                      uint32_t payload_len);
int proto_send_heartbeat(int fd, uint64_t dev_ms);
int proto_send_video_config(int fd, uint32_t width, uint32_t height,
                            const uint8_t *sps, uint32_t sps_len,
                            const uint8_t *pps, uint32_t pps_len);
int proto_send_video_frame(int fd, uint32_t flags, uint64_t pts_ms,
                           const uint8_t *data, uint32_t len);
int proto_send_audio_config(int fd, uint32_t sample_rate, uint32_t channels,
                            uint32_t format);
int proto_send_audio_frame(int fd, uint32_t flags, uint64_t pts_ms,
                           const uint8_t *data, uint32_t len);
/* 0x06: u32 width, u32 height, u32 rotation. */
int proto_send_display_info(int fd, uint32_t width, uint32_t height,
                            uint32_t rotation);
/* 0x20: u8 ver(1), u8 caps, u8 reason, u8 rsv, u32 width, u32 height. */
int proto_send_control_caps(int fd, uint32_t caps, uint32_t reason,
                            uint32_t width, uint32_t height);

/* Pure builders (no socket I/O) used by the senders and by host tests.
 * Caller frees *out_buf with proto_free(). */
int proto_build_video_config(uint32_t width, uint32_t height,
                             const uint8_t *sps, uint32_t sps_len,
                             const uint8_t *pps, uint32_t pps_len,
                             uint8_t **out_buf, uint32_t *out_len);
int proto_build_video_frame(uint32_t flags, uint64_t pts_ms,
                            const uint8_t *data, uint32_t len,
                            uint8_t **out_buf, uint32_t *out_len);
int proto_build_audio_config(uint32_t sample_rate, uint32_t channels,
                             uint32_t format, uint8_t **out_buf,
                             uint32_t *out_len);
int proto_build_audio_frame(uint32_t flags, uint64_t pts_ms,
                            const uint8_t *data, uint32_t len,
                            uint8_t **out_buf, uint32_t *out_len);
int proto_build_display_info(uint32_t width, uint32_t height,
                             uint32_t rotation, uint8_t **out_buf,
                             uint32_t *out_len);

/* Stateless incremental parser. On PROTO_UNPACK_OK the caller consumes
 * *consumed_out bytes from its accumulation buffer; payload_out points
 * into the caller's buffer and is valid until the buffer is modified. */
ProtoUnpackResult proto_unpack(const uint8_t *buf, size_t avail,
                               uint32_t *type_out, const uint8_t **payload_out,
                               uint32_t *payload_len_out, size_t *consumed_out);

/* Decode a 0x10 control payload. */
ProtoUnpackResult proto_parse_control(const uint8_t *payload, uint32_t len,
                                      ProtoControlEvent *ev);

#ifdef __cplusplus
}
#endif

#endif /* OHSCRCPY_PROTOCOL_H */
