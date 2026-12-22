/* Task stack engineering: fill pattern for high-water measurement, a canary word just above the
 * 32-byte MPU guard block, and the measurement itself. From stack_base upwards: the guard block
 * (MPU no-access), the canary word, the fill pattern, and the live frames growing down from the
 * top (docs/figures/task_stack.svg). */
#include "kernel/kernel_priv.h"

void kstack_prepare(ktcb_t *t)
{
    uint32_t *base = t->cfg->stack_base;
    uint32_t words = t->cfg->stack_size / 4u;
    for (uint32_t i = 0; i < words; i++) {
        base[i] = KSTACK_FILL;
    }
    base[KSTACK_GUARD_WORDS] = KSTACK_CANARY;
    /* Lowest PSP: room above the canary for the largest context PendSV can save. */
    uint32_t bottom = (uint32_t)(uintptr_t)&base[KSTACK_GUARD_WORDS + 1u];
    uint32_t top = (uint32_t)(uintptr_t)base + t->cfg->stack_size;
    t->psp_window.lo = bottom + KSWITCH_FRAME_MAX;
    t->psp_window.span = top - 32u - t->psp_window.lo; /* a hardware frame is above PSP */
}

bool kstack_canary_ok(const ktcb_t *t)
{
    return t->cfg->stack_base[KSTACK_GUARD_WORDS] == KSTACK_CANARY;
}

uint32_t kstack_high_water(const ktcb_t *t)
{
    const uint32_t *base = t->cfg->stack_base;
    uint32_t words = t->cfg->stack_size / 4u;
    uint32_t i = KSTACK_GUARD_WORDS + 1u;
    while (i < words && base[i] == KSTACK_FILL) {
        i++;
    }
    return (words - i) * 4u;
}
