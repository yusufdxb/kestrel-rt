/* Discrete-event run of the REAL scheduler on simulated hardware.
 *
 * Compiled from the firmware sources: kernel/scheduler/sched.c, kernel/ipc/mutex.c,
 * kernel/task/task.c, kernel/time/timebase.c, kernel/watchdog/supervisor.c, safety/stack/stack.c.
 * Simulated here: the 48 MHz counter with compare and overflow interrupts, NVIC/PendSV order, the
 * passage of time inside handlers (fixed costs), and task bodies (scripts of run / lock / unlock /
 * sleep). kernel/syscall.c and context_switch.S are ARM only; do_svc() mirrors the dispatcher.
 *
 * Input (stdin, whitespace separated), repeated until EOF:
 *   ntasks nmutex nirq alarm pendsv svc horizon_us counter_preload
 *   mutex: protocol ceiling
 *   irq:   cost period offset (cycles)
 *   task:  prio period_us deadline_us offset_us nseg, then nseg of: R cycles | L m | U m | S us
 * Output per set: one line per task "max_response misses overruns jobs grid", where grid is the
 * distance of the next release from the ideal grid (0 unless releases drift). */
#include "arch/armv7m/cpu.h"
#include "drivers/icu/icu.h"
#include "drivers/wdt/wdt.h"
#include "kernel/kernel_priv.h"
#include "kernel/time/timebase.h"
#include "safety/fault/fault.h"

#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int32_t k_mutex_lock(ktcb_t *t, uint32_t *frame, kmutex_t *m);
int32_t k_mutex_unlock(ktcb_t *t, kmutex_t *m);

/* ---- simulated hardware ---- */
#define MAX_SEG 32
#define MAX_IRQ 8
typedef struct {
    uint32_t cost;
    uint64_t period, next;
    uint32_t pending;
} dev_t;
typedef struct {
    char op;
    uint32_t arg;
} seg_t;
typedef struct {
    seg_t seg[MAX_SEG];
    uint32_t nseg, pc, left;
    uint32_t frame[8];
} prog_t;

static uint64_t s_now; /* the counter, extended to 64 bits */
static bool s_cmp_pending, s_ovf_pending;
static kestrel_isr_t s_cmp_isr, s_ovf_isr;
static dev_t s_dev[MAX_IRQ];
static uint32_t s_ndev, s_nt, s_nm, s_svc;
static prog_t s_prog[KESTREL_MAX_TASKS];
static kmutex_t s_mtx[8];
static jmp_buf s_started;
static uint32_t s_stacks[KESTREL_MAX_TASKS][256] __attribute__((aligned(1024)));

static host_gpt_t *gpt(void)
{
    return (host_gpt_t *)(uintptr_t)0x40078000u;
}
static void die(const char *m)
{
    fprintf(stderr, "kernel_sim: %s at %llu\n", m, (unsigned long long)s_now);
    exit(3);
}
uint32_t kcycles(void)
{
    return (uint32_t)s_now;
}
void NVIC_SetPendingIRQ(IRQn_Type irq)
{
    if (irq == IRQ_LINE_TIMER_CMP) {
        s_cmp_pending = true;
    }
}
int icu_is_pending(uint32_t line)
{
    return (line == IRQ_LINE_TIMER_OVF) && s_ovf_pending;
}
void icu_route_mode(uint32_t line, uint32_t event, kestrel_isr_t isr, uint32_t prio, uint32_t mode)
{
    (void)event;
    (void)prio;
    (void)mode;
    if (line == IRQ_LINE_TIMER_CMP) {
        s_cmp_isr = isr;
    } else if (line == IRQ_LINE_TIMER_OVF) {
        s_ovf_isr = isr;
    }
}

