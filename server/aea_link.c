#define _GNU_SOURCE
#include "aea_link.h"

#include "log.h"

#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#define AEA_PKT_HELLO 0x30u
#define AEA_PKT_GESTURE 0x31u
#define AEA_PKT_ACK 0x32u
#define AEA_PKT_STATE 0x33u

#define AEA_GESTURE_TAP 1u
#define AEA_GESTURE_LONG 2u
#define AEA_GESTURE_SWIPE 3u

#define AEA_MAX_POINTS 32u
#define AEA_TAP_MS 40u
#define AEA_LONG_MS 700u
#define AEA_LONG_THRESHOLD_MS 300u
#define AEA_SWIPE_MIN_MS 50u
#define AEA_SWIPE_MAX_MS 400u
#define AEA_SAMPLE_MIN_PX 3
#define AEA_RX_BUF 512u

typedef struct {
    int listen_fd;
    int ext_fd;
    volatile int stop;
    pthread_t thread;
    int thread_started;
    pthread_mutex_t mtx;

    int screen_w;
    int screen_h;
    int tol_px;

    int armed;
    uint32_t seq;
    uint64_t last_gesture_ms;
    uint32_t last_ack_rtt_ms;
    int last_err;

    uint8_t rx[AEA_RX_BUF];
    size_t rx_len;

    int down;
    int start_x;
    int start_y;
    int last_x;
    int last_y;
    uint64_t down_ms;
    uint16_t npoints;
    uint16_t gx[AEA_MAX_POINTS];
    uint16_t gy[AEA_MAX_POINTS];
} AeaState;

static AeaState g_aea = {
    .listen_fd = -1,
    .ext_fd = -1,
    .mtx = PTHREAD_MUTEX_INITIALIZER,
};

static uint64_t aea_mono_ms(void)
{
    struct timespec ts;

    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u;
}

static void put_u16be(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)(v >> 8);
    p[1] = (uint8_t)v;
}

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

static uint16_t get_u16be(const uint8_t *p)
{
    return (uint16_t)(((uint16_t)p[0] << 8) | (uint16_t)p[1]);
}

static int clamp_int(int v, int lo, int hi)
{
    if (v < lo)
        return lo;
    if (v > hi)
        return hi;
    return v;
}

static void fold_reset_locked(void)
{
    g_aea.down = 0;
    g_aea.npoints = 0;
}

static void ext_close_locked(const char *why)
{
    if (g_aea.ext_fd >= 0) {
        close(g_aea.ext_fd);
        g_aea.ext_fd = -1;
        g_aea.rx_len = 0;
        fold_reset_locked();
        LOGW("[aea] 无障碍扩展连接断开（%s），设备端注入不可用", why);
    }
}

/* ---- folding ------------------------------------------------------ */

static void touch_to_px(float nx, float ny, int *px, int *py)
{
    int w = g_aea.screen_w > 0 ? g_aea.screen_w : 1;
    int h = g_aea.screen_h > 0 ? g_aea.screen_h : 1;

    *px = clamp_int((int)(nx * (float)(w - 1) + 0.5f), 0, w - 1);
    *py = clamp_int((int)(ny * (float)(h - 1) + 0.5f), 0, h - 1);
}

static void points_push_locked(int x, int y)
{
    if (g_aea.npoints >= AEA_MAX_POINTS) {
        /* Keep the first point (gesture origin) and the most recent
         * samples; drop the oldest interior sample. */
        memmove(&g_aea.gx[1], &g_aea.gx[2],
                (AEA_MAX_POINTS - 2) * sizeof(uint16_t));
        memmove(&g_aea.gy[1], &g_aea.gy[2],
                (AEA_MAX_POINTS - 2) * sizeof(uint16_t));
        g_aea.npoints = (uint16_t)(AEA_MAX_POINTS - 1);
    }
    g_aea.gx[g_aea.npoints] = (uint16_t)x;
    g_aea.gy[g_aea.npoints] = (uint16_t)y;
    g_aea.npoints++;
}

