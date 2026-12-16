/*
 * AVScreenCapture (Surface RGBA) -> OH_VideoEncoder (Surface input) ->
 * H.264 Annex-B NAL units pushed into a VideoQueue.
 *
 * API notes (verified against OpenHarmony docs unless marked 需验证):
 *  - OH_AVScreenCapture has separate SetErrorCallback / SetStateCallback /
 *    SetDataCallback; SetCallback(capture, struct) exists since API10.
 *  - OH_AVScreenCapture_Init takes the config struct BY VALUE;
 *    dataType is an enum (OH_ORIGINAL_STREAM), video/audio sources are
 *    set inside videoInfo/audioInfo, NOT on dataType.
 *  - Surface capture requires videoCapInfo.videoSource ==
 *    OH_VIDEO_SOURCE_SURFACE_RGBA (SURFACE_ES / ENCODED_STREAM are not
 *    usable).
 *  - Encoder order: CreateByMime -> Configure -> GetSurface ->
 *    RegisterCallback -> Prepare -> Start -> StartScreenCaptureWithSurface.
 *  - 需验证: pixel format for surface input (official samples use
 *    AV_PIXEL_FORMAT_NV12; some SDK builds expect a dedicated
 *    SURFACE_FORMAT value). We retry with 4 before giving up.
 *  - OH_MD_KEY_FRAME_RATE is double, OH_MD_KEY_BITRATE is int64,
 *    OH_MD_KEY_I_FRAME_INTERVAL unit is milliseconds.
 *  - OH_AVCodecCallback field names are onNeedInputBuffer /
 *    onNewOutputBuffer (4-arg OH_AVBuffer callbacks).
 *  - 需验证: OH_AVCodecBufferAttr.pts unit is microseconds on most builds;
 *    we divide by 1000 for milliseconds and fall back to CLOCK_MONOTONIC
 *    when pts is unavailable.
 *  - 音频（API12 / SDK 5.0.0.71 已核对头文件）:
 *    SetDataCallback 回调为
 *    (capture, OH_AVBuffer*, OH_AVScreenCaptureBufferType, int64 ts, ud)，
 *    音频 buffer 直接从 OH_AVBuffer 读取（原始 PCM，dataType =
 *    OH_ORIGINAL_STREAM），不调用 AcquireAudioBuffer/ReleaseAudioBuffer
 *    （文档明示与 DataCallback 互斥）。音频任何失败只降级，不影响视频。
 */
#define _GNU_SOURCE
#include "screen_capture.h"

#include "log.h"

#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <multimedia/player_framework/native_avbuffer.h>
#include <multimedia/player_framework/native_avcapability.h>
#include <multimedia/player_framework/native_avcodec_base.h>
#include <multimedia/player_framework/native_avcodec_videoencoder.h>
#include <multimedia/player_framework/native_avformat.h>
#include <multimedia/player_framework/native_averrors.h>
#include <multimedia/player_framework/native_avscreen_capture.h>
#include <multimedia/player_framework/native_avscreen_capture_base.h>
#include <multimedia/player_framework/native_avscreen_capture_errors.h>
#include <native_window/external_window.h>
#include <window_manager/oh_display_manager.h>

#ifndef OHSCRCPY_MAX_ENCODED_FRAME
#define OHSCRCPY_MAX_ENCODED_FRAME (8u * 1024u * 1024u)
#endif

/* ================================================================== */
/* bounded frame queue                                                 */
/* ================================================================== */

struct VideoQueue {
    pthread_mutex_t lock;
    pthread_cond_t not_empty;
    VideoFrame *items;
    size_t capacity;
    size_t head;
    size_t count;
    int closed;
};

VideoQueue *vq_create(size_t capacity)
{
    VideoQueue *q;

    if (capacity == 0)
        capacity = 8;
    q = (VideoQueue *)calloc(1, sizeof(*q));
    if (q == NULL)
        return NULL;
    q->items = (VideoFrame *)calloc(capacity, sizeof(VideoFrame));
    if (q->items == NULL) {
        free(q);
        return NULL;
    }
    pthread_mutex_init(&q->lock, NULL);
    pthread_cond_init(&q->not_empty, NULL);
    q->capacity = capacity;
    return q;
}

static void queue_clear_locked(VideoQueue *q)
{
    while (q->count > 0) {
        free(q->items[q->head].data);
        memset(&q->items[q->head], 0, sizeof(VideoFrame));
        q->head = (q->head + 1) % q->capacity;
        q->count--;
    }
}

void vq_destroy(VideoQueue *q)
{
    if (q == NULL)
        return;
    pthread_mutex_lock(&q->lock);
    queue_clear_locked(q);
    pthread_mutex_unlock(&q->lock);
    pthread_cond_destroy(&q->not_empty);
    pthread_mutex_destroy(&q->lock);
    free(q->items);
    free(q);
}

