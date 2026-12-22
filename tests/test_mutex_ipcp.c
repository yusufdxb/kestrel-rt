/* kernel/ipc/mutex.c with the real scheduler primitives of kernel/scheduler/sched.c. */
#include "arch/armv7m/cpu.h"
#include "kernel/kernel_priv.h"
#include "test_util.h"
#include "trace/trace.h"

#include <string.h>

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

static kmutex_id_t create(uint32_t protocol, uint32_t users)
{
    g_k.started = false;
    kmutex_id_t id = kestrel_mutex_create(protocol, users);
    g_k.started = true;
    CHECK(id != 0u);
    return id;
}
/* every priority from 1 to `ceiling` */
static kmutex_id_t ceiling_mutex(uint32_t ceiling)
{
    return create(KMUTEX_CEILING, (2u << ceiling) - 2u);
}
static uint8_t owner(kmutex_id_t id)
{
    return g_k.mtx[id - 1u].owner;
}

static void test_create_and_handles(void)
{
    reset_kernel();
    init_task(0u, 3u);
    ktcb_t *t = &g_k.tcb[0];
    uint32_t frame[8] = {0};
    CHECK(kestrel_mutex_create(KMUTEX_CEILING, KMUTEX_USER(3u)) == 0u); /* scheduler running */
    g_k.started = false;
    CHECK(kestrel_mutex_create(2u, KMUTEX_USER(3u)) == 0u);
    CHECK(kestrel_mutex_create(KMUTEX_CEILING, 0u) == 0u);
    CHECK(kestrel_mutex_create(KMUTEX_CEILING, KMUTEX_USER(0u)) == 0u);
    CHECK(kestrel_mutex_create(KMUTEX_CEILING, KMUTEX_USER(KESTREL_MAX_PRIO + 1u)) == 0u);
    for (uint32_t i = 1u; i <= KESTREL_MAX_MUTEXES; i++) {
        CHECK(k_mutex_lock(t, frame, i, false) == KE_INVAL); /* not created yet */
        CHECK(kestrel_mutex_create(KMUTEX_CEILING, KMUTEX_USER(i < 7u ? i : 7u)) == i);
        CHECK(g_k.mtx[i - 1u].ceiling == (i < 7u ? i : 7u));
    }
    CHECK(kestrel_mutex_create(KMUTEX_CEILING, KMUTEX_USER(3u)) == 0u); /* full */
    const uint32_t bad[] = {0u, KESTREL_MAX_MUTEXES + 1u, 256u, 257u, 0x20006000u, 0xFFFFFFFFu};
    for (uint32_t i = 0; i < sizeof(bad) / sizeof(bad[0]); i++) {
        CHECK(k_mutex_lock(t, frame, bad[i], false) == KE_INVAL);
        CHECK(k_mutex_unlock(t, bad[i]) == KE_INVAL);
        CHECK(kestrel_mutex_contentions(bad[i]) == 0u);
    }
    for (uint32_t i = 1u; i <= KESTREL_MAX_MUTEXES; i++) { /* declared for another priority */
        CHECK(k_mutex_lock(t, frame, i, false) == (i == 3u ? KOK : KE_PERM));
    }
    CHECK(t->level == 7u && k_mutex_lock(t, frame, 3u, false) == KE_STATE);
    CHECK(k_mutex_unlock(t, 3u) == KOK && t->level == 6u);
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

    kmutex_id_t m1 = ceiling_mutex(5u);
    kmutex_id_t m2 = ceiling_mutex(7u);
    uint32_t frame[8] = {0};

    /* H is not a declared user of m1, whose ceiling is 5 */
    CHECK(k_mutex_lock(t_h, frame, m1, false) == KE_PERM);
    CHECK(owner(m1) == 0u);

    /* L locks m1 (ceiling 5 -> level 11): L now strictly outranks M (level 10) */
    CHECK(k_mutex_lock(t_l, frame, m1, false) == KOK);
    CHECK(owner(m1) == 3u && t_l->level == 11u && t_l->ceil_depth == 1u);
    CHECK(g_k.level_owner[11] == t_l);
    CHECK((g_k.ready_levels & (1u << 11u)) != 0u);
    CHECK((g_k.ready_levels & (1u << 4u)) == 0u);

    /* M cannot run now, but if L blocked while holding m1 its attempt would be refused */
    CHECK(k_mutex_lock(t_m, frame, m1, false) == KE_BUSY && kestrel_mutex_contentions(m1) == 1u);
    /* Non-owner unlock fails with KE_PERM */
    CHECK(k_mutex_unlock(t_m, m1) == KE_PERM);

    /* L nests m2 (ceiling 7 -> level 15): L now outranks H (level 14) */
    CHECK(k_mutex_lock(t_l, frame, m2, false) == KOK);
    CHECK(t_l->level == 15u && t_l->ceil_depth == 2u);
    CHECK(highest_ready_level() == 15u);
    CHECK(g_k.level_owner[15] == t_l);

    /* Only in reverse order: the saved levels are a stack */
    CHECK(k_mutex_unlock(t_l, m1) == KE_STATE && t_l->level == 15u);
    /* Nested unlock m2 restores level 11; unlock m1 restores base level 4 */
    CHECK(k_mutex_unlock(t_l, m2) == KOK);
    CHECK(owner(m2) == 0u && t_l->level == 11u && t_l->ceil_depth == 1u);
    CHECK(g_k.level_owner[15] == 0);
    CHECK(k_mutex_unlock(t_l, m1) == KOK);
    CHECK(owner(m1) == 0u && t_l->level == 4u && t_l->ceil_depth == 0u);
    CHECK(g_k.level_owner[11] == 0);
    CHECK(highest_ready_level() == 14u);

    /* Nesting depth limit (ceil_depth == 4): 5th ceiling lock must be rejected */
    kmutex_id_t ms[5] = {ceiling_mutex(3u), ceiling_mutex(4u), ceiling_mutex(5u), ceiling_mutex(6u),
                         ceiling_mutex(7u)};
    for (uint32_t i = 0u; i < 4u; i++) {
        CHECK(k_mutex_lock(t_l, frame, ms[i], false) == KOK);
    }
    CHECK(t_l->ceil_depth == 4u && t_l->level == 13u);
    CHECK(k_mutex_lock(t_l, frame, ms[4], false) == KE_STATE);
    for (int i = 3; i >= 0; i--) {
        CHECK(k_mutex_unlock(t_l, ms[i]) == KOK);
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

    kmutex_id_t m = create(KMUTEX_PLAIN, 0xFEu);
    uint32_t f_h[8] = {99u}, f_m2[8] = {99u}, f_l[8] = {99u};

    CHECK(k_mutex_lock(t_l, f_l, m, false) == KOK);
    /* Non-recursive: locking again returns KE_STATE */
    CHECK(k_mutex_lock(t_l, f_l, m, false) == KE_STATE);

    /* Both M2 (prio 4) and H (prio 7) block on m; M (prio 5) stays READY (inversion!) */
    CHECK(k_mutex_lock(t_m2, f_m2, m, false) == KOK);
    CHECK(t_m2->state == KS_BLOCKED && t_m2->wait == KW_MUTEX);
    CHECK(k_mutex_lock(t_h, f_h, m, false) == KOK);
    CHECK(t_h->state == KS_BLOCKED && t_h->wait == KW_MUTEX);
    CHECK(kestrel_mutex_contentions(m) == 2u);
    /* While L holds plain mutex, M (prio 5, lvl 10) is highest ready -> priority inversion */
    CHECK(highest_ready_level() == 10u && g_k.level_owner[10] == t_m);

    /* Unlock hands off to highest-priority waiter (H, not M2), writing KOK to stacked r0 */
    CHECK(k_mutex_unlock(t_l, m) == KOK);
    CHECK(owner(m) == 1u && t_h->state == KS_READY && f_h[0] == (uint32_t)KOK);
    CHECK(t_m2->state == KS_BLOCKED);

    /* H unlocks -> M2 gets ownership */
    CHECK(k_mutex_unlock(t_h, m) == KOK);
    CHECK(owner(m) == 3u && t_m2->state == KS_READY && f_m2[0] == (uint32_t)KOK);

    /* M2 unlocks -> free */
    CHECK(k_mutex_unlock(t_m2, m) == KOK);
    CHECK(owner(m) == 0u);
    CHECK(k_mutex_unlock(t_m2, m) == KE_PERM);
}

/* Waiters of another mutex are not candidates, however high their priority. */
static void test_plain_handoff_ignores_other_mutexes(void)
{
    reset_kernel();
    init_task(0u, 7u);
    init_task(1u, 4u);
    init_task(2u, 2u);
    ktcb_t *hi = &g_k.tcb[0], *mid = &g_k.tcb[1], *lo = &g_k.tcb[2];
    kmutex_id_t a = create(KMUTEX_PLAIN, 0xFEu), b = create(KMUTEX_PLAIN, 0xFEu);
    uint32_t f_hi[8] = {99u}, f_mid[8] = {99u}, f_lo[8] = {99u};
    CHECK(k_mutex_lock(lo, f_lo, a, false) == KOK);
    CHECK(k_mutex_lock(lo, f_lo, b, false) == KOK);
    CHECK(k_mutex_lock(hi, f_hi, b, false) == KOK);
    CHECK(k_mutex_lock(mid, f_mid, a, false) == KOK);
    CHECK(k_mutex_unlock(lo, a) == KOK);
    CHECK(owner(a) == 2u && mid->state == KS_READY);
    CHECK(hi->state == KS_BLOCKED && f_hi[0] == 99u && owner(b) == 3u);
    CHECK(k_mutex_unlock(lo, b) == KOK);
    CHECK(owner(b) == 1u && hi->state == KS_READY);
    CHECK(k_mutex_unlock(mid, a) == KOK);
    CHECK(owner(a) == 0u); /* nobody waits for a: free, although others exist */
}

static void test_randomized_contention_stress(void)
{
    reset_kernel();
    for (uint8_t i = 0u; i < 6u; i++) {
        init_task(i, (uint8_t)(i + 1u)); /* prios 1..6 */
    }
    kmutex_id_t m_plain = create(KMUTEX_PLAIN, 0xFEu);
    uint32_t frames[6][8];
    memset(frames, 0, sizeof(frames));
    unsigned seed = 0x12345678u;

    for (uint32_t step = 0u; step < 10000u; step++) {
        uint8_t tid = (uint8_t)(xs32(&seed) % 6u);
        ktcb_t *t = &g_k.tcb[tid];
        if (t->state == KS_READY) {
            if (owner(m_plain) == tid + 1u) {
                CHECK(k_mutex_unlock(t, m_plain) == KOK);
            } else {
                int32_t rc = k_mutex_lock(t, frames[tid], m_plain, false);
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
    while (owner(m_plain) != 0u) {
        ktcb_t *holder = &g_k.tcb[owner(m_plain) - 1u];
        CHECK(holder->state == KS_READY);
        CHECK(k_mutex_unlock(holder, m_plain) == KOK);
    }
    for (uint8_t i = 0u; i < 6u; i++) {
        CHECK(g_k.tcb[i].state == KS_READY);
    }
}

/* A holder that faults: its raised level is freed and its waiters wake up empty-handed. Nobody gets
 * the mutex by an ordinary lock until a user has recovered it and declared the data repaired. */
static void test_faulted_holder(void)
{
    reset_kernel();
    init_task(0u, 6u);
    init_task(1u, 2u);
    ktcb_t *hi = &g_k.tcb[0], *lo = &g_k.tcb[1];
    uint32_t f_hi[8] = {99u}, frame[8] = {0};
    kmutex_id_t a = ceiling_mutex(6u), same = ceiling_mutex(6u);
    kmutex_id_t p = create(KMUTEX_PLAIN, 0xFEu);
    CHECK(k_mutex_lock(lo, frame, p, false) == KOK);
    CHECK(k_mutex_lock(hi, f_hi, p, false) == KOK && hi->state == KS_BLOCKED);
    CHECK(k_mutex_lock(lo, frame, a, false) == KOK && lo->level == 13u);
    CHECK(k_mutex_lock(hi, f_hi, same, true) == KE_STATE); /* not abandoned */
    init_task(2u, 1u); /* waits for a mutex that is not the dead task's */
    init_task(3u, 3u);
    kmutex_id_t other = create(KMUTEX_PLAIN, 0xFEu);
    CHECK(k_mutex_lock(&g_k.tcb[3], frame, other, false) == KOK);
    CHECK(k_mutex_lock(&g_k.tcb[2], frame, other, false) == KOK);
    k_mutex_abandon(lo);
    CHECK(lo->level == 4u && lo->ceil_depth == 0u && g_k.level_owner[13] == 0);
    CHECK((g_k.ready_levels & (1u << 13u)) == 0u);
    CHECK(owner(a) == 0u && owner(p) == 0u);
    CHECK(g_k.tcb[2].state == KS_BLOCKED && owner(other) == 4u);
    CHECK(hi->state == KS_READY && f_hi[0] == (uint32_t)KE_ABANDONED);
    /* a different mutex with the same ceiling is not affected */
    CHECK(k_mutex_lock(hi, f_hi, same, false) == KOK && k_mutex_unlock(hi, same) == KOK);
    const kmutex_id_t both[2] = {a, p};
    for (uint32_t i = 0; i < 2u; i++) {
        kmutex_id_t m = both[i];
        for (uint32_t n = 0; n < 3u; n++) { /* the mark does not wear off */
            CHECK(k_mutex_lock(hi, f_hi, m, false) == KE_ABANDONED && owner(m) == 0u);
        }
        CHECK(k_mutex_repaired(hi, m) == KE_PERM); /* not the holder */
        CHECK(k_mutex_lock(hi, f_hi, m, true) == KOK && owner(m) == 1u);
        CHECK(k_mutex_unlock(hi, m) == KOK); /* released without a repair: still marked */
        CHECK(k_mutex_lock(hi, f_hi, m, false) == KE_ABANDONED);
        CHECK(k_mutex_lock(hi, f_hi, m, true) == KOK);
        k_mutex_abandon(hi); /* the repairing task dies as well */
        CHECK(owner(m) == 0u && k_mutex_lock(hi, f_hi, m, false) == KE_ABANDONED);
        CHECK(k_mutex_lock(hi, f_hi, m, true) == KOK && k_mutex_repaired(hi, m) == KOK);
        CHECK(k_mutex_repaired(hi, m) == KE_STATE);
        CHECK(k_mutex_unlock(hi, m) == KOK);
        CHECK(k_mutex_lock(hi, f_hi, m, false) == KOK && k_mutex_unlock(hi, m) == KOK);
    }
    CHECK(k_mutex_repaired(hi, 99u) == KE_INVAL);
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
    kmutex_id_t m = ceiling_mutex(6u);
    uint32_t frame[8] = {0};
    k_block(hi, KW_SLEEP);
    g_k.current = lo;
    CHECK(k_mutex_lock(lo, frame, m, false) == KOK);
    CHECK(!pendsv_taken());
    k_wake(hi, 0u);
    k_reschedule();
    CHECK(!pendsv_taken()); /* held at level 13, above the woken task's 12 */
    CHECK(k_mutex_unlock(lo, m) == KOK);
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
    kmutex_id_t ms[3] = {ceiling_mutex(3u), ceiling_mutex(5u), ceiling_mutex(6u)};
    kmutex_id_t held[6][4];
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
        if (pick < 3u && depth[id] < 4u && t->base_level / 2u <= g_k.mtx[ms[pick] - 1u].ceiling) {
            bool own = owner(ms[pick]) == id + 1u;
            /* the ceiling property: whoever runs never finds a mutex held by another task */
            CHECK(own || owner(ms[pick]) == 0u);
            int32_t rc = k_mutex_lock(t, frame, ms[pick], false);
            CHECK(rc == (own ? KE_STATE : KOK));
            if (!own) {
                held[id][depth[id]++] = ms[pick];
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
                uint32_t lvl = 2u * g_k.mtx[held[i][d] - 1u].ceiling + 1u;
                want = lvl > want ? lvl : want;
            }
            CHECK(u->level == want && g_k.level_owner[want] == u);
        }
    }
    CHECK(locks > 1000u);
}

int main(void)
{
    test_create_and_handles();
    test_faulted_holder();
    test_unlock_requests_the_switch();
    test_randomized_ceiling_stress();
    test_ipcp_ceiling_elevation_and_nesting();
    test_plain_mutex_priority_handoff_and_inversion();
    test_plain_handoff_ignores_other_mutexes();
    test_randomized_contention_stress();
    DONE();
    return 0;
}
