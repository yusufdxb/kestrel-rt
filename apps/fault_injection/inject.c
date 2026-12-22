#include "apps/fault_injection/inject.h"

#include "drivers/adc/adc.h"
#include "kernel/kestrel.h"

KESTREL_SHARED inject_req_t g_inject;
KESTREL_SHARED volatile uint32_t g_inject_sink;

extern uint32_t __bss_start; /* start of kernel .bss: privileged-only memory */

/* Bad addresses come from a volatile so the compiler cannot prove (and reject) the fault. */
static const volatile uintptr_t s_bad_addr[3] = {0x0u, 0x10u,
                                                 0x70000000u}; /* flash: readable by all */
KESTREL_SHARED static volatile uint32_t s_keep_going = 1u;

static uint32_t __attribute__((noinline)) recurse(uint32_t depth)
{
    volatile uint32_t pad[16];
    pad[0] = depth;
    pad[15] = depth;
    if (s_keep_going == 0u) {
        return pad[0];
    }
    return recurse(depth + 1u) + pad[0] + pad[15];
}

/* Everything here must be refused. Before the hardening each of these reached kernel memory. */
static void hostile_calls(void)
{
    KESTREL_SHARED static uint32_t forged[2];
    static const uint32_t bad[] = {0u,          1u,          8u,          9u,
                                   255u,        0x20000000u, 0x20008000u, 0x40078048u,
                                   0xFFFFFFF8u, 0xFFFFFFFCu, 0xFFFFFFFFu};
    for (uint32_t ceiling = 0u; ceiling < 256u; ceiling += 5u) {
        for (uint32_t owner = 0u; owner < 10u; owner++) {
            forged[0] = 1u | ceiling << 8 | owner << 16; /* the mutex layout tasks used to own */
            forged[1] = 0u;
            KESTREL_ASSERT(kestrel_mutex_lock((uint32_t)(uintptr_t)forged) < 0);
            KESTREL_ASSERT(kestrel_mutex_unlock((uint32_t)(uintptr_t)forged) < 0);
        }
    }
    for (uint32_t i = 0; i < sizeof(bad) / sizeof(bad[0]); i++) {
        KESTREL_ASSERT(kestrel_mutex_lock(bad[i]) < 0); /* this image creates no mutex */
        KESTREL_ASSERT(kestrel_mutex_unlock(bad[i]) < 0);
        kflags_t *f = (kflags_t *)(uintptr_t)bad[i];
        kestrel_flags_set(f, 0xFFFFFFFFu);
        KESTREL_ASSERT(kestrel_flags_wait(f, 1u, KFLAGS_ANY | KFLAGS_CLEAR, 0u) == 0u);
    }
}

static void damage_adc_ring(uint32_t seed)
{
    uint32_t words;
    volatile uint32_t *ring = adc_shared_ring(&words);
    uint32_t x = seed * 2654435761u + 1u;
    for (uint32_t i = 0; i < words; i++) {
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        ring[i] = x;
    }
}

uint8_t inject_check(uint8_t task_id)
{
    if (g_inject.kind == INJ_NONE || g_inject.task != task_id) {
        return INJ_NONE;
    }
    uint8_t kind = g_inject.kind;
    uint16_t arg = g_inject.arg;
    g_inject.kind = INJ_NONE;
    kestrel_trace((uint16_t)(0xF000u | kind));
    switch (kind) {
    case INJ_NULL_READ:
        /* Deliberate: the MPU NULL-page trap (region 1) is the point of this case. */
        // cppcheck-suppress nullPointer
        g_inject_sink = *(volatile uint32_t *)s_bad_addr[0];
        break;
    case INJ_NULL_WRITE:
        *(volatile uint32_t *)s_bad_addr[1] = 0xDEADu;
        break;
    case INJ_ILLEGAL_INSN:
        __asm volatile(".short 0xDE00"); /* UDF #0 */
        break;
    case INJ_DIV_ZERO: {
        volatile uint32_t zero = 0u;
        /* Deliberate: the UsageFault DIVBYZERO trap (CCR.DIV_0_TRP) is the point of this case. */
        // cppcheck-suppress zerodiv
        g_inject_sink = 100u / zero;
        break;
    }
    case INJ_UNMAPPED_READ:
        g_inject_sink = *(volatile uint32_t *)s_bad_addr[2];
        break;
    case INJ_KERNEL_WRITE:
        *(volatile uint32_t *)&__bss_start = 0xBADu;
        break;
    case INJ_STACK_OVERFLOW:
        g_inject_sink = recurse(0u);
        break;
    case INJ_ASSERT:
        KESTREL_ASSERT(arg == 0xFFFFu);
        break;
    case INJ_HANG:
        for (;;) {
            g_inject_sink++;
        }
    case INJ_EXEC_RAM: {
        void (*fn)(void) = (void (*)(void))(((uintptr_t)&g_inject_sink) | 1u);
        fn();
        break;
    }
    case INJ_SPIN_MS: {
        uint64_t end = kestrel_now() + (uint64_t)arg * 48000u;
        while (kestrel_now() < end) {
        }
        break;
    }
    case INJ_HOSTILE_CALLS:
        hostile_calls();
        kestrel_trace((uint16_t)(0xE000u | kind)); /* reached only if every call was refused */
        break;
    case INJ_ADC_DAMAGE:
        damage_adc_ring(arg);
        kestrel_trace((uint16_t)(0xE000u | kind));
        break;
    case INJ_STACK_POINTER: {
        KESTREL_SHARED static uint64_t area[64];
        __asm volatile("mov sp, %0\n1: b 1b" ::"r"(&area[64])); /* the next switch must stop us */
        break;
    }
    case INJ_RETURN:
        return INJ_RETURN;
    default:
        break;
    }
    return INJ_NONE;
}
