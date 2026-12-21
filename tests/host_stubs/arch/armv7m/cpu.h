/* Minimal ARMv7-M intrinsic stubs for host-side kernel unit tests (ASan/UBSan). */
#ifndef KESTREL_ARCH_CPU_H
#define KESTREL_ARCH_CPU_H

#include <stdbool.h>
#include <stdint.h>

typedef uint32_t kcrit_t;

static inline uint32_t __CLZ(uint32_t v)
{
    return (v == 0u) ? 32u : (uint32_t)__builtin_clz(v);
}

static inline uint32_t __RBIT(uint32_t v)
{
    uint32_t r = 0u;
    for (uint32_t i = 0u; i < 32u; i++) {
        r = (r << 1u) | (v & 1u);
        v >>= 1u;
    }
    return r;
}

#endif
