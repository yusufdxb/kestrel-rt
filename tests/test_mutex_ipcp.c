/* kernel/ipc/mutex.c with the real scheduler primitives of kernel/scheduler/sched.c. */
#include "arch/armv7m/cpu.h"
#include "kernel/kernel_priv.h"
#include "test_util.h"
#include "trace/trace.h"

#include <string.h>

/* Production entry points in kernel/ipc/mutex.c */
int32_t k_mutex_lock(ktcb_t *t, uint32_t *frame, kmutex_t *m);
int32_t k_mutex_unlock(ktcb_t *t, kmutex_t *m);

static uint32_t s_trace_mutex_events;

void trace_emit_slow(uint8_t type, uint8_t id, uint16_t data)
{
    (void)id;
    (void)data;
    if (type == TE_MUTEX) {
        s_trace_mutex_events++;
    }
}

static uint32_t highest_ready_level(void)
{
    return (g_k.ready_levels == 0u) ? 0u : (31u - (uint32_t)__builtin_clz(g_k.ready_levels));
}

static void init_task(uint8_t id, uint8_t prio)
{
    ktcb_t *t = &g_k.tcb[id];
    memset(t, 0, sizeof(*t));
    t->id = id;
    t->base_level = (uint8_t)(2u * prio);
    t->level = t->base_level;
    g_k.level_owner[t->level] = t;
    k_make_ready(t);
}

static void reset_kernel(void)
{
    host_hw_init();
    memset(&g_k, 0, sizeof(g_k));
    g_k.started = true;
    g_k.current = &g_k.tcb[KIDLE_ID];
    g_trace_mask = 1u << TE_MUTEX;
    s_trace_mutex_events = 0u;
}

static void test_ipcp_ceiling_elevation_and_nesting(void)
{
    reset_kernel();
    /* H (prio 7, lvl 14), M (prio 5, lvl 10), L (prio 2, lvl 4) */
    init_task(0u, 7u);
    init_task(1u, 5u);
    init_task(2u, 2u);
    ktcb_t *t_h = &g_k.tcb[0];
    ktcb_t *t_m = &g_k.tcb[1];
    ktcb_t *t_l = &g_k.tcb[2];

    kmutex_t m1 = {KMUTEX_CEILING, 5u, 0u, 0u, 0u};
    kmutex_t m2 = {KMUTEX_CEILING, 7u, 0u, 0u, 0u};
    uint32_t frame[8] = {0};

    /* H outranks m1's ceiling (7 > 5): must fail with KE_PERM and increment contentions */
    CHECK(k_mutex_lock(t_h, frame, &m1) == KE_PERM);
    CHECK(m1.owner == 0u && m1.contentions == 1u);

    /* L locks m1 (ceiling 5 -> level 11): L now strictly outranks M (level 10) */
    CHECK(k_mutex_lock(t_l, frame, &m1) == KOK);
    CHECK(m1.owner == 3u && t_l->level == 11u && t_l->ceil_depth == 1u);
    CHECK(g_k.level_owner[11] == t_l);
    CHECK((g_k.ready_levels & (1u << 11u)) != 0u);
    CHECK((g_k.ready_levels & (1u << 4u)) == 0u);

    /* While L holds m1, another task attempting to lock m1 fails with KE_PERM */
    CHECK(k_mutex_lock(t_m, frame, &m1) == KE_PERM);
    /* Non-owner unlock fails with KE_PERM */
    CHECK(k_mutex_unlock(t_m, &m1) == KE_PERM);

    /* L nests m2 (ceiling 7 -> level 15): L now outranks H (level 14) */
    CHECK(k_mutex_lock(t_l, frame, &m2) == KOK);
    CHECK(t_l->level == 15u && t_l->ceil_depth == 2u);
    CHECK(highest_ready_level() == 15u);
    CHECK(g_k.level_owner[15] == t_l);

    /* Nested unlock m2 restores level 11; unlock m1 restores base level 4 */
    CHECK(k_mutex_unlock(t_l, &m2) == KOK);
    CHECK(m2.owner == 0u && t_l->level == 11u && t_l->ceil_depth == 1u);
    CHECK(g_k.level_owner[15] == 0);
    CHECK(k_mutex_unlock(t_l, &m1) == KOK);
    CHECK(m1.owner == 0u && t_l->level == 4u && t_l->ceil_depth == 0u);
    CHECK(g_k.level_owner[11] == 0);
    CHECK(highest_ready_level() == 14u);

    /* Nesting depth limit (ceil_depth == 4): 5th ceiling lock must be rejected */
    kmutex_t ms[5] = {
        {KMUTEX_CEILING, 3u, 0u, 0u, 0u}, {KMUTEX_CEILING, 4u, 0u, 0u, 0u},
        {KMUTEX_CEILING, 5u, 0u, 0u, 0u}, {KMUTEX_CEILING, 6u, 0u, 0u, 0u},
        {KMUTEX_CEILING, 7u, 0u, 0u, 0u},
    };
    for (uint32_t i = 0u; i < 4u; i++) {
        CHECK(k_mutex_lock(t_l, frame, &ms[i]) == KOK);
    }
    CHECK(t_l->ceil_depth == 4u && t_l->level == 13u);
    CHECK(k_mutex_lock(t_l, frame, &ms[4]) == KE_PERM);
    for (int i = 3; i >= 0; i--) {
        CHECK(k_mutex_unlock(t_l, &ms[i]) == KOK);
    }
    CHECK(t_l->ceil_depth == 0u && t_l->level == t_l->base_level);
    CHECK(s_trace_mutex_events > 0u);
}

