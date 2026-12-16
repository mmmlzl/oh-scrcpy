#include "protocol.h"

#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0
#endif

/* ---- big-endian helpers (host endianness agnostic) ------------------ */

static void put_u32be(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v >> 24);
    p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);
    p[3] = (uint8_t)v;
}

static uint32_t get_u32be(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static void put_u64be(uint8_t *p, uint64_t v)
{
    put_u32be(p, (uint32_t)(v >> 32));
    put_u32be(p + 4, (uint32_t)v);
}

static float get_f32be(const uint8_t *p)
{
    uint32_t bits = get_u32be(p);
    float f;
    /* The integer value obtained from get_u32be already carries the
     * IEEE-754 bit pattern in host representation. */
    memcpy(&f, &bits, sizeof(f));
    return f;
}

/* ---- packing / sending ---------------------------------------------- */

int proto_pack(uint32_t type, const uint8_t *payload, uint32_t payload_len,
               uint8_t **out_buf, uint32_t *out_len)
{
    uint8_t *buf;

    if (out_buf == NULL || out_len == NULL)
        return -EINVAL;
    if (payload_len > PROTO_MAX_PAYLOAD)
        return -EINVAL;
    if (payload_len > 0 && payload == NULL)
        return -EINVAL;

    buf = (uint8_t *)malloc(8u + payload_len);
    if (buf == NULL)
        return -ENOMEM;

    put_u32be(buf, type);
    put_u32be(buf + 4, payload_len);
    if (payload_len > 0)
        memcpy(buf + 8, payload, payload_len);

    *out_buf = buf;
    *out_len = 8u + payload_len;
    return 0;
}

void proto_free(uint8_t *buf)
{
    free(buf);
}

int proto_send_all(int fd, const uint8_t *data, size_t len)
{
    size_t off = 0;

    while (off < len) {
        ssize_t n = send(fd, data + off, len - off, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return -errno;
        }
        if (n == 0)
            return -EPIPE;
        off += (size_t)n;
    }
    return 0;
}

int proto_send_packet(int fd, uint32_t type, const uint8_t *payload,
                      uint32_t payload_len)
{
    uint8_t *buf = NULL;
    uint32_t len = 0;
    int rc = proto_pack(type, payload, payload_len, &buf, &len);

    if (rc != 0)
        return rc;
    rc = proto_send_all(fd, buf, len);
    proto_free(buf);
    return rc;
}

/* 心跳回包携带 8 字节大端设备单调毫秒，客户端用最近 RTT 校准单程偏移，
 * 从而计算"设备采集→客户端显示"的绝对延迟。 */
int proto_send_heartbeat(int fd, uint64_t dev_ms)
{
    uint8_t payload[8];
    int i;

    for (i = 0; i < 8; i++)
        payload[i] = (uint8_t)(dev_ms >> (56 - 8 * i));
    return proto_send_packet(fd, PROTO_PKT_HEARTBEAT, payload, 8);
}

int proto_build_video_config(uint32_t width, uint32_t height,
                             const uint8_t *sps, uint32_t sps_len,
                             const uint8_t *pps, uint32_t pps_len,
                             uint8_t **out_buf, uint32_t *out_len)
{
    uint32_t total = 16u + sps_len + pps_len;
    uint8_t *payload;
    int rc;

    if (out_buf == NULL || out_len == NULL)
        return -EINVAL;
    if ((sps_len > 0 && sps == NULL) || (pps_len > 0 && pps == NULL))
        return -EINVAL;
    if (total > PROTO_MAX_PAYLOAD)
        return -EINVAL;

    payload = (uint8_t *)malloc(total == 0 ? 1 : total);
    if (payload == NULL)
        return -ENOMEM;

    put_u32be(payload, width);
    put_u32be(payload + 4, height);
    put_u32be(payload + 8, sps_len);
    put_u32be(payload + 12, pps_len);
    if (sps_len > 0)
        memcpy(payload + 16, sps, sps_len);
    if (pps_len > 0)
        memcpy(payload + 16 + sps_len, pps, pps_len);

    rc = proto_pack(PROTO_PKT_VIDEO_CONFIG, payload, total, out_buf, out_len);
    free(payload);
    return rc;
}

int proto_send_video_config(int fd, uint32_t width, uint32_t height,
                            const uint8_t *sps, uint32_t sps_len,
                            const uint8_t *pps, uint32_t pps_len)
{
    uint8_t *buf = NULL;
    uint32_t len = 0;
    int rc = proto_build_video_config(width, height, sps, sps_len, pps,
                                      pps_len, &buf, &len);

    if (rc != 0)
        return rc;
    rc = proto_send_all(fd, buf, len);
    proto_free(buf);
    return rc;
}

int proto_build_video_frame(uint32_t flags, uint64_t pts_ms,
                            const uint8_t *data, uint32_t len,
                            uint8_t **out_buf, uint32_t *out_len)
{
    uint32_t total = 12u + len;
    uint8_t *payload;
    int rc;

    if (out_buf == NULL || out_len == NULL)
        return -EINVAL;
    if (len > 0 && data == NULL)
        return -EINVAL;
    if (total > PROTO_MAX_PAYLOAD)
        return -EINVAL;

    payload = (uint8_t *)malloc(total == 0 ? 1 : total);
    if (payload == NULL)
        return -ENOMEM;

    put_u32be(payload, flags);
    put_u64be(payload + 4, pts_ms);
    if (len > 0)
        memcpy(payload + 12, data, len);

    rc = proto_pack(PROTO_PKT_VIDEO_FRAME, payload, total, out_buf, out_len);
    free(payload);
    return rc;
}

int proto_send_video_frame(int fd, uint32_t flags, uint64_t pts_ms,
                           const uint8_t *data, uint32_t len)
{
    uint8_t *buf = NULL;
    uint32_t out_len = 0;
    int rc = proto_build_video_frame(flags, pts_ms, data, len, &buf, &out_len);

    if (rc != 0)
        return rc;
    rc = proto_send_all(fd, buf, out_len);
    proto_free(buf);
    return rc;
}

int proto_build_audio_config(uint32_t sample_rate, uint32_t channels,
                             uint32_t format, uint8_t **out_buf,
                             uint32_t *out_len)
{
    uint8_t payload[12];

    if (out_buf == NULL || out_len == NULL)
        return -EINVAL;

    put_u32be(payload, sample_rate);
    put_u32be(payload + 4, channels);
    put_u32be(payload + 8, format);
    return proto_pack(PROTO_PKT_AUDIO_CONFIG, payload, 12u, out_buf, out_len);
}

int proto_send_audio_config(int fd, uint32_t sample_rate, uint32_t channels,
                            uint32_t format)
{
    uint8_t *buf = NULL;
    uint32_t len = 0;
    int rc = proto_build_audio_config(sample_rate, channels, format, &buf,
                                      &len);

    if (rc != 0)
        return rc;
    rc = proto_send_all(fd, buf, len);
    proto_free(buf);
    return rc;
}

int proto_build_display_info(uint32_t width, uint32_t height,
                             uint32_t rotation, uint8_t **out_buf,
                             uint32_t *out_len)
{
    uint8_t payload[12];

    if (out_buf == NULL || out_len == NULL)
        return -EINVAL;

    put_u32be(payload, width);
    put_u32be(payload + 4, height);
    put_u32be(payload + 8, rotation);
    return proto_pack(PROTO_PKT_DISPLAY_INFO, payload, 12u, out_buf, out_len);
}

int proto_send_display_info(int fd, uint32_t width, uint32_t height,
                            uint32_t rotation)
{
    uint8_t *buf = NULL;
    uint32_t len = 0;
    int rc = proto_build_display_info(width, height, rotation, &buf, &len);

    if (rc != 0)
        return rc;
    rc = proto_send_all(fd, buf, len);
    proto_free(buf);
    return rc;
}

int proto_build_audio_frame(uint32_t flags, uint64_t pts_ms,
                            const uint8_t *data, uint32_t len,
                            uint8_t **out_buf, uint32_t *out_len)
{
    uint32_t total = 12u + len;
    uint8_t *payload;
    int rc;

    if (out_buf == NULL || out_len == NULL)
        return -EINVAL;
    if (len > 0 && data == NULL)
        return -EINVAL;
    if (total > PROTO_MAX_PAYLOAD)
        return -EINVAL;

    payload = (uint8_t *)malloc(total == 0 ? 1 : total);
    if (payload == NULL)
        return -ENOMEM;

    put_u32be(payload, flags);
    put_u64be(payload + 4, pts_ms);
    if (len > 0)
        memcpy(payload + 12, data, len);

    rc = proto_pack(PROTO_PKT_AUDIO_FRAME, payload, total, out_buf, out_len);
    free(payload);
    return rc;
}

int proto_send_audio_frame(int fd, uint32_t flags, uint64_t pts_ms,
                           const uint8_t *data, uint32_t len)
{
    uint8_t *buf = NULL;
    uint32_t out_len = 0;
    int rc = proto_build_audio_frame(flags, pts_ms, data, len, &buf, &out_len);

    if (rc != 0)
        return rc;
    rc = proto_send_all(fd, buf, out_len);
    proto_free(buf);
    return rc;
}

int proto_send_control_caps(int fd, uint32_t caps, uint32_t reason,
                            uint32_t width, uint32_t height)
{
    uint8_t payload[12];

    payload[0] = 1; /* ver */
    payload[1] = (uint8_t)caps;
    payload[2] = (uint8_t)reason;
    payload[3] = 0; /* rsv */
    put_u32be(payload + 4, width);
    put_u32be(payload + 8, height);
    return proto_send_packet(fd, PROTO_PKT_CONTROL_CAPS, payload,
                             (uint32_t)sizeof(payload));
}

/* ---- incremental unpack --------------------------------------------- */

ProtoUnpackResult proto_unpack(const uint8_t *buf, size_t avail,
                               uint32_t *type_out, const uint8_t **payload_out,
                               uint32_t *payload_len_out, size_t *consumed_out)
{
    uint32_t type, len;

    if (buf == NULL || type_out == NULL || payload_out == NULL ||
        payload_len_out == NULL || consumed_out == NULL)
        return PROTO_UNPACK_ERROR;

    if (avail < 8)
        return PROTO_UNPACK_NEED_MORE;

    type = get_u32be(buf);
    len = get_u32be(buf + 4);
    if (len > PROTO_MAX_PAYLOAD)
        return PROTO_UNPACK_ERROR;
    if (avail - 8 < (size_t)len)
        return PROTO_UNPACK_NEED_MORE;

    *type_out = type;
    *payload_out = buf + 8;
    *payload_len_out = len;
    *consumed_out = 8u + (size_t)len;
    return PROTO_UNPACK_OK;
}

ProtoUnpackResult proto_parse_control(const uint8_t *payload, uint32_t len,
                                      ProtoControlEvent *ev)
{
    if (payload == NULL || ev == NULL)
        return PROTO_UNPACK_ERROR;

    memset(ev, 0, sizeof(*ev));
    if (len < 1)
        return PROTO_UNPACK_ERROR;

    ev->cmd = payload[0];
    switch (ev->cmd) {
    case PROTO_CMD_TOUCH_DOWN:
    case PROTO_CMD_TOUCH_MOVE:
    case PROTO_CMD_TOUCH_UP:
        if (len < 9)
            return PROTO_UNPACK_ERROR;
        ev->is_key = 0;
        ev->x = get_f32be(payload + 1);
        ev->y = get_f32be(payload + 5);
        return PROTO_UNPACK_OK;
    case PROTO_CMD_KEY_DOWN:
    case PROTO_CMD_KEY_UP:
        if (len < 5)
            return PROTO_UNPACK_ERROR;
        ev->is_key = 1;
        ev->code = get_u32be(payload + 1);
        return PROTO_UNPACK_OK;
    default:
        return PROTO_UNPACK_ERROR;
    }
}
