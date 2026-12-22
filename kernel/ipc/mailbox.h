/* Latest-value mailbox (single writer, any number of readers) using a sequence lock.
 *
 * The writer never blocks and never fails: a new value always replaces the old one (this is the
 * declared policy for state-like channels such as "latest sensor estimate"). Readers get either a
 * consistent snapshot or KMB_BUSY after a bounded number of retries (bounded WCET for readers).
 * Portable; host-tested.
 */
#ifndef KESTREL_MAILBOX_H
#define KESTREL_MAILBOX_H

#include <stdatomic.h>
#include <stdint.h>

#define KMB_MAX_RETRIES 4u

typedef enum { KMB_OK = 0, KMB_EMPTY = 1, KMB_BUSY = 2 } kmb_status_t;

/* The part that changes, in memory shared by the users. */
typedef struct {
    _Atomic uint32_t seq; /* odd while a write is in progress; 0 = never written */
    _Atomic uint32_t read_retries;
    _Atomic uint32_t read_busy;
} kmb_state_t;

/* Where to copy and how much. Declared const, so it lies in flash and no task can redirect or
 * lengthen another task's copy. A task can still falsify the state and the data. */
typedef struct {
    kmb_state_t *state;
    volatile uint8_t *data;
    uint32_t size;
} kmailbox_t;

#define KMAILBOX_DEFINE(name, type) KMAILBOX_DEFINE_IN(, name, type)
/* `where` places the shared part, for example KESTREL_SHARED. */
#define KMAILBOX_DEFINE_IN(where, name, type)                                                      \
    where static type name##_data;                                                                 \
    where static kmb_state_t name##_state;                                                         \
    static const kmailbox_t name = {&name##_state, (volatile uint8_t *)&name##_data, sizeof(type)}

static inline void kmb_write(const kmailbox_t *mb, const void *value)
{
    const uint8_t *src = value;
    uint32_t s = atomic_load_explicit(&mb->state->seq, memory_order_relaxed);
    atomic_store_explicit(&mb->state->seq, s + 1u, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);
    for (uint32_t i = 0; i < mb->size; i++) {
        mb->data[i] = src[i];
    }
    atomic_store_explicit(&mb->state->seq, s + 2u, memory_order_release);
}

/* Returns the sequence number of the snapshot in *seq_out (even, increases by 2 per write). */
static inline kmb_status_t kmb_read(const kmailbox_t *mb, void *out, uint32_t *seq_out)
{
    uint8_t *dst = out;
    for (uint32_t attempt = 0; attempt < KMB_MAX_RETRIES; attempt++) {
        uint32_t s1 = atomic_load_explicit(&mb->state->seq, memory_order_acquire);
        if (s1 == 0u) {
            return KMB_EMPTY;
        }
        if ((s1 & 1u) == 0u) {
            for (uint32_t i = 0; i < mb->size; i++) {
                dst[i] = mb->data[i];
            }
            atomic_thread_fence(memory_order_acquire);
            uint32_t s2 = atomic_load_explicit(&mb->state->seq, memory_order_relaxed);
            if (s1 == s2) {
                if (seq_out != 0) {
                    *seq_out = s1;
                }
                return KMB_OK;
            }
        }
        atomic_fetch_add_explicit(&mb->state->read_retries, 1u, memory_order_relaxed);
    }
    atomic_fetch_add_explicit(&mb->state->read_busy, 1u, memory_order_relaxed);
    return KMB_BUSY;
}

#endif
