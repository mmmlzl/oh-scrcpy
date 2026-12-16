/*
 * OHScrcpy server core (see server_core.h).
 *
 * Single client at a time: accept() -> start capture (or --fake
 * producer) -> one thread sends video while the main session thread
 * handles heartbeats, input injection and the 10s RX watchdog ->
 * cleanup -> back to accept.
 */
#define _GNU_SOURCE
#include "server_core.h"

#include "aea_link.h"
#include "fake_stream.h"
#include "input_inject.h"
#include "log.h"
#include "protocol.h"
#include "screen_capture.h"

#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0
#endif

typedef struct {
    int fd;
    volatile int stop;
    pthread_mutex_t send_mtx;
    volatile uint64_t frames_sent;
    volatile uint64_t bytes_sent;
    volatile uint64_t audio_chunks_sent;
    volatile uint64_t audio_bytes_sent;
    volatile uint64_t last_rx_ms;
    volatile int csd_sent;
} Session;

typedef struct {
    Session *session;
    VideoQueue *queue;
    CsdStore *csd;
    int width;
    int height;
    /* 显示逻辑尺寸与旋转角（0x06 随 0x02 之后发送），旋转时主循环更新 */
    int display_w;
    int display_h;
    int display_rot;
} SenderArgs;

typedef struct {
    Session *session;
    AudioQueue *queue;
    int sample_rate;
    int channels;
} AudioSenderArgs;

static volatile sig_atomic_t g_stop = 0;
static int g_listen_fd = -1;
static int g_client_fd = -1;
static volatile int g_running = 0;
static ohscrcpy_options_t g_cur;
static ohscrcpy_stats_t g_stats;
/* 客户端 0x11 设置的码率（bps），0=未设置。进程级保留，覆盖后续会话
 * screen_capture_start 的 bitrate 参数。 */
static int g_override_bitrate = 0;

static uint64_t mono_ms(void)
{
    struct timespec ts;

    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u;
}

static void on_signal(int sig)
{
    (void)sig;
    g_stop = 1;
    if (g_listen_fd >= 0)
        shutdown(g_listen_fd, SHUT_RDWR);
    if (g_client_fd >= 0)
        shutdown(g_client_fd, SHUT_RDWR);
}

static void usage(const char *argv0)
{
    fprintf(stderr,
            "OHScrcpy 设备端服务\n"
            "用法: %s [选项]\n"
            "  --fake                无采集权限时用内嵌 H.264 码流验证协议链路\n"
            "  --port N              监听端口（默认 1080）\n"
            "  --width N --height N  采集分辨率；缺省依次取环境变量\n"
            "                        OHSCRCPY_WIDTH/OHSCRCPY_HEIGHT、fake 码流尺寸、\n"
            "                        触摸设备 ABS 范围\n"
            "  --fps N               编码帧率（默认 30）\n"
            "  --bitrate N           编码码率 bps（默认 4000000，建议 2~4Mbps）\n"
            "  --audio on|off        音频转发开关（默认 on；不可用时自动降级）\n"
            "  --audio-source S      音频源 playback|mic（默认 playback 内录）\n"
            "  --input-backend B     auto|fake|uinput|event|uitest（默认 auto）\n"
            "  --aea-port N          无障碍扩展回环桥端口（127.0.0.1，0=关闭，\n"
            "                        HAP 默认 1235）\n"
            "  -h, --help            显示帮助\n",
            argv0);
}

void ohscrcpy_options_init(ohscrcpy_options_t *opt)
{
    memset(opt, 0, sizeof(*opt));
    opt->port = 1080;
    opt->fps = 30;
    opt->bitrate = 4000000;
    opt->audio = 1;
    opt->audio_source = OHSCRCPY_AUDIO_SOURCE_PLAYBACK;
}

