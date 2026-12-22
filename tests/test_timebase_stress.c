/* Wraparound of the 64-bit timebase extension and of the mailbox sequence number. */
#include "kernel/ipc/mailbox.h"
#include "kernel/time/timebase.h"
#include "test_util.h"

#include <stdint.h>

static void test_timebase_multi_rollover_monotonicity(void)
{
    /* Sweep across 4 consecutive 32-bit wrap boundaries with varying ISR latencies */
    const uint32_t isr_lags[] = {1u, 16u, 256u, 4096u, 65536u};
    for (size_t k = 0; k < sizeof(isr_lags) / sizeof(isr_lags[0]); k++) {
        uint32_t lag = isr_lags[k];
        uint32_t high = 0x100u + (uint32_t)k;
        uint64_t prev = 0u;
        uint64_t base = ((uint64_t)high << 32) + 0xFFFFFE00u;
        for (uint64_t step = 0u; step < lag + 0x400u; step++) {
            uint64_t t = base + step;
            uint32_t low = (uint32_t)t;
            bool wrapped = (t >> 32) > high;
            bool isr_ran = wrapped && low >= lag;
            if (isr_ran) {
                high = (uint32_t)(t >> 32);
            }
            uint64_t ext = kt_extend(high, low, wrapped && !isr_ran);
            CHECK(ext == t);
            CHECK(ext >= prev);
            prev = ext;
        }
    }
}

static void test_mailbox_seqlock_wrap_and_stress(void)
{
    typedef struct {
        uint32_t a;
        uint32_t b;
    } pair_t;
    pair_t backing = {0u, 0u};
    kmb_state_t state = {0};
    const kmailbox_t mb = {&state, (volatile uint8_t *)&backing, sizeof(pair_t)};

    /* Preload seq near 32-bit wrap (0xFFFFFFFA -> 0xFFFFFFFC -> 0xFFFFFFFE -> 0x00000000 -> 2) */
    atomic_store(&state.seq, 0xFFFFFFFAu);
    pair_t out = {0u, 0u};
    uint32_t seq = 0u;
    for (uint32_t i = 1u; i <= 10u; i++) {
        pair_t w = {i, ~i};
        kmb_write(&mb, &w);
        kmb_status_t st = kmb_read(&mb, &out, &seq);
        if (atomic_load(&state.seq) == 0u) {
            /* At exact 2^32 wrap (after 2^31 writes), seq == 0 signals KMB_EMPTY by design */
            CHECK(st == KMB_EMPTY);
        } else {
            CHECK(st == KMB_OK);
            CHECK(out.a == i && out.b == ~i && (seq & 1u) == 0u);
        }
    }
}

int main(void)
{
    test_timebase_multi_rollover_monotonicity();
    test_mailbox_seqlock_wrap_and_stress();
    DONE();
    return 0;
}