int vq_push(VideoQueue *q, const uint8_t *data, uint32_t len,
            uint64_t pts_ms, int keyframe, int is_csd)
{
    uint8_t *copy;
    size_t slot;

    if (q == NULL || data == NULL || len == 0)
        return -1;
    if (len > OHSCRCPY_MAX_ENCODED_FRAME) {
        LOGW("丢弃超大编码帧: %u B", len);
        return -1;
    }
    copy = (uint8_t *)malloc(len);
    if (copy == NULL) {
        LOGE("队列拷贝失败: malloc(%u) 失败", len);
        return -1;
    }
    memcpy(copy, data, len);

    pthread_mutex_lock(&q->lock);
    if (q->closed) {
        pthread_mutex_unlock(&q->lock);
        free(copy);
        return -1;
    }
    if (q->count == q->capacity) {
        /* drop-oldest: keep latency bounded */
        free(q->items[q->head].data);
        memset(&q->items[q->head], 0, sizeof(VideoFrame));
        q->head = (q->head + 1) % q->capacity;
        q->count--;
    }
    slot = (q->head + q->count) % q->capacity;
    q->items[slot].data = copy;
    q->items[slot].len = len;
    q->items[slot].pts_ms = pts_ms;
    q->items[slot].keyframe = keyframe ? 1u : 0u;
    q->items[slot].is_csd = is_csd ? 1u : 0u;
    q->count++;
    pthread_cond_signal(&q->not_empty);
    pthread_mutex_unlock(&q->lock);
    return 0;
}

static void make_deadline(struct timespec *ts, int timeout_ms)
{
    clock_gettime(CLOCK_REALTIME, ts);
    ts->tv_sec += timeout_ms / 1000;
    ts->tv_nsec += (long)(timeout_ms % 1000) * 1000000L;
    if (ts->tv_nsec >= 1000000000L) {
        ts->tv_sec += 1;
        ts->tv_nsec -= 1000000000L;
    }
}

int vq_pop(VideoQueue *q, VideoFrame *frame, int timeout_ms)
{
    struct timespec deadline;

    if (q == NULL || frame == NULL)
        return -1;
    make_deadline(&deadline, timeout_ms);

    pthread_mutex_lock(&q->lock);
    while (q->count == 0 && !q->closed) {
        int rc = pthread_cond_timedwait(&q->not_empty, &q->lock, &deadline);
        if (rc == ETIMEDOUT)
            break;
    }
    if (q->count == 0) {
        int closed = q->closed;
        pthread_mutex_unlock(&q->lock);
        return closed ? -2 : -1;
    }
    *frame = q->items[q->head];
    memset(&q->items[q->head], 0, sizeof(VideoFrame));
    q->head = (q->head + 1) % q->capacity;
    q->count--;
    pthread_mutex_unlock(&q->lock);
    return 0;
}

void vq_close(VideoQueue *q)
{
    if (q == NULL)
        return;
    pthread_mutex_lock(&q->lock);
    q->closed = 1;
    pthread_cond_broadcast(&q->not_empty);
    pthread_mutex_unlock(&q->lock);
}

/* ================================================================== */
/* CSD (SPS/PPS) store                                                 */
/* ================================================================== */

struct CsdStore {
    pthread_mutex_t lock;
    uint8_t *sps;
    uint32_t sps_len;
    uint8_t *pps;
    uint32_t pps_len;
    int width;
    int height;
};

CsdStore *csd_create(void)
{
    CsdStore *csd = (CsdStore *)calloc(1, sizeof(*csd));

    if (csd == NULL)
        return NULL;
    pthread_mutex_init(&csd->lock, NULL);
    return csd;
}

void csd_destroy(CsdStore *csd)
{
    if (csd == NULL)
        return;
    free(csd->sps);
    free(csd->pps);
    pthread_mutex_destroy(&csd->lock);
    free(csd);
}

void csd_set(CsdStore *csd, const uint8_t *sps, uint32_t sps_len,
             const uint8_t *pps, uint32_t pps_len, int width, int height)
{
    uint8_t *sps_copy = NULL;
    uint8_t *pps_copy = NULL;

    if (csd == NULL || sps == NULL || pps == NULL ||
        sps_len == 0 || pps_len == 0)
        return;
    sps_copy = (uint8_t *)malloc(sps_len);
    pps_copy = (uint8_t *)malloc(pps_len);
    if (sps_copy == NULL || pps_copy == NULL) {
        free(sps_copy);
        free(pps_copy);
        LOGE("CSD 拷贝失败: malloc 失败");
        return;
    }
    memcpy(sps_copy, sps, sps_len);
    memcpy(pps_copy, pps, pps_len);

    pthread_mutex_lock(&csd->lock);
    free(csd->sps);
    free(csd->pps);
    csd->sps = sps_copy;
    csd->sps_len = sps_len;
    csd->pps = pps_copy;
    csd->pps_len = pps_len;
    if (width > 0 && height > 0) {
        csd->width = width;
        csd->height = height;
    }
    pthread_mutex_unlock(&csd->lock);
}