int ohscrcpy_parse_args(int argc, char **argv, ohscrcpy_options_t *opt)
{
    int i;

    ohscrcpy_options_init(opt);

    for (i = 1; i < argc; i++) {
        const char *a = argv[i];
        if (strcmp(a, "--fake") == 0) {
            opt->fake = 1;
        } else if (strcmp(a, "--port") == 0 && i + 1 < argc) {
            opt->port = atoi(argv[++i]);
        } else if (strcmp(a, "--width") == 0 && i + 1 < argc) {
            opt->width = atoi(argv[++i]);
        } else if (strcmp(a, "--height") == 0 && i + 1 < argc) {
            opt->height = atoi(argv[++i]);
        } else if (strcmp(a, "--fps") == 0 && i + 1 < argc) {
            opt->fps = atoi(argv[++i]);
        } else if (strcmp(a, "--bitrate") == 0 && i + 1 < argc) {
            opt->bitrate = atoi(argv[++i]);
        } else if (strcmp(a, "--audio") == 0 && i + 1 < argc) {
            const char *v = argv[++i];
            if (strcmp(v, "on") == 0 || strcmp(v, "1") == 0) {
                opt->audio = 1;
            } else if (strcmp(v, "off") == 0 || strcmp(v, "0") == 0) {
                opt->audio = 0;
            } else {
                LOGE("非法 --audio 值: %s（应为 on|off）", v);
                return -1;
            }
        } else if (strcmp(a, "--audio-source") == 0 && i + 1 < argc) {
            const char *v = argv[++i];
            if (strcmp(v, "playback") == 0) {
                opt->audio_source = OHSCRCPY_AUDIO_SOURCE_PLAYBACK;
            } else if (strcmp(v, "mic") == 0) {
                opt->audio_source = OHSCRCPY_AUDIO_SOURCE_MIC;
            } else {
                LOGE("非法 --audio-source 值: %s（应为 playback|mic）", v);
                return -1;
            }
        } else if (strcmp(a, "--input-backend") == 0 && i + 1 < argc) {
            opt->input_backend = argv[++i];
        } else if (strcmp(a, "--aea-port") == 0 && i + 1 < argc) {
            opt->aea_port = atoi(argv[++i]);
        } else if (strcmp(a, "-h") == 0 || strcmp(a, "--help") == 0) {
            usage(argv[0]);
            exit(0);
        } else {
            LOGE("未知参数: %s", a);
            usage(argv[0]);
            return -1;
        }
    }
    if (opt->port <= 0 || opt->port > 65535) {
        LOGE("非法端口: %d", opt->port);
        return -1;
    }
    if (opt->fps <= 0 || opt->fps > 120) {
        LOGE("非法帧率: %d", opt->fps);
        return -1;
    }
    return 0;
}

/* Resolution resolution order: CLI > env > fake stream metadata >
 * touchscreen ABS range (real hardware truth). Never silently defaults. */
static int resolve_size(ohscrcpy_options_t *opt)
{
    const char *env_w;
    const char *env_h;

    if (opt->width > 0 && opt->height > 0)
        return 0;

    env_w = getenv("OHSCRCPY_WIDTH");
    env_h = getenv("OHSCRCPY_HEIGHT");
    if (opt->width <= 0 && env_w != NULL)
        opt->width = atoi(env_w);
    if (opt->height <= 0 && env_h != NULL)
        opt->height = atoi(env_h);
    if (opt->width > 0 && opt->height > 0) {
        LOGI("分辨率来自命令行/环境变量: %dx%d", opt->width, opt->height);
        return 0;
    }

    if (opt->fake && fake_stream_width() > 0 && fake_stream_height() > 0) {
        opt->width = fake_stream_width();
        opt->height = fake_stream_height();
        LOGI("分辨率来自 fake 码流: %dx%d", opt->width, opt->height);
        return 0;
    }

    {
        int max_x = 0;
        int max_y = 0;
        if (input_probe_touch_space(&max_x, &max_y) == 0 &&
            max_x > 0 && max_y > 0) {
            opt->width = max_x + 1;
            opt->height = max_y + 1;
            LOGI("分辨率来自触摸设备 ABS 范围: %dx%d（如与真实屏幕不符，"
                 "请用 --width/--height 覆盖）",
                 opt->width, opt->height);
            return 0;
        }
    }

    LOGE("无法自动探测屏幕/触摸分辨率。请显式指定（以实际屏幕像素为准），"
         "例如: ohscrcpy_server --width 1200 --height 1920");
    return -1;
}

/* ================================================================== */
/* video sender thread                                                 */
/* ================================================================== */

