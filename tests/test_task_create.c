/* Rules the schedulability analysis relies on: creation-time checks in kernel/task/task.c and the
 * skip-on-overrun release policy in kernel/scheduler/sched.c. */
#include "arch/armv7m/cpu.h"
#include "drivers/wdt/wdt.h"
#include "kernel/kernel_priv.h"
#include "test_util.h"

#include <string.h>

static uint32_t s_stack[2][256] __attribute__((aligned(1024)));

wdt_status_t wdt_start(void)
{
    return WDT_OK;
}
void wdt_feed(void)
{
}
void kfault_record_stall(ktcb_t *t, uint32_t mask)
{
    (void)t;
    (void)mask;
}
void k_task_exit_trap(void)
{
}
void k_start_first(uint32_t *top)
{
    (void)top;
    abort();
}
static void entry(void *arg)
{
    (void)arg;
}

static kestrel_task_cfg_t good(uint32_t n, uint8_t prio)
{
    return (kestrel_task_cfg_t){
        "t", entry, 0, 1000u, 1000u, prio, 0u, s_stack[n], sizeof(s_stack[n]), 0u};
}

int main(void)
{
    host_hw_init();
    memset(&g_k, 0, sizeof(g_k));
    kestrel_task_cfg_t a = good(0u, 3u), b = good(1u, 3u);

    a.deadline_us = 1001u; /* D > T */
    CHECK(kestrel_task_create(&a) == KE_INVAL);
    a.deadline_us = 0u; /* periodic without a deadline */
    CHECK(kestrel_task_create(&a) == KE_INVAL);
    a.deadline_us = 1000u;
    a.flags = KTASK_CRITICAL; /* critical without a health window */
    CHECK(kestrel_task_create(&a) == KE_INVAL);
    a.flags = 0u;
    a.priority = 0u; /* reserved for idle */
    CHECK(kestrel_task_create(&a) == KE_INVAL);
    a.priority = KESTREL_MAX_PRIO + 1u;
    CHECK(kestrel_task_create(&a) == KE_INVAL);
    a.priority = 3u;
    CHECK(g_k.ntasks == 0u);
    CHECK(kestrel_task_create(&a) == KOK);
    CHECK(kestrel_task_create(&b) == KE_INVAL); /* equal priority: no round robin */
    b.priority = 4u;
    b.stack_size = 768u; /* not a power of two */
    CHECK(kestrel_task_create(&b) == KE_INVAL);
    b.stack_size = sizeof(s_stack[1]);
    b.deadline_us = 1u;
    CHECK(kestrel_task_create(&b) == KOK);
    CHECK(g_k.ntasks == 2u && g_k.level_owner[8] == &g_k.tcb[1]);

    /* A release that finds the previous job active is skipped, never queued, on the same grid. */
    ktcb_t *t = &g_k.tcb[0];
    const uint64_t T = 48000u;
    t->next_release = T;
    k_release_locked(t, T + 5u);
    CHECK(t->releases == 1u && t->job_active && t->next_release == 2u * T);
    k_release_locked(t, 2u * T + 7u);
    CHECK(t->releases == 1u && t->overruns == 1u && t->next_release == 3u * T);
    k_release_locked(t, 5u * T + 9u); /* three grid points passed: 3T, 4T, 5T */
    CHECK(t->releases == 1u && t->overruns == 4u && t->next_release == 6u * T);
    /* A release seen more than a period late still lands on the grid afterwards. */
    t->job_active = false;
    k_release_locked(t, 8u * T + 1u);
    CHECK(t->releases == 2u && t->release_ideal == 6u * T && t->next_release == 9u * T);
    DONE();
    return 0;
}
