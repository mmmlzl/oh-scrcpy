/*
 * Bounded audio chunk queue (drop-oldest) shared between the
 * AVScreenCapture data callback (producer, capture thread) and the
 * audio sender thread (consumer).
 */
#ifndef OHSCRCPY_AUDIO_QUEUE_H
#define OHSCRCPY_AUDIO_QUEUE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    uint8_t *data;   /* owned, free() by consumer */
    uint32_t len;
    uint64_t pts_ms;
    uint32_t flags;  /* 1 = microphone source (debug aid) */
} AudioChunk;

typedef struct AudioQueue AudioQueue;

/* capacity/chunks and max_bytes bound latency; zero picks defaults
 * (32 chunks / 256 KB). */
AudioQueue *aq_create(size_t capacity, size_t max_bytes);
void aq_destroy(AudioQueue *q);

/* Copies data into the queue. 0 on success, -1 when the queue is
 * closed or the chunk is too large. */
int aq_push(AudioQueue *q, const uint8_t *data, uint32_t len,
            uint64_t pts_ms, uint32_t flags);

/* 0 = chunk popped (caller frees chunk->data), -1 = timeout,
 * -2 = closed and empty. */
int aq_pop(AudioQueue *q, AudioChunk *chunk, int timeout_ms);
void aq_close(AudioQueue *q);

#ifdef __cplusplus
}
#endif

#endif /* OHSCRCPY_AUDIO_QUEUE_H */