static void *sender_thread(void *arg)
{
    SenderArgs *sa = (SenderArgs *)arg;
    Session *s = sa->session;

    while (!s->stop) {
        VideoFrame frame;
        int rc = vq_pop(sa->queue, &frame, 500);

        if (rc == -2)
            break; /* queue closed */
        if (rc != 0)
            continue;

        pthread_mutex_lock(&s->send_mtx);
        if (!s->csd_sent) {
            uint8_t *sps = NULL;
            uint8_t *pps = NULL;
            uint32_t sps_len = 0;
            uint32_t pps_len = 0;
            int width = sa->width;
            int height = sa->height;

            if (csd_get(sa->csd, &sps, &sps_len, &pps, &pps_len, &width,
                        &height)) {
                int sr;
                if (width <= 0)
                    width = sa->width;
                if (height <= 0)
                    height = sa->height;
                sr = proto_send_video_config(s->fd, (uint32_t)width,
                                             (uint32_t)height, sps, sps_len,
                                             pps, pps_len);
                free(sps);
                free(pps);
                if (sr == 0) {
                    s->csd_sent = 1;
                    g_stats.width = width;
                    g_stats.height = height;
                    LOGI("已发送 0x02 视频配置包: %dx%d (SPS %u B, PPS %u B)",
                         width, height, sps_len, pps_len);
                    if (sa->display_w > 0 && sa->display_h > 0) {
                        int dr = proto_send_display_info(
                            s->fd, (uint32_t)sa->display_w,
                            (uint32_t)sa->display_h,
                            (uint32_t)sa->display_rot);
                        if (dr != 0)
                            LOGE("发送显示信息失败 code=%d", dr);
                    }
                } else {
                    LOGE("发送视频配置包失败 code=%d", sr);
                }
            }
        }
        if (s->csd_sent) {
            uint32_t flags = frame.keyframe ? PROTO_FLAG_KEYFRAME : 0u;
            int sr = proto_send_video_frame(s->fd, flags, frame.pts_ms,
                                            frame.data, frame.len);
            if (sr == 0) {
                s->frames_sent++;
                s->bytes_sent += frame.len;
                g_stats.frames_sent = s->frames_sent;
                g_stats.bytes_sent = s->bytes_sent;
            } else {
                LOGE("发送视频帧失败 code=%d（连接可能已断开）", sr);
                free(frame.data);
                pthread_mutex_unlock(&s->send_mtx);
                s->stop = 1;
                break;
            }
        }
        pthread_mutex_unlock(&s->send_mtx);
        free(frame.data);
    }
    return NULL;
}

/* ================================================================== */
/* audio sender thread                                                 */
/* ================================================================== */

static const char *audio_source_name(int source)
{
    switch (source) {
    case OHSCRCPY_AUDIO_SOURCE_PLAYBACK:
        return "内录";
    case OHSCRCPY_AUDIO_SOURCE_MIC:
        return "麦克风";
    default:
        return "关闭";
    }
}

static void *audio_sender_thread(void *arg)
{
    AudioSenderArgs *aa = (AudioSenderArgs *)arg;
    Session *s = aa->session;
    int config_sent = 0;
    int warned_silence = 0;
    uint64_t start_ms = mono_ms();

    while (!s->stop) {
        AudioChunk chunk;
        int rc;
        int sr = 0;

        memset(&chunk, 0, sizeof(chunk));
        rc = aq_pop(aa->queue, &chunk, 500);
        if (rc == -2)
            break; /* queue closed */
        if (rc != 0) {
            if (!config_sent && !warned_silence &&
                mono_ms() - start_ms > 3000) {
                LOGW("3 秒内未收到音频数据（采集源可能被权限拒绝；"
                     "可尝试 --audio-source mic 或 --audio off）；"
                     "视频不受影响");
                warned_silence = 1;
            }
            continue;
        }

        pthread_mutex_lock(&s->send_mtx);
        if (!config_sent) {
            /* 首块到达才补发 0x04，避免无音频时出现假配置。 */
            sr = proto_send_audio_config(s->fd,
                                         (uint32_t)aa->sample_rate,
                                         (uint32_t)aa->channels,
                                         PROTO_AUDIO_FMT_S16LE);
            if (sr == 0) {
                config_sent = 1;
                LOGI("已发送 0x04 音频配置包: %d Hz x%d S16LE",
                     aa->sample_rate, aa->channels);
            } else {
                LOGE("发送音频配置包失败 code=%d", sr);
            }
        }
        if (sr == 0) {
            uint32_t flags = chunk.flags ? PROTO_AUDIO_FLAG_MIC : 0u;
            sr = proto_send_audio_frame(s->fd, flags, chunk.pts_ms,
                                        chunk.data, chunk.len);
            if (sr == 0) {
                s->audio_chunks_sent++;
                s->audio_bytes_sent += chunk.len;
                g_stats.audio_chunks_sent = s->audio_chunks_sent;
                g_stats.audio_bytes_sent = s->audio_bytes_sent;
            }
        }
        pthread_mutex_unlock(&s->send_mtx);
        free(chunk.data);

        if (sr != 0) {
            LOGE("发送音频帧失败 code=%d（连接可能已断开）", sr);
            s->stop = 1;
            break;
        }
    }
    return NULL;
}