int csd_get(CsdStore *csd, uint8_t **sps, uint32_t *sps_len,
            uint8_t **pps, uint32_t *pps_len, int *width, int *height)
{
    uint8_t *sps_copy;
    uint8_t *pps_copy;

    if (csd == NULL || sps == NULL || sps_len == NULL || pps == NULL ||
        pps_len == NULL || width == NULL || height == NULL)
        return 0;

    pthread_mutex_lock(&csd->lock);
    if (csd->sps == NULL || csd->pps == NULL) {
        pthread_mutex_unlock(&csd->lock);
        return 0;
    }
    sps_copy = (uint8_t *)malloc(csd->sps_len);
    pps_copy = (uint8_t *)malloc(csd->pps_len);
    if (sps_copy != NULL && pps_copy != NULL) {
        memcpy(sps_copy, csd->sps, csd->sps_len);
        memcpy(pps_copy, csd->pps, csd->pps_len);
        *sps = sps_copy;
        *sps_len = csd->sps_len;
        *pps = pps_copy;
        *pps_len = csd->pps_len;
        *width = csd->width;
        *height = csd->height;
    } else {
        free(sps_copy);
        free(pps_copy);
        LOGE("CSD 读取失败: malloc 失败");
        pthread_mutex_unlock(&csd->lock);
        return 0;
    }
    pthread_mutex_unlock(&csd->lock);
    return 1;
}

/* ================================================================== */
/* Annex-B helpers                                                     */
/* ================================================================== */