/* Next absolute time at which the counter equals the compare register (strictly in the future). */
static uint64_t next_compare(void)
{
    uint32_t d = gpt()->GTCCR[0] - (uint32_t)s_now;
    return s_now + (d == 0u ? (1ull << 32) : d);
}
static uint64_t next_hw_event(void)
{
    uint64_t t = next_compare();
    uint64_t wrap = ((s_now >> 32) + 1u) << 32;
    t = wrap < t ? wrap : t;
    for (uint32_t i = 0; i < s_ndev; i++) {
        t = s_dev[i].next < t ? s_dev[i].next : t;
    }
    return t;
}
/* Let time pass, latching every interrupt request that occurs on the way. */
static void advance(uint64_t dt)
{
    uint64_t end = s_now + dt;
    while (s_now < end) {
        uint64_t ev = next_hw_event();
        uint64_t cmp = next_compare();
        s_now = ev < end ? ev : end;
        gpt()->GTCNT = (uint32_t)s_now;
        if (s_now == cmp) {
            s_cmp_pending = true;
        }
        if ((uint32_t)s_now == 0u) {
            s_ovf_pending = true;
        }
        for (uint32_t i = 0; i < s_ndev; i++) {
            if (s_dev[i].next == s_now) {
                s_dev[i].pending++;
                s_dev[i].next += s_dev[i].period;
            }
        }
    }
}

/* ---- firmware functions outside the units under test ---- */
void kfault_record_stall(ktcb_t *t, uint32_t mask)
{
    (void)t;
    (void)mask;
}
void k_task_exit_trap(void)
{
}
wdt_status_t wdt_start(void)
{
    return WDT_OK;
}
void wdt_feed(void)
{
}
void k_start_first(uint32_t *top)
{
    (void)top;
    longjmp(s_started, 1);
}

/* ---- system calls: same kernel operations, same order, as k_svc_dispatch() ---- */
static void do_svc(ktcb_t *t, prog_t *p, char op, uint32_t arg)
{
    uint64_t now = kt_now();
    int32_t rc = KOK;
    switch (op) {
    case 'W':
        k_job_end_locked(t, now);
        k_events_changed(t);
        k_reschedule();
        break;
    case 'S':
        k_block(t, KW_SLEEP);
        t->wake_at = now + kt_us_to_ticks(arg);
        k_events_changed(t);
        k_reschedule();
        break;
    case 'L':
        rc = k_mutex_lock(t, p->frame, &s_mtx[arg]);
        break;
    case 'U':
        rc = k_mutex_unlock(t, &s_mtx[arg]);
        break;
    default:
        die("bad op");
    }
    if (rc != KOK) {
        die("mutex call failed");
    }
    advance(s_svc);
}

static void load_segment(prog_t *p)
{
    p->left = (p->pc < p->nseg && p->seg[p->pc].op == 'R') ? p->seg[p->pc].arg : 0u;
}

static void run_task(void)
{
    ktcb_t *t = g_k.current;
    uint64_t room = next_hw_event() - s_now;
    if (t->id == KIDLE_ID) {
        advance(room);
        return;
    }
    prog_t *p = &s_prog[t->id];
    if (p->left != 0u) {
        uint32_t step = room < p->left ? (uint32_t)room : p->left;
        p->left -= step;
        advance(step);
        return;
    }
    char op = 'W';
    uint32_t arg = 0u;
    if (p->pc < p->nseg) {
        op = p->seg[p->pc].op;
        arg = p->seg[p->pc].arg;
        p->pc++;
    } else {
        p->pc = 0u;
    }
    load_segment(p);
    if (op != 'R') {
        do_svc(t, p, op, arg);
    }
}

static void task_entry(void *arg)
{
    (void)arg;
}

static uint32_t rd(void)
{
    unsigned v;
    if (scanf("%u", &v) != 1) {
        die("bad input");
    }
    return v;
}

