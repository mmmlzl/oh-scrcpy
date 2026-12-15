#define _GNU_SOURCE
#include "fake_stream.h"

#include "fake_stream_data.h"
#include "log.h"
#include "screen_capture.h"

#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef struct {
    const uint8_t *data;
    uint32_t len;
    int keyframe;
} FakeNal;

static pthread_t g_thread;
static volatile int g_thread_started = 0;
static volatile int g_stop = 0;
static VideoQueue *g_queue = NULL;
static FakeNal *g_nals = NULL;
static int g_nal_count = 0;
static int g_fps = 30;

int fake_stream_available(void)
{
#if defined(FAKE_STREAM_DATA_LEN) && (FAKE_STREAM_DATA_LEN > 0)
    return 1;
#else
    return 0;
#endif
}

int fake_stream_width(void)
{
#ifdef FAKE_STREAM_WIDTH
    return FAKE_STREAM_WIDTH;
#else
    return 0;
#endif
}

int fake_stream_height(void)
{
#ifdef FAKE_STREAM_HEIGHT
    return FAKE_STREAM_HEIGHT;
#else
    return 0;
#endif
}

static size_t find_start_code(const uint8_t *data, size_t len, size_t from)
{
    size_t i;

    for (i = from; i + 3 <= len; i++) {
        if (data[i] == 0 && data[i + 1] == 0) {
            if (data[i + 2] == 1)
                return i;
            if (i + 3 < len && data[i + 2] == 0 && data[i + 3] == 1)
                return i;
        }
    }
    return (size_t)-1;
}

static size_t sc_len_at(const uint8_t *data, size_t len, size_t pos)
{
    if (pos + 4 <= len && data[pos] == 0 && data[pos + 1] == 0 &&
        data[pos + 2] == 0 && data[pos + 3] == 1)
        return 4;
    return 3;
}

static void *producer(void *arg)
{
    struct timespec next;
    uint64_t pts_ms = 0;
    int index = 0;
    long period_ns;
    int fps = g_fps > 0 ? g_fps : 30;

    (void)arg;
    period_ns = 1000000000L / fps;
    clock_gettime(CLOCK_MONOTONIC, &next);

    while (!g_stop) {
        FakeNal *nal = &g_nals[index];

        vq_push(g_queue, nal->data, nal->len, pts_ms, nal->keyframe, 0);
        pts_ms += (uint64_t)(1000 / fps);
        index = (index + 1) % g_nal_count;

        next.tv_nsec += period_ns;
        while (next.tv_nsec >= 1000000000L) {
            next.tv_nsec -= 1000000000L;
            next.tv_sec += 1;
        }
        while (!g_stop) {
            struct timespec now;
            long wait_ns;
            struct timespec req;

            clock_gettime(CLOCK_MONOTONIC, &now);
            if (now.tv_sec > next.tv_sec ||
                (now.tv_sec == next.tv_sec && now.tv_nsec >= next.tv_nsec))
                break;
            wait_ns = (long)((next.tv_sec - now.tv_sec) * 1000000000L +
                             (next.tv_nsec - now.tv_nsec));
            if (wait_ns > period_ns)
                wait_ns = period_ns;
            req.tv_sec = wait_ns / 1000000000L;
            req.tv_nsec = wait_ns % 1000000000L;
            nanosleep(&req, NULL);
        }
    }
    return NULL;
}