static void send_gesture_locked(uint8_t kind, uint16_t dur_ms, uint16_t n)
{
    uint8_t payload[4 + 1 + 2 + 2 + AEA_MAX_POINTS * 4];
    size_t off = 9;
    uint32_t seq = g_aea.seq++;
    uint16_t i;
    int rc;

    put_u32be(payload, seq);
    payload[4] = kind;
    put_u16be(payload + 5, dur_ms);
    put_u16be(payload + 7, n);
    for (i = 0; i < n; i++) {
        put_u16be(payload + off, g_aea.gx[i]);
        put_u16be(payload + off + 2, g_aea.gy[i]);
        off += 4;
    }
    rc = proto_send_packet(g_aea.ext_fd, AEA_PKT_GESTURE, payload, (uint32_t)off);
    if (rc != 0) {
        LOGE("[aea] GESTURE seq=%u 写入失败 code=%d", seq, rc);
        ext_close_locked("gesture 写入失败");
        return;
    }
    g_aea.last_gesture_ms = aea_mono_ms();
    LOGI("[aea] GESTURE seq=%u kind=%u dur=%ums n=%u from=(%d,%d) to=(%d,%d)",
         seq, (unsigned)kind, (unsigned)dur_ms, (unsigned)n, g_aea.gx[0],
         g_aea.gy[0], g_aea.last_x, g_aea.last_y);
}

/* ---- extension -> native messages --------------------------------- */

static void on_ack_locked(const uint8_t *p, uint32_t len)
{
    uint32_t seq;
    uint8_t code;
    uint32_t inject_ms;
    uint64_t now;
    uint64_t rtt = 0;

    if (len < 7)
        return;
    seq = get_u32be(p);
    code = p[4];
    inject_ms = get_u16be(p + 5);
    now = aea_mono_ms();
    if (g_aea.last_gesture_ms > 0 && now >= g_aea.last_gesture_ms)
        rtt = now - g_aea.last_gesture_ms;
    g_aea.last_ack_rtt_ms = (uint32_t)rtt;
    if (code == 0)
        g_aea.last_err = 0;
    else
        g_aea.last_err = code;
    if (code == 0) {
        LOGI("[aea] ACK seq=%u ok inject=%ums rtt=%llums", seq,
             (unsigned)inject_ms, (unsigned long long)rtt);
    } else {
        LOGE("[aea] ACK seq=%u 注入失败 code=%u（可能未授予手势注入权限）",
             seq, (unsigned)code);
    }
}

static void on_state_locked(const uint8_t *p, uint32_t len)
{
    uint8_t state;
    uint8_t code;

    if (len < 2)
        return;
    state = p[0];
    code = p[1];
    LOGW("[aea] 扩展状态 state=%u code=%u", (unsigned)state, (unsigned)code);
    if (state == 1)
        g_aea.last_err = code;
}

static void handle_ext_data_locked(void)
{
    ssize_t n;

    if (g_aea.rx_len >= sizeof(g_aea.rx)) {
        g_aea.rx_len = 0;
        ext_close_locked("收包缓冲溢出");
        return;
    }
    n = recv(g_aea.ext_fd, g_aea.rx + g_aea.rx_len,
             sizeof(g_aea.rx) - g_aea.rx_len, 0);
    if (n < 0) {
        if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)
            return;
        ext_close_locked("recv 失败");
        return;
    }
    if (n == 0) {
        ext_close_locked("EOF");
        return;
    }
    g_aea.rx_len += (size_t)n;

    for (;;) {
        uint32_t type = 0;
        uint32_t plen = 0;
        const uint8_t *payload = NULL;
        size_t consumed = 0;
        ProtoUnpackResult r = proto_unpack(g_aea.rx, g_aea.rx_len, &type,
                                           &payload, &plen, &consumed);

        if (r == PROTO_UNPACK_NEED_MORE)
            break;
        if (r == PROTO_UNPACK_ERROR) {
            g_aea.rx_len = 0;
            ext_close_locked("协议解析失败");
            return;
        }
        if (type == AEA_PKT_ACK)
            on_ack_locked(payload, plen);
        else if (type == AEA_PKT_STATE)
            on_state_locked(payload, plen);
        else
            LOGW("[aea] 未知扩展包 0x%x（%u B），已忽略", type, plen);
        memmove(g_aea.rx, g_aea.rx + consumed, g_aea.rx_len - consumed);
        g_aea.rx_len -= consumed;
    }
}

static void on_accept_locked(void)
{
    struct sockaddr_in peer;
    socklen_t peer_len = sizeof(peer);
    struct timeval tv;
    int fd;
    int one = 1;
    uint8_t hello[8];
    int rc;

    fd = accept(g_aea.listen_fd, (struct sockaddr *)&peer, &peer_len);
    if (fd < 0) {
        if (errno != EINTR)
            LOGE("[aea] accept 失败: %s", strerror(errno));
        return;
    }
    if (g_aea.ext_fd >= 0) {
        LOGW("[aea] 新扩展连接顶替旧连接");
        close(g_aea.ext_fd);
    }
    tv.tv_sec = 0;
    tv.tv_usec = 100 * 1000;
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    g_aea.ext_fd = fd;
    g_aea.rx_len = 0;
    fold_reset_locked();

    put_u16be(hello, 1);
    put_u16be(hello + 2, AEA_MAX_POINTS);
    put_u32be(hello + 4, 0);
    rc = proto_send_packet(fd, AEA_PKT_HELLO, hello, sizeof(hello));
    if (rc != 0)
        LOGW("[aea] HELLO 发送失败 code=%d（扩展可能稍后重连）", rc);
    LOGI("[aea] 无障碍扩展已连接（%s:%d），设备端注入就绪",
         inet_ntoa(peer.sin_addr), (int)ntohs(peer.sin_port));
}