static void test_plain_mutex_priority_handoff_and_inversion(void)
{
    reset_kernel();
    init_task(0u, 7u); /* H */
    init_task(1u, 5u); /* M */
    init_task(2u, 4u); /* M2 */
    init_task(3u, 2u); /* L */
    ktcb_t *t_h = &g_k.tcb[0];
    ktcb_t *t_m = &g_k.tcb[1];
    ktcb_t *t_m2 = &g_k.tcb[2];
    ktcb_t *t_l = &g_k.tcb[3];

    kmutex_t m = {KMUTEX_PLAIN, 0u, 0u, 0u, 0u};
    uint32_t f_h[8] = {99u}, f_m2[8] = {99u}, f_l[8] = {99u};

    CHECK(k_mutex_lock(t_l, f_l, &m) == KOK);
    /* Non-recursive: locking again returns KE_STATE */
    CHECK(k_mutex_lock(t_l, f_l, &m) == KE_STATE);

    /* Both M2 (prio 4) and H (prio 7) block on m; M (prio 5) stays READY (inversion!) */
    CHECK(k_mutex_lock(t_m2, f_m2, &m) == KOK);
    CHECK(t_m2->state == KS_BLOCKED && t_m2->wait == KW_MUTEX);
    CHECK(k_mutex_lock(t_h, f_h, &m) == KOK);
    CHECK(t_h->state == KS_BLOCKED && t_h->wait == KW_MUTEX);
    CHECK(m.contentions == 2u);
    /* While L holds plain mutex, M (prio 5, lvl 10) is highest ready -> priority inversion */
    CHECK(highest_ready_level() == 10u && g_k.level_owner[10] == t_m);

    /* Unlock hands off to highest-priority waiter (H, not M2), writing KOK to stacked r0 */
    CHECK(k_mutex_unlock(t_l, &m) == KOK);
    CHECK(m.owner == 1u && t_h->state == KS_READY && f_h[0] == (uint32_t)KOK);
    CHECK(t_m2->state == KS_BLOCKED);

    /* H unlocks -> M2 gets ownership */
    CHECK(k_mutex_unlock(t_h, &m) == KOK);
    CHECK(m.owner == 3u && t_m2->state == KS_READY && f_m2[0] == (uint32_t)KOK);

    /* M2 unlocks -> free */
    CHECK(k_mutex_unlock(t_m2, &m) == KOK);
    CHECK(m.owner == 0u);
    CHECK(k_mutex_unlock(t_m2, &m) == KE_PERM);
}

/* Waiters of another mutex are not candidates, however high their priority. */
static void test_plain_handoff_ignores_other_mutexes(void)
{
    reset_kernel();
    init_task(0u, 7u);
    init_task(1u, 4u);
    init_task(2u, 2u);
    ktcb_t *hi = &g_k.tcb[0], *mid = &g_k.tcb[1], *lo = &g_k.tcb[2];
    kmutex_t a = {KMUTEX_PLAIN, 0u, 0u, 0u, 0u}, b = {KMUTEX_PLAIN, 0u, 0u, 0u, 0u};
    uint32_t f_hi[8] = {99u}, f_mid[8] = {99u}, f_lo[8] = {99u};
    CHECK(k_mutex_lock(lo, f_lo, &a) == KOK);
    CHECK(k_mutex_lock(lo, f_lo, &b) == KOK);
    CHECK(k_mutex_lock(hi, f_hi, &b) == KOK);
    CHECK(k_mutex_lock(mid, f_mid, &a) == KOK);
    CHECK(k_mutex_unlock(lo, &a) == KOK);
    CHECK(a.owner == 2u && mid->state == KS_READY);
    CHECK(hi->state == KS_BLOCKED && f_hi[0] == 99u && b.owner == 3u);
    CHECK(k_mutex_unlock(lo, &b) == KOK);
    CHECK(b.owner == 1u && hi->state == KS_READY);
    CHECK(k_mutex_unlock(mid, &a) == KOK);
    CHECK(a.owner == 0u); /* nobody waits for a: free, although others exist */
}

