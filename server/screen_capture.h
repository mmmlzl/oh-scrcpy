/*
 * Screen capture (AVScreenCapture, Surface RGBA source) feeding an
 * OH_VideoEncoder in Surface mode, plus the shared bounded frame queue
 * and SPS/PPS store used by both real capture and --fake mode.
 *
 * Audio (optional): the same capture instance delivers PCM buffers via
 * OH_AVScreenCapture_SetDataCallback -> on_capture_buffer_available,
 * which copies them into an AudioQueue for the audio sender thread.
 */
#ifndef OHSCRCPY_SCREEN_CAPTURE_H
#define OHSCRCPY_SCREEN_CAPTURE_H

#include <stddef.h>
#include <stdint.h>

#include "audio_queue.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 音频参数按捕获侧配置原样下行（0x04 配置包）。 */
#define OHSCRCPY_AUDIO_SAMPLE_RATE 48000
#define OHSCRCPY_AUDIO_CHANNELS 2

#define OHSCRCPY_AUDIO_SOURCE_OFF 0
#define OHSCRCPY_AUDIO_SOURCE_PLAYBACK 1  /* 内录：设备媒体声音 */
#define OHSCRCPY_AUDIO_SOURCE_MIC 2       /* 麦克风 */

typedef struct {
    uint8_t *data;    /* owned, free() by consumer */
    uint32_t len;
    uint64_t pts_ms;
    uint32_t keyframe;
    uint32_t is_csd;  /* 1 = SPS/PPS codec-config payload */
} VideoFrame;

/* ---- bounded frame queue (drop-oldest) --------------------------- */

typedef struct VideoQueue VideoQueue;

VideoQueue *vq_create(size_t capacity);
void vq_destroy(VideoQueue *q);

/* Copies data into the queue. Returns 0, or -1 when the queue is closed. */
int vq_push(VideoQueue *q, const uint8_t *data, uint32_t len,
            uint64_t pts_ms, int keyframe, int is_csd);

/* 0 = frame popped (caller frees frame->data), -1 = timeout,
 * -2 = closed and empty. */
int vq_pop(VideoQueue *q, VideoFrame *frame, int timeout_ms);
void vq_close(VideoQueue *q);

/* ---- SPS/PPS store ------------------------------------------------ */

typedef struct CsdStore CsdStore;

CsdStore *csd_create(void);
void csd_destroy(CsdStore *csd);
void csd_set(CsdStore *csd, const uint8_t *sps, uint32_t sps_len,
             const uint8_t *pps, uint32_t pps_len, int width, int height);

/* 1 = available (out buffers are malloc'ed, caller frees), 0 = not set */
int csd_get(CsdStore *csd, uint8_t **sps, uint32_t *sps_len,
            uint8_t **pps, uint32_t *pps_len, int *width, int *height);

/* ---- capture engine ------------------------------------------------ */

/* Starts encoder (surface mode) + AVScreenCapture and pushes encoded
 * NAL units into `queue`; SPS/PPS go to `csd`. When `audio_queue` is
 * non-NULL and `audio_source` != OFF, PCM buffers are pushed there and
 * audio_source degrades gracefully (playback -> mic -> off) without
 * breaking the video path. Returns 0 on success. */
int screen_capture_start(int width, int height, int fps, int bitrate,
                         VideoQueue *queue, CsdStore *csd,
                         AudioQueue *audio_queue, int audio_source);
/* Dynamically switch the running encoder's bitrate (bps). Returns 0 on
 * success, negative errno-like or AVErrCode value otherwise. */
int screen_capture_set_bitrate(int bitrate_bps);
void screen_capture_stop(void);
int screen_capture_is_running(void);

/* 查询默认显示当前朝向的宽高与旋转角（rotation 原值 0..3；
 * 90/270 或宽高已对调视为横屏，返回 width >= height 的横屏尺寸；其余
 * 为竖屏）。返回 0 成功，负值失败。 */
int screen_capture_query_display_size(int *width, int *height, int *rotation);

/* Actual audio source after fallback (OHSCRCPY_AUDIO_SOURCE_*); valid
 * after a successful screen_capture_start(). */
int screen_capture_active_audio_source(void);

#ifdef __cplusplus
}
#endif

#endif /* OHSCRCPY_SCREEN_CAPTURE_H */
