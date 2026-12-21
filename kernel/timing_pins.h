/* Optional GPIO timing marks for external measurement (docs/EXTERNAL_TIMING_VALIDATION.md).
 * Build with EXTRA_CFLAGS=-DKESTREL_TIMING_PINS=1 VARIANT=_pins. Without the define every mark
 * compiles to nothing and the image is unchanged.
 *   P104 control: high while task 0 runs a job (dispatch to job end)
 *   P105 release: rises when task 0 is released, falls at the end of that timer interrupt
 *   P106 isr:     high during the body of the kernel timer interrupt
 *   P107 miss:    rises when a deadline miss is counted, falls at the end of a timer interrupt
 * Each mark is one store to PCNTR3 (set or reset, no read-modify-write), from kernel code only. */
#ifndef KESTREL_TIMING_PINS_H
#define KESTREL_TIMING_PINS_H

#define KPIN_CONTROL (1u << 4)
#define KPIN_RELEASE (1u << 5)
#define KPIN_ISR     (1u << 6)
#define KPIN_MISS    (1u << 7)

#if defined(KESTREL_TIMING_PINS) && KESTREL_TIMING_PINS
#include "arch/armv7m/cpu.h"
#include "drivers/gpio/gpio.h"
static inline void kpin_set(uint32_t mask)
{
    R_PORT1->PCNTR3 = mask;
}
static inline void kpin_clear(uint32_t mask)
{
    R_PORT1->PCNTR3 = mask << 16;
}
static inline void kpin_init(void)
{
    for (uint8_t bit = 4u; bit <= 7u; bit++) {
        (void)gpio_init_output(GPIO_PIN(1u, bit), false);
    }
}
#else
#define kpin_set(mask)   ((void)0)
#define kpin_clear(mask) ((void)0)
#define kpin_init()      ((void)0)
#endif
#endif
