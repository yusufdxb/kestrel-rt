/* Host fault-injection tests for kernel/watchdog/supervisor.c and safety/stack/stack.c. */
#include "drivers/wdt/wdt.h"
#include "kernel/kernel_priv.h"
#include "safety/fault/fault.h"
#include "test_util.h"
#include "trace/trace.h"

#include <string.h>

uint32_t k_supervisor_warnings(void);

/* Minimal stubs for WDT, trace, and fault capture consumed by supervisor.c */
kernel_t g_k;
uint32_t g_trace_mask;
static uint32_t s_wdt_starts;
static uint32_t s_wdt_feeds;
static uint32_t s_stall_records;
static uint32_t s_last_stall_mask;
static ktcb_t *s_last_stall_task;
static uint32_t s_degraded_events;
static uint32_t s_wd_warn_events;

wdt_status_t wdt_start(void)
{
    s_wdt_starts++;
    return WDT_OK;
}

void wdt_feed(void)
{
    s_wdt_feeds++;
}

void kfault_record_stall(ktcb_t *t, uint32_t mask)
{
    s_stall_records++;
    s_last_stall_task = t;
    s_last_stall_mask = mask;
}

void trace_emit_slow(uint8_t type, uint8_t id, uint16_t data)
{
    (void)id;
    (void)data;
    if (type == TE_DEGRADED) {
        s_degraded_events++;
    } else if (type == TE_WD_WARNING) {
        s_wd_warn_events++;
    }
}

static void reset_env(void)
{
    memset(&g_k, 0, sizeof(g_k));
    g_trace_mask = (1u << TE_DEGRADED) | (1u << TE_WD_WARNING);
    s_wdt_starts = 0u;
    s_wdt_feeds = 0u;
    s_stall_records = 0u;
    s_last_stall_mask = 0u;
    s_last_stall_task = 0;
    s_degraded_events = 0u;
    s_wd_warn_events = 0u;
}

static void test_supervisor_critical_vs_noncritical(void)
{
    reset_env();
    g_k.ntasks = 4u;
    /* 0: control (critical, 10 ms), 1: safety (critical, 20 ms),
     * 2: comms (noncritical, 500 ms), 3: unmonitored (wd_window = 0) */
    g_k.tcb[0].id = 0u;
    g_k.tcb[0].state = KS_READY;
    g_k.tcb[0].critical = true;
    g_k.tcb[0].wd_window = 480000u; /* 10 ms */
    g_k.tcb[0].last_vote = 1000u;

    g_k.tcb[1].id = 1u;
    g_k.tcb[1].state = KS_READY;
    g_k.tcb[1].critical = true;
    g_k.tcb[1].wd_window = 960000u; /* 20 ms */
    g_k.tcb[1].last_vote = 1000u;

    g_k.tcb[2].id = 2u;
    g_k.tcb[2].state = KS_READY;
    g_k.tcb[2].critical = false;
    g_k.tcb[2].wd_window = 24000000u; /* 500 ms */
    g_k.tcb[2].last_vote = 1000u;

    g_k.tcb[3].id = 3u;
    g_k.tcb[3].state = KS_READY;
    g_k.tcb[3].critical = false;
    g_k.tcb[3].wd_window = 0u;

    k_supervisor_init();
    CHECK(s_wdt_starts == 1u);

    /* Nominal: all votes fresh -> feeds WDT, degraded == 0 */
    k_supervisor_tick(200000u);
    CHECK(s_wdt_feeds == 1u && g_k.degraded == 0u && s_stall_records == 0u);

    /* Noncritical comms stalls past 500 ms while critical tasks keep voting:
     * must set degraded bit (1 << 2) and STILL feed the WDT! */
    uint64_t t_deg = 30000000u;
    g_k.tcb[0].last_vote = t_deg - 10000u;
    g_k.tcb[1].last_vote = t_deg - 10000u;
    k_supervisor_tick(t_deg);
    CHECK(s_wdt_feeds == 2u);
    CHECK(g_k.degraded == (1u << 2u));
    CHECK(s_degraded_events == 1u);
    CHECK(s_stall_records == 0u);

    /* Noncritical comms recovers -> degraded bit clears */
    g_k.tcb[2].last_vote = t_deg + 1000u;
    g_k.tcb[0].last_vote = t_deg + 1000u;
    g_k.tcb[1].last_vote = t_deg + 1000u;
    k_supervisor_tick(t_deg + 2000u);
    CHECK(s_wdt_feeds == 3u && g_k.degraded == 0u && s_degraded_events == 2u);

    /* Guard against now < last_vote (clock anomaly / race): must not false-trip */
    g_k.tcb[0].last_vote = t_deg + 500000u;
    k_supervisor_tick(t_deg + 3000u);
    CHECK(s_wdt_feeds == 4u && s_stall_records == 0u);

    /* Critical task 1 (safety) stalls past 20 ms -> withhold WDT feed, record stall once */
    uint64_t t_stall = t_deg + 2000000u;
    g_k.tcb[0].last_vote = t_stall - 1000u;
    g_k.tcb[1].last_vote = t_stall - 1000000u; /* > 960,000 */
    g_k.tcb[2].last_vote = t_stall - 1000u;
    uint32_t w_before = k_supervisor_warnings();
    k_supervisor_tick(t_stall);
    CHECK(s_wdt_feeds == 4u); /* withheld! */
    CHECK(s_stall_records == 1u);
    CHECK(s_last_stall_mask == (1u << 1u));
    CHECK(s_last_stall_task == &g_k.tcb[1]);
    CHECK(k_supervisor_warnings() == w_before + 1u);
    CHECK(s_wd_warn_events == 1u);

    /* Subsequent ticks stay latched (never resume feeding WDT, never duplicate stall record) */
    g_k.tcb[1].last_vote = t_stall + 100u;
    k_supervisor_tick(t_stall + 200u);
    CHECK(s_wdt_feeds == 4u && s_stall_records == 1u);
}

