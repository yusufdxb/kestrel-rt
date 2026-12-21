/* kernel/time/timebase.c against a counter that moves between register accesses. */
#include "arch/armv7m/cpu.h"
#include "drivers/icu/icu.h"
#include "kernel/time/timebase.h"
#include "test_util.h"

static host_gpt_t *const GPT = (host_gpt_t *)(uintptr_t)0x40078000u;
static uint32_t s_step;     /* counter ticks per register access */
static uint32_t s_cmp_pend; /* compare interrupts pended by software */
static bool s_ovf;          /* overflow latched, interrupt not yet taken */
static bool s_hit;          /* the counter passed the compare value while it was armed */
static kestrel_isr_t s_ovf_isr, s_cmp_isr;
static uint32_t s_alarms;

void NVIC_SetPendingIRQ(IRQn_Type irq)
{
    CHECK(irq == IRQ_LINE_TIMER_CMP);
    s_cmp_pend++;
}
void icu_route_mode(uint32_t line, uint32_t event, kestrel_isr_t isr, uint32_t prio, uint32_t mode)
{
    (void)event;
    (void)mode;
    CHECK(prio == KPRIO_TIMER);
    if (line == IRQ_LINE_TIMER_OVF) {
        s_ovf_isr = isr;
    } else {
        s_cmp_isr = isr;
    }
}
static void tick(void)
{
    for (uint32_t i = 0; i < s_step; i++) {
        GPT->GTCNT++;
        s_ovf |= GPT->GTCNT == 0u;
        s_hit |= GPT->GTCNT == GPT->GTCCR[0];
    }
}
/* Time also passes between reading the counter and reading the overflow latch. */
int icu_is_pending(uint32_t line)
{
    CHECK(line == IRQ_LINE_TIMER_OVF);
    tick();
    return s_ovf;
}
static void on_alarm(void)
{
    s_alarms++;
}
static void start(uint32_t counter, uint32_t high, uint32_t step)
{
    host_hw_init();
    s_step = 0u;
    s_ovf = false;
    kt_init(on_alarm);
    kt_test_preload(counter, high);
    s_step = step;
    hw_read_hook = tick;
}

/* No alarm may be lost: for every lead and every access speed, either the hardware compare still
 * lies ahead when the call returns, or the interrupt was pended by software. */
static void test_no_alarm_is_lost(void)
{
    const uint32_t at[] = {0u, 1000u, 0x7FFFFFC0u, 0xFFFFFF80u, 0xFFFFFFF0u};
    for (uint32_t a = 0; a < sizeof(at) / sizeof(at[0]); a++) {
        for (uint32_t step = 0u; step <= 80u; step += 5u) {
            for (int32_t lead = -200; lead <= 400; lead++) {
                start(at[a], 3u, step);
                uint64_t now = ((uint64_t)3u << 32) | at[a];
                uint64_t when = now + (uint64_t)(int64_t)lead;
                s_cmp_pend = 0u;
                s_hit = false;
                kt_alarm_set_from(when, now);
                if (lead < (int32_t)(2u * KT_TICKS_PER_US)) {
                    CHECK(s_cmp_pend == 1u);
                } else {
                    CHECK(GPT->GTCCR[0] == (uint32_t)when);
                    bool ahead = (int32_t)((uint32_t)when - GPT->GTCNT) > 0;
                    CHECK(ahead || s_cmp_pend == 1u);
                    CHECK(!(ahead && s_cmp_pend != 0u));
                }
            }
        }
    }
}

static void test_far_alarm_is_split(void)
{
    start(500u, 0u, 0u);
    s_cmp_pend = 0u;
    kt_alarm_set_from((5ull << 32) + 500u, 500u);
    CHECK(s_cmp_pend == 0u);
    CHECK(GPT->GTCCR[0] == 500u + 0x7FFFFFFFu); /* wakes early and re-evaluates */
}

/* kt_now() across the wrap, with the overflow interrupt taken any number of reads late. */
static void test_now_across_the_wrap(void)
{
    for (uint32_t step = 1u; step <= 64u; step *= 2u) {
        for (uint32_t isr_delay = 0u; isr_delay < 6u; isr_delay++) {
            start(0xFFFFFE00u, 9u, step);
            uint32_t late = 0u;
            uint64_t prev = 0u;
            for (uint32_t i = 0; i < 1200u / step + 8u; i++) {
                if (s_ovf && late++ >= isr_delay) {
                    s_ovf = false;
                    s_ovf_isr();
                }
                uint32_t before = GPT->GTCNT;
                uint64_t now = kt_now();
                CHECK(now >= prev);
                CHECK((uint32_t)now - before <= 4u * step);
                CHECK((now >> 32) == ((uint32_t)now < 0x80000000u ? 10u : 9u));
                prev = now;
            }
            CHECK((prev >> 32) == 10u);
        }
    }
}

int main(void)
{
    test_no_alarm_is_lost();
    test_far_alarm_is_split();
    test_now_across_the_wrap();
    start(0u, 0u, 0u);
    s_cmp_isr();
    CHECK(s_alarms == 1u);
    DONE();
    return 0;
}