static void *aea_thread(void *arg)
{
    (void)arg;
    while (!g_aea.stop) {
        fd_set rfds;
        struct timeval tv;
        int maxfd = -1;
        int lfd;
        int efd;
        int sel;

        FD_ZERO(&rfds);
        tv.tv_sec = 0;
        tv.tv_usec = 200 * 1000;
        pthread_mutex_lock(&g_aea.mtx);
        lfd = g_aea.listen_fd;
        efd = g_aea.ext_fd;
        if (lfd >= 0) {
            FD_SET(lfd, &rfds);
            maxfd = lfd;
        }
        if (efd >= 0) {
            FD_SET(efd, &rfds);
            if (efd > maxfd)
                maxfd = efd;
        }
        pthread_mutex_unlock(&g_aea.mtx);
        if (maxfd < 0)
            break;

        sel = select(maxfd + 1, &rfds, NULL, NULL, &tv);
        if (sel < 0) {
            if (errno == EINTR)
                continue;
            LOGE("[aea] select 失败: %s", strerror(errno));
            break;
        }
        if (sel == 0)
            continue;

        pthread_mutex_lock(&g_aea.mtx);
        if (lfd >= 0 && g_aea.listen_fd == lfd && FD_ISSET(lfd, &rfds))
            on_accept_locked();
        if (efd >= 0 && g_aea.ext_fd == efd && FD_ISSET(efd, &rfds))
            handle_ext_data_locked();
        pthread_mutex_unlock(&g_aea.mtx);
    }
    return NULL;
}

/* ---- public API ---------------------------------------------------- */

int aea_link_start(int port, int screen_w, int screen_h)
{
    struct sockaddr_in addr;
    int one = 1;
    int fd;

    if (port <= 0) {
        LOGI("[aea] 回环桥未启用（aea_port=0）");
        return 0;
    }
    if (g_aea.thread_started) {
        LOGW("[aea] 回环桥已在运行，忽略重复启动");
        return 0;
    }
    fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        LOGE("[aea] socket 创建失败: %s", strerror(errno));
        return -1;
    }
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons((uint16_t)port);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        LOGE("[aea] bind 127.0.0.1:%d 失败: %s（仅禁用设备端注入，"
             "视频链路不受影响）",
             port, strerror(errno));
        close(fd);
        return -1;
    }
    if (listen(fd, 1) < 0) {
        LOGE("[aea] listen 失败: %s", strerror(errno));
        close(fd);
        return -1;
    }

    g_aea.stop = 0;
    g_aea.screen_w = screen_w > 0 ? screen_w : 1;
    g_aea.screen_h = screen_h > 0 ? screen_h : 1;
    {
        int longer = g_aea.screen_w > g_aea.screen_h ? g_aea.screen_w
                                                      : g_aea.screen_h;
        g_aea.tol_px = longer / 50;
        if (g_aea.tol_px < 8)
            g_aea.tol_px = 8;
    }
    g_aea.listen_fd = fd;
    if (pthread_create(&g_aea.thread, NULL, aea_thread, NULL) != 0) {
        LOGE("[aea] 监听线程创建失败");
        close(fd);
        g_aea.listen_fd = -1;
        return -1;
    }
    g_aea.thread_started = 1;
    LOGI("[aea] 回环桥监听 127.0.0.1:%d（坐标 %dx%d，容差 %dpx；"
         "等待无障碍扩展连接）",
         port, g_aea.screen_w, g_aea.screen_h, g_aea.tol_px);
    return 0;
}