static void test_supervisor_faulted_critical_task_trips_immediately(void)
{
    reset_env();
    g_k.ntasks = 2u;
    g_k.tcb[0].id = 0u;
    g_k.tcb[0].state = KS_FAULTED;
    g_k.tcb[0].critical = true;
    g_k.tcb[0].wd_window = 480000u;
    g_k.tcb[0].last_vote = 10000u; /* even with fresh vote, KS_FAULTED must trip! */

    g_k.tcb[1].id = 1u;
    g_k.tcb[1].state = KS_FAULTED;
    g_k.tcb[1].critical = false;
    g_k.tcb[1].wd_window = 480000u;
    g_k.tcb[1].last_vote = 10000u;

    k_supervisor_init();
    k_supervisor_tick(10001u);
    CHECK(s_wdt_feeds == 0u);
    CHECK(s_stall_records == 1u && s_last_stall_mask == 1u);
    CHECK(g_k.degraded == (1u << 1u));
}

static void test_stack_guard_canary_and_high_water(void)
{
    static uint32_t stk_buf[256]; /* 1024 bytes */
    kestrel_task_cfg_t cfg;
    memset(&cfg, 0, sizeof(cfg));
    cfg.stack_base = stk_buf;
    cfg.stack_size = sizeof(stk_buf);

    ktcb_t t;
    memset(&t, 0, sizeof(t));
    t.cfg = &cfg;

    kstack_prepare(&t);
    CHECK(kstack_canary_ok(&t));
    CHECK(stk_buf[KSTACK_GUARD_WORDS] == KSTACK_CANARY);
    CHECK(kstack_high_water(&t) == 0u);

    /* Simulate stack usage growing downward from the top (256 words) */
    stk_buf[255] = 0x11111111u;
    CHECK(kstack_high_water(&t) == 4u);
    stk_buf[200] = 0x22222222u;
    CHECK(kstack_high_water(&t) == (256u - 200u) * 4u);

    /* Fill right up to the word immediately above the canary */
    stk_buf[KSTACK_GUARD_WORDS + 1u] = 0x33333333u;
    uint32_t max_usable = (256u - (KSTACK_GUARD_WORDS + 1u)) * 4u;
    CHECK(kstack_high_water(&t) == max_usable);
    CHECK(kstack_canary_ok(&t));

    /* Overflow into canary word: must be caught immediately */
    stk_buf[KSTACK_GUARD_WORDS] ^= 0x01u;
    CHECK(!kstack_canary_ok(&t));
}

int main(void)
{
    test_supervisor_critical_vs_noncritical();
    test_supervisor_faulted_critical_task_trips_immediately();
    test_stack_guard_canary_and_high_water();
    DONE();
    return 0;
}
