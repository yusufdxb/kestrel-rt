/* Mutexes.
 *
 * All state is in g_k.mtx, which tasks cannot write. A task passes an id; every field the kernel
 * acts on (protocol, ceiling, users, owner) was set by the kernel.
 *
 * KMUTEX_PLAIN: blocking mutex with priority-ordered handoff and NO inversion control. It exists
 * to demonstrate unbounded priority inversion in the fault campaign; production channels use
 * KMUTEX_CEILING.
 *
 * KMUTEX_CEILING: immediate priority ceiling protocol (IPCP, "highest locker"). On lock the owner
 * is raised to level 2*ceiling+1, above every task that may lock the mutex. On a single core this
 * means no user of the mutex can run while it is held, so lock never blocks, blocking of a
 * higher-priority task is bounded by one critical section, chained blocking and deadlock between
 * ceiling mutexes are impossible, and the kernel needs no wait queue. The price is that the
 * ceiling must be known statically (true for Kestrel's static task set) and that the owner
 * delays medium-priority tasks for the critical section even when nobody contends. The kernel does
 * not limit how long a declared user holds a mutex. */
#include "arch/armv7m/cpu.h"
#include "kernel/kernel_priv.h"
#include "trace/trace.h"

kmutex_id_t kestrel_mutex_create(uint32_t protocol, uint32_t users)
{
    const uint32_t valid = (2u << KESTREL_MAX_PRIO) - 2u; /* priorities 1..KESTREL_MAX_PRIO */
    if (g_k.started || protocol > KMUTEX_CEILING || users == 0u || (users & ~valid) != 0u) {
        return 0u;
    }
    for (uint32_t i = 0; i < KESTREL_MAX_MUTEXES; i++) {
        kmtx_t *m = &g_k.mtx[i];
        if (m->users == 0u) {
            m->users = (uint8_t)users;
            m->protocol = (uint8_t)protocol;
            m->ceiling = (uint8_t)(31u - __CLZ(users));
            m->owner = 0u;
            m->contentions = 0u;
            return i + 1u;
        }
    }
    return 0u;
}

static kmtx_t *lookup(kmutex_id_t id)
{
    if (id == 0u || id > KESTREL_MAX_MUTEXES || g_k.mtx[id - 1u].users == 0u) {
        return 0;
    }
    return &g_k.mtx[id - 1u];
}

uint32_t kestrel_mutex_contentions(kmutex_id_t id)
{
    const kmtx_t *m = lookup(id);
    return m != 0 ? m->contentions : 0u;
}

/* `recover` states that the caller expects an abandoned mutex. The two cases never mix: a plain
 * lock cannot acquire damaged data unknowingly, and a recovery cannot take a healthy mutex. */
int32_t k_mutex_lock(ktcb_t *t, uint32_t *frame, kmutex_id_t id, bool recover)
{
    kmtx_t *m = lookup(id);
    if (m == 0) {
        return KE_INVAL;
    }
    if ((m->users & KMUTEX_USER(t->base_level / 2u)) == 0u) {
        return KE_PERM;
    }
    if (m->owner == t->id + 1u) {
        return KE_STATE; /* not recursive */
    }
    if ((m->abandoned != 0u) != recover) {
        return recover ? KE_STATE : KE_ABANDONED;
    }
    if (m->protocol == KMUTEX_CEILING) {
        uint8_t lvl = (uint8_t)(2u * m->ceiling + 1u);
        if (t->ceil_depth >= KESTREL_MAX_HELD) {
            return KE_STATE;
        }
        if (m->owner != 0u || (g_k.level_owner[lvl] != 0 && g_k.level_owner[lvl] != t)) {
            m->contentions++;
            return KE_BUSY; /* only if a holder blocked while holding */
        }
        m->owner = (uint8_t)(t->id + 1u);
        t->ceil_held[t->ceil_depth] = (uint8_t)id;
        t->ceil_saved[t->ceil_depth++] = t->level;
        if (lvl > t->level) {
            k_set_level(t, lvl);
        }
        trace_emit_locked(TE_MUTEX, t->id, 1u);
        return KOK;
    }
    if (m->owner == 0u) {
        m->owner = (uint8_t)(t->id + 1u);
        trace_emit_locked(TE_MUTEX, t->id, 1u);
        return KOK;
    }
    m->contentions++;
    trace_emit_locked(TE_MUTEX, t->id, 3u);
    t->wait_obj = m;
    t->wait_frame = frame;
    k_block(t, KW_MUTEX);
    k_reschedule();
    return KOK; /* delivered again by k_wake at handoff */
}

/* Free the mutex, or give it to the highest-priority waiter (only a plain mutex has waiters). */
static void hand_over(kmtx_t *m)
{
    m->owner = 0u;
    for (int32_t lvl = (int32_t)KNUM_LEVELS - 1; m->protocol == KMUTEX_PLAIN && lvl >= 0; lvl--) {
        ktcb_t *w = g_k.level_owner[lvl];
        if (w != 0 && w->state == KS_BLOCKED && w->wait == KW_MUTEX && w->wait_obj == m) {
            m->owner = (uint8_t)(w->id + 1u);
            k_wake(w, (uint32_t)KOK);
            k_reschedule();
            return;
        }
    }
}

int32_t k_mutex_unlock(ktcb_t *t, kmutex_id_t id)
{
    kmtx_t *m = lookup(id);
    if (m == 0) {
        return KE_INVAL;
    }
    if (m->owner != t->id + 1u) {
        return KE_PERM;
    }
    if (m->protocol == KMUTEX_CEILING) {
        /* Reverse order only: the saved levels are a stack. */
        if (t->ceil_depth == 0u || t->ceil_held[t->ceil_depth - 1u] != id) {
            return KE_STATE;
        }
        trace_emit_locked(TE_MUTEX, t->id, 2u);
        m->owner = 0u;
        uint8_t back = t->ceil_saved[--t->ceil_depth];
        if (back != t->level) {
            k_set_level(t, back);
        }
        k_reschedule();
        return KOK;
    }
    trace_emit_locked(TE_MUTEX, t->id, 2u);
    hand_over(m);
    return KOK;
}

int32_t k_mutex_repaired(ktcb_t *t, kmutex_id_t id)
{
    kmtx_t *m = lookup(id);
    if (m == 0) {
        return KE_INVAL;
    }
    if (m->owner != t->id + 1u) {
        return KE_PERM;
    }
    if (m->abandoned == 0u) {
        return KE_STATE;
    }
    m->abandoned = 0u;
    return KOK;
}

/* The task faulted and will not run again. Its mutexes are released but marked, and whoever waits
 * for one is woken without it: only an explicit recovery gives access to the data. */
void k_mutex_abandon(ktcb_t *t)
{
    for (uint32_t i = 0; i < KESTREL_MAX_MUTEXES; i++) {
        kmtx_t *m = &g_k.mtx[i];
        if (m->owner != t->id + 1u) {
            continue;
        }
        m->abandoned = 1u;
        m->owner = 0u;
        for (uint32_t k = 0; k < KNUM_TCB; k++) {
            ktcb_t *w = &g_k.tcb[k];
            if (w->state == KS_BLOCKED && w->wait == KW_MUTEX && w->wait_obj == m) {
                k_wake(w, (uint32_t)KE_ABANDONED);
            }
        }
    }
    t->ceil_depth = 0u;
    if (t->level != t->base_level) {
        k_set_level(t, t->base_level);
    }
}