void aea_link_stop(void)
{
    if (!g_aea.thread_started)
        return;
    g_aea.stop = 1;
    pthread_mutex_lock(&g_aea.mtx);
    if (g_aea.listen_fd >= 0)
        shutdown(g_aea.listen_fd, SHUT_RDWR);
    if (g_aea.ext_fd >= 0)
        shutdown(g_aea.ext_fd, SHUT_RDWR);
    pthread_mutex_unlock(&g_aea.mtx);
    pthread_join(g_aea.thread, NULL);
    g_aea.thread_started = 0;

    pthread_mutex_lock(&g_aea.mtx);
    if (g_aea.ext_fd >= 0) {
        close(g_aea.ext_fd);
        g_aea.ext_fd = -1;
    }
    if (g_aea.listen_fd >= 0) {
        close(g_aea.listen_fd);
        g_aea.listen_fd = -1;
    }
    g_aea.armed = 0;
    fold_reset_locked();
    pthread_mutex_unlock(&g_aea.mtx);
    LOGI("[aea] 回环桥已停止");
}

int aea_link_caps(void)
{
    int caps;

    pthread_mutex_lock(&g_aea.mtx);
    caps = g_aea.ext_fd >= 0 ? 1 : 0;
    pthread_mutex_unlock(&g_aea.mtx);
    return caps;
}

int aea_link_reason(void)
{
    int reason;

    pthread_mutex_lock(&g_aea.mtx);
    if (g_aea.ext_fd < 0)
        reason = 1;
    else if (g_aea.last_err != 0)
        reason = 2;
    else
        reason = 0;
    pthread_mutex_unlock(&g_aea.mtx);
    return reason;
}

void aea_link_arm(void)
{
    pthread_mutex_lock(&g_aea.mtx);
    g_aea.armed = 1;
    fold_reset_locked();
    pthread_mutex_unlock(&g_aea.mtx);
    LOGI("[aea] 客户端已启用设备端注入（0x2F），touch 0x10 直接转发");
}

void aea_link_session_end(void)
{
    pthread_mutex_lock(&g_aea.mtx);
    g_aea.armed = 0;
    fold_reset_locked();
    pthread_mutex_unlock(&g_aea.mtx);
}

int aea_link_on_control(const ProtoControlEvent *ev)
{
    int px;
    int py;
    int handled = 0;

    if (ev == NULL || ev->is_key)
        return -1;

    pthread_mutex_lock(&g_aea.mtx);
    if (!g_aea.armed || g_aea.ext_fd < 0) {
        pthread_mutex_unlock(&g_aea.mtx);
        return -1;
    }

    touch_to_px(ev->x, ev->y, &px, &py);
    switch (ev->cmd) {
    case PROTO_CMD_TOUCH_DOWN:
        g_aea.down = 1;
        g_aea.start_x = px;
        g_aea.start_y = py;
        g_aea.last_x = px;
        g_aea.last_y = py;
        g_aea.down_ms = aea_mono_ms();
        g_aea.npoints = 0;
        points_push_locked(px, py);
        handled = 1;
        break;
    case PROTO_CMD_TOUCH_MOVE:
        if (!g_aea.down)
            break;
        if (abs(px - g_aea.last_x) >= AEA_SAMPLE_MIN_PX ||
            abs(py - g_aea.last_y) >= AEA_SAMPLE_MIN_PX) {
            points_push_locked(px, py);
            g_aea.last_x = px;
            g_aea.last_y = py;
        }
        handled = 1;
        break;
    case PROTO_CMD_TOUCH_UP: {
        uint64_t dt;
        int moved;

        if (!g_aea.down)
            break;
        g_aea.down = 0;
        g_aea.last_x = px;
        g_aea.last_y = py;
        if (px != g_aea.gx[g_aea.npoints - 1] ||
            py != g_aea.gy[g_aea.npoints - 1])
            points_push_locked(px, py);
        dt = aea_mono_ms() - g_aea.down_ms;
        moved = abs(g_aea.last_x - g_aea.start_x) > g_aea.tol_px ||
                abs(g_aea.last_y - g_aea.start_y) > g_aea.tol_px ||
                g_aea.npoints > 2;

        if (!moved) {
            if (dt < AEA_LONG_THRESHOLD_MS)
                send_gesture_locked(AEA_GESTURE_TAP, AEA_TAP_MS, 1);
            else
                send_gesture_locked(AEA_GESTURE_LONG, AEA_LONG_MS, 1);
        } else {
            uint64_t dur = dt;
            if (dur < AEA_SWIPE_MIN_MS)
                dur = AEA_SWIPE_MIN_MS;
            if (dur > AEA_SWIPE_MAX_MS)
                dur = AEA_SWIPE_MAX_MS;
            send_gesture_locked(AEA_GESTURE_SWIPE, (uint16_t)dur,
                                g_aea.npoints);
        }
        handled = 1;
        break;
    }
    default:
        break;
    }
    pthread_mutex_unlock(&g_aea.mtx);
    return handled ? 0 : -1;
}