static int start_code_len(const uint8_t *p, size_t remain, size_t *sc_len)
{
    if (remain >= 4 && p[0] == 0 && p[1] == 0 && p[2] == 0 && p[3] == 1) {
        *sc_len = 4;
        return 1;
    }
    if (remain >= 3 && p[0] == 0 && p[1] == 0 && p[2] == 1) {
        *sc_len = 3;
        return 1;
    }
    return 0;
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

static void extract_csd(const uint8_t *data, size_t len, CsdStore *csd,
                        int width, int height)
{
    size_t pos = find_start_code(data, len, 0);
    uint8_t *sps = NULL;
    uint8_t *pps = NULL;
    uint32_t sps_len = 0;
    uint32_t pps_len = 0;

    while (pos != (size_t)-1) {
        size_t sc_len = 0;
        size_t nal_start;
        size_t next;
        size_t nal_end;

        if (!start_code_len(data + pos, len - pos, &sc_len))
            break;
        nal_start = pos + sc_len;
        next = find_start_code(data, len, nal_start);
        nal_end = (next == (size_t)-1) ? len : next;

        if (nal_end > nal_start) {
            uint8_t nal_type = data[nal_start] & 0x1F;
            if (nal_type == 7 && sps == NULL) {
                sps = (uint8_t *)malloc(nal_end - nal_start);
                if (sps != NULL) {
                    memcpy(sps, data + nal_start, nal_end - nal_start);
                    sps_len = (uint32_t)(nal_end - nal_start);
                }
            } else if (nal_type == 8 && pps == NULL) {
                pps = (uint8_t *)malloc(nal_end - nal_start);
                if (pps != NULL) {
                    memcpy(pps, data + nal_start, nal_end - nal_start);
                    pps_len = (uint32_t)(nal_end - nal_start);
                }
            }
        }
        pos = next;
    }

    if (sps != NULL && pps != NULL) {
        csd_set(csd, sps, sps_len, pps, pps_len, width, height);
        LOGI("SPS/PPS 解析成功: SPS %u B, PPS %u B (%dx%d)", sps_len, pps_len,
             width, height);
    } else {
        LOGW("CSD buffer 中未同时找到 SPS/PPS（sps=%s pps=%s），视频配置包可能缺失",
             sps ? "OK" : "缺失", pps ? "OK" : "缺失");
    }
    free(sps);
    free(pps);
}

/* ================================================================== */
/* capture engine state                                                */
/* ================================================================== */

static OH_AVCodec *g_codec = NULL;
static OH_AVScreenCapture *g_capture = NULL;
static VideoQueue *g_queue = NULL;
static CsdStore *g_csd = NULL;
static AudioQueue *g_audio_queue = NULL;
static volatile int g_audio_source = OHSCRCPY_AUDIO_SOURCE_OFF;
static volatile int g_running = 0;
static int g_width = 0;
static int g_height = 0;

/* Callbacks run on encoder/capture threads and may still be in flight when
 * teardown() runs.  They must pass this gate before touching the queues/CSD;
 * teardown drains in-flight callbacks before detaching the pointers so the
 * session cannot free them under a callback. */
static pthread_mutex_t g_cb_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_cb_idle = PTHREAD_COND_INITIALIZER;
static int g_cb_inflight = 0;
static int g_tearing_down = 0;

static int cb_enter(void)
{
    int ok;

    pthread_mutex_lock(&g_cb_lock);
    ok = g_running && !g_tearing_down;
    if (ok)
        g_cb_inflight++;
    pthread_mutex_unlock(&g_cb_lock);
    return ok;
}

static void cb_exit(void)
{
    pthread_mutex_lock(&g_cb_lock);
    g_cb_inflight--;
    if (g_cb_inflight == 0)
        pthread_cond_broadcast(&g_cb_idle);
    pthread_mutex_unlock(&g_cb_lock);
}

/* 绝对 CLOCK_MONOTONIC 毫秒：心跳携带同域时间戳，客户端才能校准
 * 端到端延迟；若用会话相对时间，重连后两端口径不一致。 */
static uint64_t monotonic_ms(void)
{
    struct timespec ts;

    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u;
}

static const char *media_err_name(int code)
{
    switch (code) {
    case 0: return "OK";
    case 1: return "NO_MEMORY";
    case 2: return "OPERATE_NOT_PERMIT（权限/授权不足）";
    case 401: return "INVALID_PARAMETER（参数错误）";
    /* 典型内部错误码，需验证：以本地 SDK native_averrors.h 为准 */
    case 5400101: return "INTERNAL_NO_MEMORY";
    case 5400102: return "OPERATION_NOT_ALLOWED";
    case 5400103: return "IO_ERROR";
    case 5400105: return "SERVICE_DIED";
    case 5400106: return "UNSUPPORT_FORMAT";
    default: return "UNKNOWN";
    }
}

/* ---- encoder callbacks --------------------------------------------- */

static void on_encoder_error(OH_AVCodec *codec, int32_t error_code,
                             void *user_data)
{
    (void)codec;
    (void)user_data;
    LOGE("编码器错误: OH_AVErrCode=%d [%s]", error_code,
         media_err_name(error_code));
}

static void on_stream_changed(OH_AVCodec *codec, OH_AVFormat *format,
                              void *user_data)
{
    int32_t width = 0;
    int32_t height = 0;

    (void)codec;
    (void)user_data;
    if (format != NULL) {
        OH_AVFormat_GetIntValue(format, OH_MD_KEY_WIDTH, &width);
        OH_AVFormat_GetIntValue(format, OH_MD_KEY_HEIGHT, &height);
    }
    LOGI("编码器输出流参数变化: %dx%d", width, height);
    if (width > 0 && height > 0) {
        pthread_mutex_lock(&g_cb_lock);
        g_width = width;
        g_height = height;
        pthread_mutex_unlock(&g_cb_lock);
    }
}

static void on_need_input(OH_AVCodec *codec, uint32_t index,
                          OH_AVBuffer *buffer, void *user_data)
{
    (void)codec;
    (void)index;
    (void)buffer;
    (void)user_data;
    /* Surface 输入模式不应触发该回调；若出现说明编码器配置异常。 */
    LOGD("onNeedInputData 在 Surface 输入模式下被调用（已忽略）");
}

static int nal_is_idr(const uint8_t *data, int len)
{
    /* 实测部分 HarmonyOS 编码器输出 IDR 时不置
     * AVCODEC_BUFFER_FLAGS_SYNC_FRAME，需按 Annex-B NAL 类型补判。 */
    int i = 0;
    while (i + 4 < len) {
        if (data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 1) {
            if ((data[i + 3] & 0x1F) == 5)
                return 1;
            i += 3;
        } else {
            i++;
        }
    }
    return 0;
}

static void on_new_output(OH_AVCodec *codec, uint32_t index,
                          OH_AVBuffer *buffer, void *user_data)
{
    OH_AVCodecBufferAttr attr;
    uint8_t *addr;

    (void)user_data;

    if (buffer == NULL) {
        OH_VideoEncoder_FreeOutputBuffer(codec, index);
        return;
    }
    memset(&attr, 0, sizeof(attr));
    if (OH_AVBuffer_GetBufferAttr(buffer, &attr) != 0) {
        LOGE("OH_AVBuffer_GetBufferAttr 失败，丢弃输出 buffer");
        OH_VideoEncoder_FreeOutputBuffer(codec, index);
        return;
    }

    if ((attr.flags & AVCODEC_BUFFER_FLAGS_EOS) != 0) {
        LOGI("编码器输出 EOS");
        OH_VideoEncoder_FreeOutputBuffer(codec, index);
        return;
    }

    if (!cb_enter()) {
        OH_VideoEncoder_FreeOutputBuffer(codec, index);
        return;
    }

    addr = OH_AVBuffer_GetAddr(buffer);
    if (addr == NULL || attr.size <= 0 || g_queue == NULL) {
        OH_VideoEncoder_FreeOutputBuffer(codec, index);
        cb_exit();
        return;
    }

    if ((attr.flags & AVCODEC_BUFFER_FLAGS_CODEC_DATA) != 0) {
        int width;
        int height;

        pthread_mutex_lock(&g_cb_lock);
        width = g_width;
        height = g_height;
        pthread_mutex_unlock(&g_cb_lock);
        extract_csd(addr + attr.offset, (size_t)attr.size, g_csd, width,
                    height);
    } else {
        /* 实证（ALN-AL00/API26）：attr.pts 为 CLOCK_MONOTONIC 纳秒
         * （首帧 3.95e13 = 开机 10.9h），换算毫秒须 /1e6；
         * 与心跳 dev_ms 同域，客户端才能算绝对延迟。 */
        uint64_t pts_ms = (attr.pts > 0)
                              ? (uint64_t)(attr.pts / 1000000)
                              : monotonic_ms();
        int keyframe = (attr.flags & AVCODEC_BUFFER_FLAGS_SYNC_FRAME) != 0;
        if (!keyframe)
            keyframe = nal_is_idr(addr + attr.offset, (int)attr.size);
        vq_push(g_queue, addr + attr.offset, (uint32_t)attr.size, pts_ms,
                keyframe, 0);
    }
    OH_VideoEncoder_FreeOutputBuffer(codec, index);
    cb_exit();
}

/* ---- screen capture callbacks --------------------------------------- */

static void on_capture_error(OH_AVScreenCapture *capture, int32_t error_code,
                             void *user_data)
{
    (void)capture;
    (void)user_data;
    LOGE("屏幕采集错误: code=%d [%s]（2/5401xxx 多为授权或权限问题）",
         error_code, media_err_name(error_code));
}

static void on_capture_state(OH_AVScreenCapture *capture,
                             OH_AVScreenCaptureStateCode state_code,
                             void *user_data)
{
    (void)capture;
    (void)user_data;
    LOGI("屏幕采集状态变化: %d", (int)state_code);
}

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

/* OH_AVScreenCapture_OnBufferAvailable（API12）:
 * (capture, OH_AVBuffer*, OH_AVScreenCaptureBufferType, int64 ts, ud)。
 * 音频数据直接从 buffer 读；Surface 模式下视频不经此回调。 */
static void on_capture_buffer_available(OH_AVScreenCapture *capture,
                                        OH_AVBuffer *buffer,
                                        OH_AVScreenCaptureBufferType buffer_type,
                                        int64_t timestamp, void *user_data)
{
    OH_AVCodecBufferAttr attr;
    uint8_t *addr;
    int wanted;
    uint32_t flags = 0;
    uint64_t pts_ms;

    (void)capture;
    (void)user_data;

    if (buffer_type == OH_SCREEN_CAPTURE_BUFFERTYPE_AUDIO_INNER) {
        wanted = OHSCRCPY_AUDIO_SOURCE_PLAYBACK;
        flags = 0;
    } else if (buffer_type == OH_SCREEN_CAPTURE_BUFFERTYPE_AUDIO_MIC) {
        wanted = OHSCRCPY_AUDIO_SOURCE_MIC;
        flags = 1;
    } else {
        /* Surface 模式下视频不经 data 回调；忽略。 */
        return;
    }
    if (!cb_enter())
        return;
    if (g_audio_queue == NULL || buffer == NULL) {
        cb_exit();
        return;
    }
    if (wanted != (int)g_audio_source) {
        cb_exit();
        return;
    }

    memset(&attr, 0, sizeof(attr));
    if (OH_AVBuffer_GetBufferAttr(buffer, &attr) != 0) {
        cb_exit();
        return;
    }
    addr = OH_AVBuffer_GetAddr(buffer);
    if (addr == NULL || attr.size <= 0) {
        cb_exit();
        return;
    }
    if (attr.pts > 0)
        pts_ms = (uint64_t)(attr.pts / 1000000);
    else if (timestamp > 0)
        pts_ms = (uint64_t)(timestamp / 1000000);
    else
        pts_ms = monotonic_ms();
    aq_push(g_audio_queue, addr + attr.offset, (uint32_t)attr.size, pts_ms,
            flags);
    cb_exit();
}

/* ---- encoder setup ---------------------------------------------------- */

static int try_encoder_config(OHNativeWindow **window_out, int width,
                              int height, int fps, int bitrate,
                              int pixel_format, int verbose)
{
    OH_AVFormat *format;
    OH_AVCodec *codec;
    OHNativeWindow *window = NULL;
    OH_AVCodecCallback cb;
    OH_AVErrCode rc;

    codec = OH_VideoEncoder_CreateByMime(OH_AVCODEC_MIMETYPE_VIDEO_AVC);
    if (codec == NULL)
        return -ENODEV;

    format = OH_AVFormat_Create();
    if (format == NULL) {
        OH_VideoEncoder_Destroy(codec);
        return -ENOMEM;
    }
    OH_AVFormat_SetIntValue(format, OH_MD_KEY_WIDTH, width);
    OH_AVFormat_SetIntValue(format, OH_MD_KEY_HEIGHT, height);
    OH_AVFormat_SetLongValue(format, OH_MD_KEY_BITRATE, (int64_t)bitrate);
    OH_AVFormat_SetDoubleValue(format, OH_MD_KEY_FRAME_RATE, (double)fps);
    /* 低延迟：编码器不多持输入/输出帧；CBR 平滑无线突发；
     * I 帧间隔 500ms 限制丢帧后的恢复等待。 */
    OH_AVFormat_SetIntValue(format, OH_MD_KEY_VIDEO_ENABLE_LOW_LATENCY, 1);
    OH_AVFormat_SetIntValue(format, OH_MD_KEY_VIDEO_ENCODE_BITRATE_MODE,
                            BITRATE_MODE_CBR);
    OH_AVFormat_SetIntValue(format, OH_MD_KEY_I_FRAME_INTERVAL, 500);
    OH_AVFormat_SetIntValue(format, OH_MD_KEY_PIXEL_FORMAT, pixel_format);

    rc = OH_VideoEncoder_Configure(codec, format);
    OH_AVFormat_Destroy(format);
    if (rc != AV_ERR_OK) {
        if (verbose)
            LOGW("编码器 Configure 失败 (pixel_format=%d, rc=%d [%s])",
                 pixel_format, (int)rc, media_err_name((int)rc));
        OH_VideoEncoder_Destroy(codec);
        return (int)rc;
    }

    rc = OH_VideoEncoder_GetSurface(codec, &window);
    if (rc != AV_ERR_OK || window == NULL) {
        LOGE("OH_VideoEncoder_GetSurface 失败 rc=%d [%s]",
             (int)rc, media_err_name((int)rc));
        OH_VideoEncoder_Destroy(codec);
        return -EIO;
    }

    memset(&cb, 0, sizeof(cb));
    cb.onError = on_encoder_error;
    cb.onStreamChanged = on_stream_changed;
    cb.onNeedInputBuffer = on_need_input;
    cb.onNewOutputBuffer = on_new_output;
    rc = OH_VideoEncoder_RegisterCallback(codec, cb, NULL);
    if (rc != AV_ERR_OK) {
        LOGE("RegisterCallback 失败 rc=%d [%s]", (int)rc,
             media_err_name((int)rc));
        OH_VideoEncoder_Destroy(codec);
        return -EIO;
    }

    rc = OH_VideoEncoder_Prepare(codec);
    if (rc != AV_ERR_OK) {
        LOGE("OH_VideoEncoder_Prepare 失败 rc=%d [%s]", (int)rc,
             media_err_name((int)rc));
        OH_VideoEncoder_Destroy(codec);
        return -EIO;
    }

    rc = OH_VideoEncoder_Start(codec);
    if (rc != AV_ERR_OK) {
        LOGE("OH_VideoEncoder_Start 失败 rc=%d [%s]", (int)rc,
             media_err_name((int)rc));
        OH_VideoEncoder_Destroy(codec);
        return -EIO;
    }

    g_codec = codec;
    *window_out = window;
    LOGI("H.264 编码器已启动: %dx%d @%dfps, %d bps (pixel_format=%d)",
         width, height, fps, bitrate, pixel_format);
    return 0;
}

static void teardown(void)
{
    /* Close the gate, drain in-flight callbacks, then detach the queues so
     * the session may free them.  SDK Stop/Destroy run unlocked: they may
     * wait for codec threads currently blocked on the gate. */
    pthread_mutex_lock(&g_cb_lock);
    g_running = 0;
    g_tearing_down = 1;
    while (g_cb_inflight > 0)
        pthread_cond_wait(&g_cb_idle, &g_cb_lock);
    g_queue = NULL;
    g_csd = NULL;
    g_audio_queue = NULL;
    g_audio_source = OHSCRCPY_AUDIO_SOURCE_OFF;
    pthread_mutex_unlock(&g_cb_lock);

    if (g_capture != NULL) {
        OH_AVScreenCapture_StopScreenCapture(g_capture);
        OH_AVScreenCapture_Release(g_capture);
        g_capture = NULL;
    }
    if (g_codec != NULL) {
        OH_VideoEncoder_Stop(g_codec);
        OH_VideoEncoder_Destroy(g_codec);
        g_codec = NULL;
    }

    pthread_mutex_lock(&g_cb_lock);
    g_tearing_down = 0;
    pthread_mutex_unlock(&g_cb_lock);
}

/* 用给定音频源创建并启动一个采集实例。失败返回 NULL 并写 *err_out；
 * 编码器/Surface（window）由调用方复用，不受影响。 */
static OH_AVScreenCapture *create_capture_for_source(
    OHNativeWindow *window, int width, int height, int fps, int bitrate,
    int source, long *err_out)
{
    OH_AVScreenCaptureConfig config;
    OH_AVScreenCapture *capture;
    OH_AVSCREEN_CAPTURE_ErrCode cap_rc;

    capture = OH_AVScreenCapture_Create();
    if (capture == NULL) {
        LOGE("OH_AVScreenCapture_Create 失败");
        *err_out = -ENODEV;
        return NULL;
    }
    OH_AVScreenCapture_SetErrorCallback(capture, on_capture_error, NULL);
    OH_AVScreenCapture_SetStateCallback(capture, on_capture_state, NULL);
    if (source != OHSCRCPY_AUDIO_SOURCE_OFF)
        OH_AVScreenCapture_SetDataCallback(capture, on_capture_buffer_available,
                                          NULL);

    memset(&config, 0, sizeof(config));
    config.captureMode = OH_CAPTURE_HOME_SCREEN;
    /* 已核对 SDK 5.0.0.71：dataType 是枚举，源类型在 videoInfo/audioInfo。 */
    config.dataType = OH_ORIGINAL_STREAM;
    /* 已核实: Surface 模式必须用 RGBA 源；SURFACE_ES/编码流不可用。 */
    config.videoInfo.videoCapInfo.videoFrameWidth = width;
    config.videoInfo.videoCapInfo.videoFrameHeight = height;
    config.videoInfo.videoCapInfo.videoSource = OH_VIDEO_SOURCE_SURFACE_RGBA;
    /* Surface 模式下 videoEncInfo 仅作信息填写。 */
    config.videoInfo.videoEncInfo.videoCodec = OH_H264;
    config.videoInfo.videoEncInfo.videoBitrate = bitrate;
    config.videoInfo.videoEncInfo.videoFrameRate = fps;
    /* 仅启用请求的音频源（另一源保持全零 → 不采集）。 */
    if (source == OHSCRCPY_AUDIO_SOURCE_PLAYBACK) {
        config.audioInfo.innerCapInfo.audioSampleRate =
            OHSCRCPY_AUDIO_SAMPLE_RATE;
        config.audioInfo.innerCapInfo.audioChannels = OHSCRCPY_AUDIO_CHANNELS;
        config.audioInfo.innerCapInfo.audioSource = OH_ALL_PLAYBACK;
    } else if (source == OHSCRCPY_AUDIO_SOURCE_MIC) {
        config.audioInfo.micCapInfo.audioSampleRate = OHSCRCPY_AUDIO_SAMPLE_RATE;
        config.audioInfo.micCapInfo.audioChannels = OHSCRCPY_AUDIO_CHANNELS;
        config.audioInfo.micCapInfo.audioSource = OH_MIC;
    }

    cap_rc = AV_SCREEN_CAPTURE_ERR_OK;

    cap_rc = OH_AVScreenCapture_Init(capture, config);
    if (cap_rc != AV_SCREEN_CAPTURE_ERR_OK) {
        LOGE("OH_AVScreenCapture_Init 失败 (音频源=%s): %d [%s]。常见原因："
             "1) 进程无屏幕采集授权（系统隐私弹窗未确认）；2) 非系统签名/无 "
             "CAPTURE_SCREEN 权限或 ACL；3) 开发板未放开 "
             "EXEMPT_CAPTURE_SCREEN_AUTHORIZE（需验证）。",
             audio_source_name(source), (int)cap_rc,
             media_err_name((int)cap_rc));
        OH_AVScreenCapture_Release(capture);
        *err_out = -(long)cap_rc;
        return NULL;
    }

    cap_rc = OH_AVScreenCapture_SetMicrophoneEnabled(
        capture, source == OHSCRCPY_AUDIO_SOURCE_MIC);
    if (cap_rc != AV_SCREEN_CAPTURE_ERR_OK) {
        LOGW("SetMicrophoneEnabled(%d) 返回 %d [%s]，麦克风可能不可用",
             source == OHSCRCPY_AUDIO_SOURCE_MIC, (int)cap_rc,
             media_err_name((int)cap_rc));
    }

    cap_rc = OH_AVScreenCapture_StartScreenCaptureWithSurface(capture, window);
    if (cap_rc != AV_SCREEN_CAPTURE_ERR_OK) {
        LOGE("StartScreenCaptureWithSurface 失败 (音频源=%s): %d [%s]。"
             "该调用需要 API 12+ 且设备具备屏幕采集能力；授权失败会返回 2 "
             "(OPERATE_NOT_PERMIT)。",
             audio_source_name(source), (int)cap_rc,
             media_err_name((int)cap_rc));
        OH_AVScreenCapture_Release(capture);
        *err_out = -(long)cap_rc;
        return NULL;
    }

    *err_out = 0;
    return capture;
}

int screen_capture_start(int width, int height, int fps, int bitrate,
                         VideoQueue *queue, CsdStore *csd,
                         AudioQueue *audio_queue, int audio_source)
{
    OHNativeWindow *window = NULL;
    int rc;
    /* 候选 1: 官方样例使用的 NV12；候选 2: SURFACE_FORMAT（值 4，需验证）。 */
    const int pixel_candidates[2] = { AV_PIXEL_FORMAT_NV12, 4 };
    int i;
    int configured = 0;
    int candidates[3];
    int n = 0;
    int source_requested = audio_source;
    OH_AVScreenCapture *capture = NULL;
    long err = 0;

    pthread_mutex_lock(&g_cb_lock);
    if (g_running) {
        pthread_mutex_unlock(&g_cb_lock);
        return 0;
    }
    pthread_mutex_unlock(&g_cb_lock);
    if (queue == NULL || csd == NULL || width <= 0 || height <= 0 || fps <= 0)
        return -EINVAL;
    if (audio_queue == NULL)
        audio_source = OHSCRCPY_AUDIO_SOURCE_OFF;

    pthread_mutex_lock(&g_cb_lock);
    g_queue = queue;
    g_csd = csd;
    g_audio_queue = audio_queue;
    g_width = width;
    g_height = height;
    pthread_mutex_unlock(&g_cb_lock);

    for (i = 0; i < 2; i++) {
        rc = try_encoder_config(&window, width, height, fps, bitrate,
                                pixel_candidates[i], i == 0);
        if (rc == 0) {
            configured = 1;
            break;
        }
        if (rc == -ENODEV)
            break; /* 编码器整体不可用，换 pixel format 也没用 */
    }
    if (!configured) {
        LOGE("编码器初始化失败：H.264 硬件编码不可用或参数被拒绝。"
             "检查 SysCap、分辨率是否为编码器支持值（建议偶数）、"
             "以及 pixel_format 候选是否匹配本 SDK。");
        teardown();
        return -EINVAL;
    }

    /* 音频候选链：请求源 -> （内录时）麦克风 -> 关闭，保证视频可用。 */
    if (audio_source == OHSCRCPY_AUDIO_SOURCE_PLAYBACK) {
        candidates[n++] = OHSCRCPY_AUDIO_SOURCE_PLAYBACK;
        candidates[n++] = OHSCRCPY_AUDIO_SOURCE_MIC;
    } else if (audio_source == OHSCRCPY_AUDIO_SOURCE_MIC) {
        candidates[n++] = OHSCRCPY_AUDIO_SOURCE_MIC;
    }
    candidates[n++] = OHSCRCPY_AUDIO_SOURCE_OFF;

    pthread_mutex_lock(&g_cb_lock);
    g_running = 1;
    pthread_mutex_unlock(&g_cb_lock);
    for (i = 0; i < n && capture == NULL; i++) {
        int src = candidates[i];
        capture = create_capture_for_source(window, width, height, fps,
                                            bitrate, src, &err);
        if (capture != NULL) {
            g_capture = capture;
            pthread_mutex_lock(&g_cb_lock);
            g_audio_source = src;
            pthread_mutex_unlock(&g_cb_lock);
            if (src != source_requested) {
                LOGW("音频已回退: 请求 %s -> 实际 %s",
                     audio_source_name(source_requested),
                     audio_source_name(src));
            }
            break;
        }
        if (i + 1 < n) {
            LOGW("音频源 %s 启动失败 (err=%ld)，尝试下一候选",
                 audio_source_name(src), err);
        }
    }
    if (capture == NULL) {
        LOGE("屏幕采集启动失败（视频链路不可用），最后错误 code=%ld [%s]。"
             "可用 --fake 验证协议链路，或排查权限/签名问题（见 README）。",
             err, media_err_name((int)(err < 0 ? -err : err)));
        teardown();
        return -EINVAL;
    }

    LOGI("屏幕采集已启动 (Surface RGBA -> 编码器): %dx%d，音频源=%s", width,
         height, audio_source_name(g_audio_source));
    return 0;
}

int screen_capture_set_bitrate(int bitrate_bps)
{
    OH_AVFormat *format;
    OH_AVErrCode rc;

    if (!g_running || g_codec == NULL)
        return -ENOENT;
    if (bitrate_bps <= 0)
        return -EINVAL;
    format = OH_AVFormat_Create();
    if (format == NULL)
        return -ENOMEM;
    OH_AVFormat_SetLongValue(format, OH_MD_KEY_BITRATE, (int64_t)bitrate_bps);
    /* 仅 Start 后可调；机型不支持时返回错误码，由调用方记录并兜底到
     * 下一会话重新建编码器时生效。 */
    rc = OH_VideoEncoder_SetParameter(g_codec, format);
    OH_AVFormat_Destroy(format);
    if (rc != AV_ERR_OK) {
        LOGW("动态修改码率失败 (bps=%d, rc=%d [%s])", bitrate_bps, (int)rc,
             media_err_name((int)rc));
        return (int)rc;
    }
    LOGI("编码码率已更新: %d bps", bitrate_bps);
    return 0;
}

void screen_capture_stop(void)
{
    teardown();
}

int screen_capture_is_running(void)
{
    return g_running;
}

int screen_capture_active_audio_source(void)
{
    return g_audio_source;
}

int screen_capture_query_display_size(int *width, int *height, int *rotation)
{
    int32_t dw = 0;
    int32_t dh = 0;
    NativeDisplayManager_Rotation rot = DISPLAY_MANAGER_ROTATION_0;
    int lo;
    int hi;
    int landscape = 0;

    if (width == NULL || height == NULL)
        return -EINVAL;
    if (OH_NativeDisplayManager_GetDefaultDisplayWidth(&dw) !=
            DISPLAY_MANAGER_OK ||
        OH_NativeDisplayManager_GetDefaultDisplayHeight(&dh) !=
            DISPLAY_MANAGER_OK)
        return -EIO;
    if (dw <= 0 || dh <= 0)
        return -EINVAL;
    /* 宽高字段是否已按旋转对调因系统版本而异，用 rotation 归一化：
     * 90/270 为横屏、0/180 为竖屏；个别版本锁定横屏时旋转角不变，
     * 此时宽高已对调（dw > dh），一并视为横屏。 */
    if (OH_NativeDisplayManager_GetDefaultDisplayRotation(&rot) ==
        DISPLAY_MANAGER_OK) {
        landscape = (rot == DISPLAY_MANAGER_ROTATION_90 ||
                     rot == DISPLAY_MANAGER_ROTATION_270);
    }
    if (dw > dh)
        landscape = 1;
    lo = dw < dh ? dw : dh;
    hi = dw > dh ? dw : dh;
    *width = landscape ? hi : lo;
    *height = landscape ? lo : hi;
    if (rotation != NULL)
        *rotation = (int)rot;
    return 0;
}