static void test_randomized_contention_stress(void)
{
    reset_kernel();
    for (uint8_t i = 0u; i < 6u; i++) {
        init_task(i, (uint8_t)(i + 1u)); /* prios 1..6 */
    }
    kmutex_t m_plain = {KMUTEX_PLAIN, 0u, 0u, 0u, 0u};
    uint32_t frames[6][8];
    memset(frames, 0, sizeof(frames));
    unsigned seed = 0x12345678u;

    for (uint32_t step = 0u; step < 10000u; step++) {
        uint8_t tid = (uint8_t)(xs32(&seed) % 6u);
        ktcb_t *t = &g_k.tcb[tid];
        if (t->state == KS_READY) {
            if (m_plain.owner == tid + 1u) {
                CHECK(k_mutex_unlock(t, &m_plain) == KOK);
            } else {
                int32_t rc = k_mutex_lock(t, frames[tid], &m_plain);
                CHECK(rc == KOK);
            }
        }
        /* Invariant: every READY task has its level bit set, every BLOCKED task cleared */
        for (uint8_t i = 0u; i < 6u; i++) {
            ktcb_t *u = &g_k.tcb[i];
            bool bit = (g_k.ready_levels & (1u << u->level)) != 0u;
            CHECK(bit == (u->state == KS_READY));
        }
    }
    /* Drain owner chain cleanly */
    while (m_plain.owner != 0u) {
        ktcb_t *owner = &g_k.tcb[m_plain.owner - 1u];
        CHECK(owner->state == KS_READY);
        CHECK(k_mutex_unlock(owner, &m_plain) == KOK);
    }
    for (uint8_t i = 0u; i < 6u; i++) {
        CHECK(g_k.tcb[i].state == KS_READY);
    }
}

static bool pendsv_taken(void)
{
    bool p = (host_scb.ICSR & SCB_ICSR_PENDSVSET_Msk) != 0u;
    host_scb.ICSR = 0u;
    return p;
}

/* A task that became ready while the ceiling was held must run as soon as it is released. */
static void test_unlock_requests_the_switch(void)
{
    reset_kernel();
    init_task(0u, 6u);
    init_task(1u, 2u);
    ktcb_t *hi = &g_k.tcb[0], *lo = &g_k.tcb[1];
    kmutex_t m = {KMUTEX_CEILING, 6u, 0u, 0u, 0u};
    uint32_t frame[8] = {0};
    k_block(hi, KW_SLEEP);
    g_k.current = lo;
    CHECK(k_mutex_lock(lo, frame, &m) == KOK);
    CHECK(!pendsv_taken());
    k_wake(hi, 0u);
    k_reschedule();
    CHECK(!pendsv_taken()); /* held at level 13, above the woken task's 12 */
    CHECK(k_mutex_unlock(lo, &m) == KOK);
    CHECK(pendsv_taken());
    CHECK(highest_ready_level() == 12u);
}

/* Random nested ceiling locking by the highest ready task, with random wake-ups. */
static void test_randomized_ceiling_stress(void)
{
    reset_kernel();
    for (uint8_t i = 0u; i < 6u; i++) {
        init_task(i, (uint8_t)(i + 1u));
    }
    kmutex_t ms[3] = {{KMUTEX_CEILING, 3u, 0u, 0u, 0u},
                      {KMUTEX_CEILING, 5u, 0u, 0u, 0u},
                      {KMUTEX_CEILING, 6u, 0u, 0u, 0u}};
    kmutex_t *held[6][4];
    uint32_t depth[6] = {0};
    uint32_t frame[8] = {0};
    unsigned seed = 0x9E3779B9u;
    uint32_t locks = 0u;
    for (uint32_t step = 0u; step < 20000u; step++) {
        if (g_k.ready_levels == 0u || (xs32(&seed) & 3u) == 0u) {
            ktcb_t *w = &g_k.tcb[xs32(&seed) % 6u];
            if (w->state == KS_BLOCKED) {
                k_wake(w, 0u);
            }
            continue;
        }
        ktcb_t *t = g_k.level_owner[highest_ready_level()];
        CHECK(t != 0 && t->state == KS_READY);
        uint32_t id = t->id;
        uint32_t pick = xs32(&seed) % 4u;
        if (pick < 3u && depth[id] < 4u && t->base_level / 2u <= ms[pick].ceiling) {
            bool own = ms[pick].owner == id + 1u;
            /* the ceiling property: whoever runs never finds a mutex held by another task */
            CHECK(own || ms[pick].owner == 0u);
            int32_t rc = k_mutex_lock(t, frame, &ms[pick]);
            CHECK(rc == (own ? KE_PERM : KOK));
            if (!own) {
                held[id][depth[id]++] = &ms[pick];
                locks++;
            }
        } else if (depth[id] != 0u) {
            CHECK(k_mutex_unlock(t, held[id][--depth[id]]) == KOK);
        } else {
            k_block(t, KW_SLEEP);
        }
        for (uint32_t i = 0u; i < 6u; i++) {
            const ktcb_t *u = &g_k.tcb[i];
            uint32_t want = u->base_level;
            for (uint32_t d = 0u; d < depth[i]; d++) {
                uint32_t lvl = 2u * held[i][d]->ceiling + 1u;
                want = lvl > want ? lvl : want;
            }
            CHECK(u->level == want && g_k.level_owner[want] == u);
        }
    }
    CHECK(locks > 1000u);
}

int main(void)
{
    test_unlock_requests_the_switch();
    test_randomized_ceiling_stress();
    test_ipcp_ceiling_elevation_and_nesting();
    test_plain_mutex_priority_handoff_and_inversion();
    test_plain_handoff_ignores_other_mutexes();
    test_randomized_contention_stress();
    DONE();
    return 0;
}