int fake_stream_start(VideoQueue *queue, CsdStore *csd, int fps)
{
    size_t sps_start = (size_t)-1;
    size_t sps_end = 0;
    size_t pps_start = (size_t)-1;
    size_t pps_end = 0;
    size_t pos;
    int payload_count = 0;

    if (!fake_stream_available()) {
        LOGW("--fake 模式没有内嵌码流（server/fake_stream_data.h 为空）。当前仅"
             "验证协议/心跳/控制；运行 scripts/gen_fake_stream.sh 重新生成后可"
             "获得可解码画面。");
        return 1;
    }
    if (g_thread_started)
        return 0;
    if (queue == NULL || csd == NULL)
        return 1;

    g_queue = queue;
    g_fps = fps > 0 ? fps : 30;

    /* First pass: locate the first SPS/PPS and count payload NALs. */
    pos = find_start_code(kFakeStreamData, FAKE_STREAM_DATA_LEN, 0);
    while (pos != (size_t)-1) {
        size_t sc = sc_len_at(kFakeStreamData, FAKE_STREAM_DATA_LEN, pos);
        size_t nal_start = pos + sc;
        size_t next = find_start_code(kFakeStreamData, FAKE_STREAM_DATA_LEN,
                                      nal_start);
        size_t nal_end =
            (next == (size_t)-1) ? (size_t)FAKE_STREAM_DATA_LEN : next;

        if (nal_end > nal_start) {
            uint8_t type = kFakeStreamData[nal_start] & 0x1F;
            if (type == 7 && sps_start == (size_t)-1) {
                sps_start = nal_start;
                sps_end = nal_end;
            } else if (type == 8 && pps_start == (size_t)-1) {
                pps_start = nal_start;
                pps_end = nal_end;
            } else if (type != 7 && type != 8) {
                payload_count++;
            }
        }
        pos = next;
    }

    if (sps_start == (size_t)-1 || pps_start == (size_t)-1 ||
        payload_count == 0) {
        LOGE("内嵌码流解析失败: sps=%s pps=%s payload_nals=%d",
             sps_start != (size_t)-1 ? "OK" : "缺失",
             pps_start != (size_t)-1 ? "OK" : "缺失", payload_count);
        return 1;
    }

    csd_set(csd, kFakeStreamData + sps_start,
            (uint32_t)(sps_end - sps_start),
            kFakeStreamData + pps_start,
            (uint32_t)(pps_end - pps_start),
            fake_stream_width(), fake_stream_height());
    LOGI("--fake 模式: 已发布 SPS/PPS (%u/%u B), 分辨率 %dx%d",
         (unsigned)(sps_end - sps_start), (unsigned)(pps_end - pps_start),
         fake_stream_width(), fake_stream_height());

    /* Second pass: build the cyclic payload NAL table. */
    g_nals = (FakeNal *)calloc((size_t)payload_count, sizeof(FakeNal));
    if (g_nals == NULL) {
        LOGE("fake NAL 表分配失败");
        return 1;
    }
    {
        int slot = 0;

        pos = find_start_code(kFakeStreamData, FAKE_STREAM_DATA_LEN, 0);
        while (pos != (size_t)-1 && slot < payload_count) {
            size_t sc = sc_len_at(kFakeStreamData, FAKE_STREAM_DATA_LEN, pos);
            size_t nal_start = pos + sc;
            size_t next = find_start_code(kFakeStreamData,
                                          FAKE_STREAM_DATA_LEN, nal_start);
            size_t nal_end = (next == (size_t)-1)
                                 ? (size_t)FAKE_STREAM_DATA_LEN
                                 : next;

            if (nal_end > nal_start) {
                uint8_t type = kFakeStreamData[nal_start] & 0x1F;
                if (type != 7 && type != 8) {
                    g_nals[slot].data = kFakeStreamData + nal_start;
                    g_nals[slot].len = (uint32_t)(nal_end - nal_start);
                    g_nals[slot].keyframe = (type == 5) ? 1 : 0;
                    slot++;
                }
            }
            pos = next;
        }
        g_nal_count = slot;
    }
    if (g_nal_count == 0) {
        LOGE("内嵌码流中没有可播放的 NAL 单元");
        free(g_nals);
        g_nals = NULL;
        return 1;
    }

    g_stop = 0;
    if (pthread_create(&g_thread, NULL, producer, NULL) != 0) {
        LOGE("fake producer 线程创建失败");
        free(g_nals);
        g_nals = NULL;
        return 1;
    }
    g_thread_started = 1;
    LOGI("--fake 模式已启动: %d 个 NAL 循环播放, %d fps", g_nal_count, g_fps);
    return 0;
}

void fake_stream_stop(void)
{
    if (!g_thread_started)
        return;
    g_stop = 1;
    pthread_join(g_thread, NULL);
    g_thread_started = 0;
    free(g_nals);
    g_nals = NULL;
    g_nal_count = 0;
}