static bool run_set(void)
{
    unsigned n;
    if (scanf("%u", &n) != 1) {
        return false;
    }
    s_nt = n;
    s_nm = rd();
    s_ndev = rd();
    uint32_t alarm = rd(), pendsv = rd();
    s_svc = rd();
    uint32_t horizon_us = rd(), preload = rd();
    if (s_nt > KESTREL_MAX_TASKS || s_nm > 8u || s_ndev > MAX_IRQ) {
        die("set too large");
    }
    host_hw_init();
    memset(&g_k, 0, sizeof(g_k));
    memset(s_prog, 0, sizeof(s_prog));
    s_cmp_pending = s_ovf_pending = false;
    for (uint32_t i = 0; i < s_nm; i++) {
        uint8_t proto = (uint8_t)rd();
        uint8_t ceil = (uint8_t)rd();
        s_mtx[i] = (kmutex_t){proto, ceil, 0u, 0u, 0u};
    }
    uint64_t dev_off[MAX_IRQ];
    for (uint32_t i = 0; i < s_ndev; i++) {
        s_dev[i].cost = rd();
        s_dev[i].period = rd();
        dev_off[i] = rd();
        s_dev[i].pending = 0u;
        s_dev[i].next = UINT64_MAX;
    }
    kt_init(k_alarm_isr);
    kt_test_preload(preload, 0u);
    s_now = preload;

    static kestrel_task_cfg_t cfg[KESTREL_MAX_TASKS];
    uint32_t offset[KESTREL_MAX_TASKS];
    for (uint32_t i = 0; i < s_nt; i++) {
        uint8_t prio = (uint8_t)rd();
        uint32_t period = rd(), deadline = rd();
        offset[i] = rd();
        prog_t *p = &s_prog[i];
        p->nseg = rd();
        if (p->nseg > MAX_SEG) {
            die("too many segments");
        }
        for (uint32_t k = 0; k < p->nseg; k++) {
            if (scanf(" %c", &p->seg[k].op) != 1) {
                die("bad segment");
            }
            p->seg[k].arg = rd();
        }
        load_segment(p);
        cfg[i] = (kestrel_task_cfg_t){
            "t", task_entry, 0, period, deadline, prio, 0u, s_stacks[i], sizeof(s_stacks[i]), 0u};
        if (kestrel_task_create(&cfg[i]) != KOK) {
            die("kestrel_task_create rejected the task");
        }
    }
    if (setjmp(s_started) == 0) {
        kestrel_start();
    }
    host_scb.ICSR = SCB_ICSR_PENDSVSET_Msk; /* k_start_first pends the first switch */
    for (uint32_t i = 0; i < s_nt; i++) {
        g_k.tcb[i].next_release += kt_us_to_ticks(offset[i]); /* kernel default: all at t0 */
    }
    k_recompute_alarm(kt_now());
    for (uint32_t i = 0; i < s_ndev; i++) {
        s_dev[i].next = g_k.t0 + dev_off[i];
    }
    uint64_t end = g_k.t0 + kt_us_to_ticks(horizon_us);
    while (s_now < end) {
        uint32_t d = 0u;
        while (d < s_ndev && s_dev[d].pending == 0u) {
            d++;
        }
        if (s_ovf_pending) {
            s_ovf_pending = false;
            s_ovf_isr();
        } else if (s_cmp_pending) {
            s_cmp_pending = false;
            s_cmp_isr();
            advance(alarm);
        } else if (d < s_ndev) {
            s_dev[d].pending--;
            advance(s_dev[d].cost);
        } else if (host_scb.ICSR != 0u) {
            host_scb.ICSR = 0u;
            (void)kestrel_sched_switch(g_k.current->sp);
            advance(pendsv);
        } else {
            run_task();
        }
    }
    for (uint32_t i = 0; i < s_nt; i++) {
        const ktcb_t *t = &g_k.tcb[i];
        uint64_t since = t->next_release - g_k.t0 - kt_us_to_ticks(offset[i]);
        printf("%u %u %u %u %u\n", t->max_response, t->deadline_misses, t->overruns, t->jobs,
               (uint32_t)(since % t->period));
    }
    fflush(stdout);
    return true;
}

int main(void)
{
    while (run_set()) {
    }
    return 0;
}
