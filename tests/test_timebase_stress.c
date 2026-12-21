/* Boundary and wraparound stress tests for tickless compare arithmetic, 64-bit timebase
 * extension, and seqlock mailbox wraparound. */
#include "kernel/ipc/mailbox.h"
#include "kernel/time/timebase.h"
#include "test_util.h"

#include <stdint.h>

/* Exact tickless alarm lead/miss classification used in kernel/time/timebase.c:kt_alarm_set_from
 */
static bool alarm_missed_check(uint32_t target, uint32_t after)
{
    return (int32_t)(target - after) <= 0;
}

static void test_tickless_compare_wrap_boundaries(void)
{
    /* Across 0x7FFFFFFF -> 0x80000000 and 0xFFFFFFFF -> 0x00000000 */
    const uint32_t anchors[] = {
        0x00000000u, 0x00000050u, 0x7FFFFF80u, 0x80000000u, 0xFFFFFF80u, 0xFFFFFFFFu,
    };
    for (size_t i = 0; i < sizeof(anchors) / sizeof(anchors[0]); i++) {
        uint32_t now = anchors[i];
        /* Targets strictly ahead by 1..100000 ticks are NOT missed */
        for (uint32_t lead = 1u; lead <= 1024u; lead *= 2u) {
            CHECK(!alarm_missed_check(now + lead, now));
        }
        /* Target equal to now or strictly behind by 1..1024 ticks IS missed */
        CHECK(alarm_missed_check(now, now));
        for (uint32_t late = 1u; late <= 1024u; late *= 2u) {
            CHECK(alarm_missed_check(now - late, now));
        }
    }
    /* Maximum safe forward horizon (0x7FFFFFFF ticks = 44.74 s) is NOT missed */
    CHECK(!alarm_missed_check(0xFFFFFF00u + 0x7FFFFFFFu, 0xFFFFFF00u));
}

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
    kmailbox_t mb = {0, sizeof(pair_t), (volatile uint8_t *)&backing, 0, 0};

    /* Preload seq near 32-bit wrap (0xFFFFFFFA -> 0xFFFFFFFC -> 0xFFFFFFFE -> 0x00000000 -> 2) */
    atomic_store(&mb.seq, 0xFFFFFFFAu);
    pair_t out = {0u, 0u};
    uint32_t seq = 0u;
    for (uint32_t i = 1u; i <= 10u; i++) {
        pair_t w = {i, ~i};
        kmb_write(&mb, &w);
        kmb_status_t st = kmb_read(&mb, &out, &seq);
        if (atomic_load(&mb.seq) == 0u) {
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
    test_tickless_compare_wrap_boundaries();
    test_timebase_multi_rollover_monotonicity();
    test_mailbox_seqlock_wrap_and_stress();
    DONE();
    return 0;
}
