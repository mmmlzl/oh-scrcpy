/*
 * OHScrcpy server core.
 *
 * Shared by two front ends:
 *   - server/main.c          standalone CLI binary (root/工程机 设备)
 *   - app/entry/src/main/cpp HAP native library loaded via NAPI (零售机)
 *
 * The core owns the TCP listener (default 0.0.0.0:1080), the capture /
 * encode pipeline and the session state machine. It does not parse argv
 * (see ohscrcpy_parse_args, used by the CLI only) and never calls
 * printf-only UI helpers.
 */
#ifndef OHSCRCPY_SERVER_CORE_H
#define OHSCRCPY_SERVER_CORE_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    int fake;
    int port;
    int width;
    int height;
    int fps;
    int bitrate;
    int audio;
    int audio_source;
    const char *input_backend;
    /* 1 = HAP 模式：0x10 控制包由 PC 侧 `hdc shell uitest` 注入，
     * 设备端只记录一条日志后忽略。 */
    int ignore_control;
    /* 无障碍扩展回环桥端口（127.0.0.1）；0 = 关闭。HAP 默认 1235。 */
    int aea_port;
    /* 1 = 跟随默认显示方向：会话开始及运行中按显示宽高采集，屏幕旋转
     * 时按新宽高重启采集并重发 0x02 视频配置（HAP 模式启用）。 */
    int follow_display;
} ohscrcpy_options_t;

typedef struct {
    int running;
    int client_connected;
    int width;
    int height;
    int audio_source; /* OHSCRCPY_AUDIO_SOURCE_*，-1 = 未知/未启动 */
    int aea_caps;     /* bit0 = 无障碍扩展注入就绪 */
    uint64_t frames_sent;
    uint64_t bytes_sent;
    uint64_t audio_chunks_sent;
    uint64_t audio_bytes_sent;
} ohscrcpy_stats_t;

/* Fills *opt with defaults (port 1080, 30 fps, 4 Mbps, audio playback on). */
void ohscrcpy_options_init(ohscrcpy_options_t *opt);

/* Parses CLI arguments (binary front end). Returns 0 on success,
 * -1 on bad arguments (message logged); -h prints usage and exits. */
int ohscrcpy_parse_args(int argc, char **argv, ohscrcpy_options_t *opt);

/* Runs the accept/session loop; blocks until ohscrcpy_request_stop() or
 * a fatal error. Returns 0 on clean exit, 1 on socket errors, 2 on
 * configuration errors. */
int ohscrcpy_run(const ohscrcpy_options_t *opt);

/* Asks a running core (any thread) to stop and unblocks accept()/recv(). */
void ohscrcpy_request_stop(void);

int ohscrcpy_is_running(void);

/* Snapshot of the run counters; safe to call at any time. */
int ohscrcpy_get_stats(ohscrcpy_stats_t *out);

#ifdef __cplusplus
}
#endif

#endif /* OHSCRCPY_SERVER_CORE_H */