/* ================================================================== */
/* control loop                                                        */
/* ================================================================== */

static int handle_control(const uint8_t *payload, uint32_t len)
{
    ProtoControlEvent ev;

    if (proto_parse_control(payload, len, &ev) != PROTO_UNPACK_OK) {
        LOGW("非法 0x10 控制包（长度 %u），已忽略", len);
        return -1;
    }
    if (g_cur.ignore_control) {
        if (!ev.is_key && aea_link_on_control(&ev) == 0)
            return 0; /* 已转发给无障碍扩展注入 */
        {
            static int warned = 0;
            if (!warned) {
                LOGW("HAP 模式：设备端注入未就绪（%s），0x10 由 PC 侧 "
                     "uitest 注入，设备端忽略",
                     aea_link_caps() ? "注入未生效" : "无障碍扩展未连接");
                warned = 1;
            }
        }
        return 0;
    }
    if (ev.is_key) {
        int action = (ev.cmd == PROTO_CMD_KEY_DOWN) ? INPUT_KEY_DOWN
                                                    : INPUT_KEY_UP;
        int rc = input_key(action, ev.code);
        LOGI("控制: KEY_%s code=0x%x -> %s",
             action == INPUT_KEY_DOWN ? "DOWN" : "UP", ev.code,
             rc == 0 ? "OK" : "FAILED");
        return rc;
    }
    {
        int action;
        int rc;
        switch (ev.cmd) {
        case PROTO_CMD_TOUCH_DOWN: action = INPUT_TOUCH_DOWN; break;
        case PROTO_CMD_TOUCH_MOVE: action = INPUT_TOUCH_MOVE; break;
        default: action = INPUT_TOUCH_UP; break;
        }
        rc = input_touch(action, ev.x, ev.y);
        if (action == INPUT_TOUCH_MOVE) {
            /* 鼠标移动事件量大，只采样打印，避免刷屏 */
            static int move_count = 0;
            if (move_count++ % 30 == 0)
                LOGI("控制: TOUCH_MOVE norm=(%.3f, %.3f) -> %s", ev.x, ev.y,
                     rc == 0 ? "OK" : "FAILED");
        } else {
            LOGI("控制: TOUCH_%s norm=(%.3f, %.3f) -> %s",
                 action == INPUT_TOUCH_DOWN ? "DOWN" : "UP", ev.x, ev.y,
                 rc == 0 ? "OK" : "FAILED");
        }
        return rc;
    }
}

