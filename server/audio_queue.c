#include "audio_queue.h"

#include "log.h"

#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

/* 单块上限：20ms@48k 双声道 S16LE 约 3.8KB，留足余量。 */
#define AQ_MAX_CHUNK (64u * 1024u)

struct AudioQueue {
    pthread_mutex_t lock;
    pthread_cond_t not_empty;
    AudioChunk *items;
    size_t capacity;
    size_t head;
    size_t count;
    size_t bytes;
    size_t max_bytes;
    int closed;
};

AudioQueue *aq_create(size_t capacity, size_t max_bytes)
{
    AudioQueue *q;

    if (capacity == 0)
        capacity = 32;
    if (max_bytes == 0)
        max_bytes = 256u * 1024u;
    q = (AudioQueue *)calloc(1, sizeof(*q));
    if (q == NULL)
        return NULL;
    q->items = (AudioChunk *)calloc(capacity, sizeof(AudioChunk));
    if (q->items == NULL) {
        free(q);
        return NULL;
    }
    pthread_mutex_init(&q->lock, NULL);
    pthread_cond_init(&q->not_empty, NULL);
    q->capacity = capacity;
    q->max_bytes = max_bytes;
    return q;
}

static void drop_oldest_locked(AudioQueue *q)
{
    free(q->items[q->head].data);
    q->bytes -= q->items[q->head].len;
    memset(&q->items[q->head], 0, sizeof(AudioChunk));
    q->head = (q->head + 1) % q->capacity;
    q->count--;
}

void aq_destroy(AudioQueue *q)
{
    if (q == NULL)
        return;
    pthread_mutex_lock(&q->lock);
    while (q->count > 0)
        drop_oldest_locked(q);
    pthread_mutex_unlock(&q->lock);
    pthread_cond_destroy(&q->not_empty);
    pthread_mutex_destroy(&q->lock);
    free(q->items);
    free(q);
}

int aq_push(AudioQueue *q, const uint8_t *data, uint32_t len,
            uint64_t pts_ms, uint32_t flags)
{
    uint8_t *copy;
    size_t slot;

    if (q == NULL || data == NULL || len == 0)
        return -1;
    if (len > AQ_MAX_CHUNK) {
        LOGW("丢弃超大音频块: %u B", len);
        return -1;
    }
    copy = (uint8_t *)malloc(len);
    if (copy == NULL) {
        LOGE("音频队列拷贝失败: malloc(%u) 失败", len);
        return -1;
    }
    memcpy(copy, data, len);

    pthread_mutex_lock(&q->lock);
    if (q->closed) {
        pthread_mutex_unlock(&q->lock);
        free(copy);
        return -1;
    }
    /* drop-oldest: 保持低延迟，语音场景丢旧块比积压更可接受 */
    while (q->count > 0 &&
           (q->count == q->capacity || q->bytes + len > q->max_bytes))
        drop_oldest_locked(q);
    if (len > q->max_bytes) {
        pthread_mutex_unlock(&q->lock);
        free(copy);
        return -1;
    }
    slot = (q->head + q->count) % q->capacity;
    q->items[slot].data = copy;
    q->items[slot].len = len;
    q->items[slot].pts_ms = pts_ms;
    q->items[slot].flags = flags;
    q->bytes += len;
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

int aq_pop(AudioQueue *q, AudioChunk *chunk, int timeout_ms)
{
    struct timespec deadline;

    if (q == NULL || chunk == NULL)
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
    *chunk = q->items[q->head];
    q->bytes -= chunk->len;
    memset(&q->items[q->head], 0, sizeof(AudioChunk));
    q->head = (q->head + 1) % q->capacity;
    q->count--;
    pthread_mutex_unlock(&q->lock);
    return 0;
}

void aq_close(AudioQueue *q)
{
    if (q == NULL)
        return;
    pthread_mutex_lock(&q->lock);
    q->closed = 1;
    pthread_cond_broadcast(&q->not_empty);
    pthread_mutex_unlock(&q->lock);
}