static void session_run(int client_fd, const ohscrcpy_options_t *opt)
{
    Session s;
    VideoQueue *q;
    CsdStore *csd;
    AudioQueue *aq = NULL;
    SenderArgs sa;
    AudioSenderArgs aargs;
    pthread_t sender;
    pthread_t audio_sender;
    int sender_started = 0;
    int audio_sender_started = 0;
    int capture_started = 0;
    int one = 1;
    uint8_t acc[65536];
    size_t acc_len = 0;
    uint64_t last_status_ms;
    int last_caps = -1;
    uint64_t last_caps_ms = 0;
    int cap_w = opt->width;
    int cap_h = opt->height;
    int disp_w = opt->width;
    int disp_h = opt->height;
    int disp_rot = 0;
    uint64_t last_display_ms = 0;

    memset(&s, 0, sizeof(s));
    s.fd = client_fd;
    s.last_rx_ms = mono_ms();
    pthread_mutex_init(&s.send_mtx, NULL);

    setsockopt(client_fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));

    /* 队列只留 2 帧：投屏场景宁可丢帧也不积压（深度 8 时无线抖动最坏
     * 可积 ~266ms，是端到端延迟的大头）。 */
    q = vq_create(2);
    csd = csd_create();
    if (q == NULL || csd == NULL) {
        LOGE("会话资源分配失败（视频队列/CSD）");
        if (q != NULL)
            vq_destroy(q);
        if (csd != NULL)
            csd_destroy(csd);
        close(client_fd);
        pthread_mutex_destroy(&s.send_mtx);
        return;
    }
    g_stats.client_connected = 1;
    g_stats.width = opt->width;
    g_stats.height = opt->height;
    if (!opt->fake && opt->audio) {
        aq = aq_create(32, 256u * 1024u);
        if (aq == NULL)
            LOGW("音频队列创建失败，本会话无音频");
    }

    if (opt->fake) {
        if (fake_stream_start(q, csd, opt->fps) != 0) {
            LOGW("fake 码流不可用：本会话仅心跳/控制可用，客户端不会出画面");
            capture_started = 0;
        } else {
            capture_started = 1;
        }
    } else {
        int bitrate = g_override_bitrate > 0 ? g_override_bitrate
                                             : opt->bitrate;
        int rc;
        if (opt->follow_display) {
            int dw = 0;
            int dh = 0;
            int drot = 0;
            int side;
            if (screen_capture_query_display_size(&dw, &dh, &drot) == 0) {
                disp_w = dw;
                disp_h = dh;
                disp_rot = drot;
            }
            /* 固定正方形画布：采集/编码尺寸恒为 max(w,h)²，屏幕旋转时
             * 无需重建采集实例（不触发二次录屏授权），旋转只通过 0x06
             * 更新显示逻辑尺寸/旋转角，由 PC 端裁剪并转正画面。 */
            side = disp_w > disp_h ? disp_w : disp_h;
            cap_w = side;
            cap_h = side;
            g_stats.width = disp_w;
            g_stats.height = disp_h;
        }
        rc = screen_capture_start(cap_w, cap_h, opt->fps, bitrate, q, csd, aq,
                                  aq != NULL ? opt->audio_source
                                             : OHSCRCPY_AUDIO_SOURCE_OFF);
        if (rc != 0) {
            LOGE("屏幕采集启动失败 rc=%d：本会话仅心跳/控制可用（客户端无"
                 "画面）。可用 --fake 验证协议链路，或排查权限/签名问题"
                 "（见 README）。",
                 rc);
        } else {
            capture_started = 1;
        }
    }

    sa.session = &s;
    sa.queue = q;
    sa.csd = csd;
    sa.width = cap_w;
    sa.height = cap_h;
    sa.display_w = disp_w;
    sa.display_h = disp_h;
    sa.display_rot = disp_rot;
    if (pthread_create(&sender, NULL, sender_thread, &sa) == 0)
        sender_started = 1;
    else
        LOGE("视频发送线程创建失败：客户端不会收到视频");

    if (aq != NULL && capture_started &&
        screen_capture_active_audio_source() != OHSCRCPY_AUDIO_SOURCE_OFF) {
        aargs.session = &s;
        aargs.queue = aq;
        aargs.sample_rate = OHSCRCPY_AUDIO_SAMPLE_RATE;
        aargs.channels = OHSCRCPY_AUDIO_CHANNELS;
        if (pthread_create(&audio_sender, NULL, audio_sender_thread, &aargs) ==
            0) {
            audio_sender_started = 1;
            g_stats.audio_source = screen_capture_active_audio_source();
            LOGI("音频发送线程已启动: %s -> PCM %d Hz x%d",
                 audio_source_name(screen_capture_active_audio_source()),
                 OHSCRCPY_AUDIO_SAMPLE_RATE, OHSCRCPY_AUDIO_CHANNELS);
        } else {
            LOGE("音频发送线程创建失败：客户端收不到音频");
        }
    } else if (aq != NULL) {
        LOGW("本会话音频不可用（采集回退为无音频），仅视频");
    }

    last_status_ms = mono_ms();
    while (!g_stop && !s.stop) {
        fd_set rfds;
        struct timeval tv;
        int sel;

        FD_ZERO(&rfds);
        FD_SET(client_fd, &rfds);
        tv.tv_sec = 0;
        tv.tv_usec = 100000;
        sel = select(client_fd + 1, &rfds, NULL, NULL, &tv);
        if (sel < 0) {
            if (errno == EINTR)
                continue;
            LOGE("select 失败: %s", strerror(errno));
            break;
        }
        if (sel > 0) {
            ssize_t n = recv(client_fd, acc + acc_len,
                             sizeof(acc) - acc_len, 0);
            size_t consumed_total = 0;

            if (n < 0) {
                if (errno == EINTR)
                    continue;
                LOGW("recv 失败: %s", strerror(errno));
                break;
            }
            if (n == 0) {
                LOGI("客户端已断开连接");
                break;
            }
            acc_len += (size_t)n;
            s.last_rx_ms = mono_ms();

            for (;;) {
                uint32_t type = 0;
                uint32_t payload_len = 0;
                const uint8_t *payload = NULL;
                size_t consumed = 0;
                ProtoUnpackResult r;

                r = proto_unpack(acc + consumed_total,
                                 acc_len - consumed_total, &type, &payload,
                                 &payload_len, &consumed);
                if (r == PROTO_UNPACK_NEED_MORE)
                    break;
                if (r == PROTO_UNPACK_ERROR) {
                    LOGE("协议解析失败（长度域异常），断开本会话");
                    s.stop = 1;
                    break;
                }

                if (type == PROTO_PKT_HEARTBEAT) {
                    pthread_mutex_lock(&s.send_mtx);
                    proto_send_heartbeat(client_fd, mono_ms());
                    pthread_mutex_unlock(&s.send_mtx);
                } else if (type == PROTO_PKT_CONTROL) {
                    handle_control(payload, payload_len);
                } else if (type == PROTO_PKT_VIDEO_PARAM) {
                    if (payload_len >= 4) {
                        int bps = (int)(((uint32_t)payload[0] << 24) |
                                        ((uint32_t)payload[1] << 16) |
                                        ((uint32_t)payload[2] << 8) |
                                        (uint32_t)payload[3]);
                        int rc;
                        if (bps < 500000)
                            bps = 500000;
                        else if (bps > 200000000)
                            bps = 200000000;
                        g_override_bitrate = bps;
                        rc = opt->fake ? 0
                                       : screen_capture_set_bitrate(bps);
                        LOGI("码率更新请求: %d bps -> %s (rc=%d)", bps,
                             rc == 0 ? "OK" : "FAILED", rc);
                    } else {
                        LOGW("非法 0x11 码率包（长度 %u），已忽略",
                             payload_len);
                    }
                } else if (type == PROTO_PKT_AEA_ARM) {
                    uint32_t magic = 0;
                    if (payload_len >= 4)
                        magic = ((uint32_t)payload[0] << 24) |
                                ((uint32_t)payload[1] << 16) |
                                ((uint32_t)payload[2] << 8) |
                                (uint32_t)payload[3];
                    if (magic == PROTO_AEA_MAGIC) {
                        aea_link_arm();
                    } else {
                        LOGW("0x2F AEA_ARM magic 不匹配（0x%x），已忽略",
                             magic);
                    }
                } else {
                    LOGW("未知包类型 0x%x（payload %u B），已忽略", type,
                         payload_len);
                }

                consumed_total += consumed;
                if (consumed_total >= acc_len)
                    break;
            }
            if (consumed_total > 0) {
                memmove(acc, acc + consumed_total, acc_len - consumed_total);
                acc_len -= consumed_total;
            }
            if (acc_len == sizeof(acc)) {
                LOGE("接收缓冲已满且无法解析出完整包，断开本会话");
                break;
            }
        }

        if (mono_ms() - last_caps_ms >= 100) {
            int caps;
            int reason;

            if (opt->aea_port > 0) {
                caps = aea_link_caps();
                reason = aea_link_reason();
            } else {
                caps = 0;
                reason = PROTO_CAPS_REASON_DISABLED;
            }
            if (caps != last_caps) {
                pthread_mutex_lock(&s.send_mtx);
                proto_send_control_caps(client_fd, (uint32_t)caps,
                                        (uint32_t)reason, (uint32_t)opt->width,
                                        (uint32_t)opt->height);
                pthread_mutex_unlock(&s.send_mtx);
                last_caps = caps;
                g_stats.aea_caps = caps;
                LOGI("已发送 0x20 控制能力包: caps=%d reason=%d", caps,
                     reason);
            }
            last_caps_ms = mono_ms();
        }

        if (mono_ms() - s.last_rx_ms > 10000) {
            LOGW("10 秒未收到客户端数据（心跳超时），关闭会话");
            break;
        }
        if (mono_ms() - last_status_ms > 5000) {
            LOGI("状态: 已发送 %llu 帧 / %llu KB, 音频 %llu 块 / %llu KB, "
                 "输入后端=%s, AEA=%d",
                 (unsigned long long)s.frames_sent,
                 (unsigned long long)(s.bytes_sent / 1024),
                 (unsigned long long)s.audio_chunks_sent,
                 (unsigned long long)(s.audio_bytes_sent / 1024),
                 input_backend_name(), aea_link_caps());
            last_status_ms = mono_ms();
        }
        /* 屏幕旋转跟随：显示尺寸变化时发 0x06（新显示逻辑尺寸/旋转角），
         * 采集/编码实例保持不动。 */
        if (capture_started && opt->follow_display &&
            mono_ms() - last_display_ms >= 500) {
            int dw = 0;
            int dh = 0;
            int drot = 0;
            last_display_ms = mono_ms();
            if (screen_capture_query_display_size(&dw, &dh, &drot) == 0 &&
                (dw != disp_w || dh != disp_h)) {
                int src;
                LOGI("显示方向变化: %dx%d rot=%d -> %dx%d rot=%d"
                     "（发 0x06，编码流 %dx%d 不变）",
                     disp_w, disp_h, disp_rot, dw, dh, drot, cap_w, cap_h);
                disp_w = dw;
                disp_h = dh;
                disp_rot = drot;
                g_stats.width = dw;
                g_stats.height = dh;
                pthread_mutex_lock(&s.send_mtx);
                sa.display_w = dw;
                sa.display_h = dh;
                sa.display_rot = drot;
                src = proto_send_display_info(s.fd, (uint32_t)dw,
                                              (uint32_t)dh, (uint32_t)drot);
                pthread_mutex_unlock(&s.send_mtx);
                if (src != 0) {
                    LOGE("发送显示信息失败 code=%d（连接可能已断开）", src);
                    break;
                }
            }
        }
    }

    s.stop = 1;
    aea_link_session_end();
    if (aq != NULL)
        aq_close(aq);
    vq_close(q);
    /* Unblock a sender possibly stuck in send() before joining it. */
    shutdown(client_fd, SHUT_RDWR);
    if (sender_started)
        pthread_join(sender, NULL);
    if (audio_sender_started)
        pthread_join(audio_sender, NULL);
    if (opt->fake)
        fake_stream_stop();
    else if (capture_started)
        screen_capture_stop();

    close(client_fd);
    vq_destroy(q);
    csd_destroy(csd);
    if (aq != NULL)
        aq_destroy(aq);
    pthread_mutex_destroy(&s.send_mtx);
    g_stats.client_connected = 0;
    g_stats.audio_source = -1;
    LOGI("会话结束: 共发送 %llu 帧 / %llu KB，音频 %llu 块 / %llu KB",
         (unsigned long long)s.frames_sent,
         (unsigned long long)(s.bytes_sent / 1024),
         (unsigned long long)s.audio_chunks_sent,
         (unsigned long long)(s.audio_bytes_sent / 1024));
}

/* ================================================================== */

int ohscrcpy_run(const ohscrcpy_options_t *opt)
{
    ohscrcpy_options_t o;
    struct sigaction sa;
    struct sockaddr_in addr;
    int one = 1;

    if (opt == NULL || opt->port <= 0 || opt->port > 65535 ||
        opt->fps <= 0 || opt->fps > 120) {
        LOGE("非法启动参数（port=%d, fps=%d）", opt ? opt->port : -1,
             opt ? opt->fps : -1);
        return 2;
    }
    if (g_running) {
        LOGE("服务已在运行，忽略重复启动");
        return -1;
    }
    g_running = 1;
    g_stop = 0;
    g_override_bitrate = 0;

    o = *opt;
    g_cur = o;

    memset(&g_stats, 0, sizeof(g_stats));
    g_stats.audio_source = -1;

    signal(SIGPIPE, SIG_IGN);
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);

    LOGI("OHScrcpy 设备端服务启动 (pid=%d, fake=%d, ignore_control=%d)",
         (int)getpid(), o.fake, o.ignore_control);

    if (resolve_size(&o) != 0) {
        g_running = 0;
        return 2;
    }
    g_cur = o;
    LOGI("配置: %dx%d @%dfps, %d bps, port=%d, 音频=%s(%s)", o.width,
         o.height, o.fps, o.bitrate, o.port, o.audio ? "on" : "off",
         o.audio ? (o.audio_source == OHSCRCPY_AUDIO_SOURCE_MIC ? "麦克风"
                                                                : "内录")
                 : "-");

    input_init(o.input_backend != NULL
                   ? o.input_backend
                   : (o.fake ? "fake" : "auto"),
               o.width, o.height);
    {
        int max_x = 0;
        int max_y = 0;
        if (input_get_touch_space(&max_x, &max_y) == 0)
            LOGI("输入后端: %s（注入坐标空间上限 %dx%d）", input_backend_name(),
                 max_x, max_y);
        else
            LOGW("输入后端: %s（未获得触摸坐标空间，注入可能失败）",
                 input_backend_name());
    }

    if (o.aea_port > 0 && aea_link_start(o.aea_port, o.width, o.height) != 0)
        LOGW("设备端注入不可用（回环桥启动失败），控制回退 PC 侧 uitest");

    g_listen_fd = socket(AF_INET, SOCK_STREAM, 0);
    if (g_listen_fd < 0) {
        LOGE("socket 创建失败: %s", strerror(errno));
        input_shutdown();
        g_running = 0;
        return 1;
    }    setsockopt(g_listen_fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons((uint16_t)o.port);
    if (bind(g_listen_fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        LOGE("bind 0.0.0.0:%d 失败: %s（端口被占用？）", o.port,
             strerror(errno));
        close(g_listen_fd);
        g_listen_fd = -1;
        input_shutdown();
        g_running = 0;
        return 1;
    }
    if (listen(g_listen_fd, 1) < 0) {
        LOGE("listen 失败: %s", strerror(errno));
        close(g_listen_fd);
        g_listen_fd = -1;
        input_shutdown();
        g_running = 0;
        return 1;
    }
    LOGI("监听 0.0.0.0:%d，等待客户端（桌面端: hdc fport tcp:1234 tcp:%d）",
         o.port, o.port);

    while (!g_stop) {
        struct sockaddr_in peer;
        socklen_t peer_len = sizeof(peer);
        int client_fd = accept(g_listen_fd, (struct sockaddr *)&peer,
                               &peer_len);

        if (client_fd < 0) {
            if (errno == EINTR)
                continue;
            if (!g_stop)
                LOGE("accept 失败: %s", strerror(errno));
            break;
        }
        g_client_fd = client_fd;
        LOGI("客户端已连接: %s:%d", inet_ntoa(peer.sin_addr),
             (int)ntohs(peer.sin_port));
        session_run(client_fd, &o);
        g_client_fd = -1;
        LOGI("回到监听状态");
    }

    input_shutdown();
    aea_link_stop();
    if (g_listen_fd >= 0) {
        close(g_listen_fd);
        g_listen_fd = -1;
    }
    g_running = 0;
    LOGI("服务退出");
    return 0;
}

void ohscrcpy_request_stop(void)
{
    g_stop = 1;
    if (g_listen_fd >= 0)
        shutdown(g_listen_fd, SHUT_RDWR);
    if (g_client_fd >= 0)
        shutdown(g_client_fd, SHUT_RDWR);
}

int ohscrcpy_is_running(void)
{
    return g_running;
}

int ohscrcpy_get_stats(ohscrcpy_stats_t *out)
{
    if (out == NULL)
        return -1;
    *out = g_stats;
    out->running = g_running;
    return 0;
}
