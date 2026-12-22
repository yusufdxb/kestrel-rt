/* Host replacement for arch/armv7m/cpu.h: just enough CPU, NVIC, SCB and GPT0 for the real kernel
 * sources to compile and run on a PC. The registers live in a fake page mapped at the peripheral
 * address (host_hw_init), because kt_now32() reads the counter by absolute address.
 * hw_read_hook runs on every R_GPT0 access, so a test can move the counter between two reads. */
#ifndef KESTREL_ARCH_CPU_H
#define KESTREL_ARCH_CPU_H

#include <stdbool.h>
#include <stdint.h>

typedef uint32_t kcrit_t;
typedef int IRQn_Type;

typedef struct {
    volatile uint32_t GTCR, GTUDDTYC, GTPR, GTST, GTIOR, GTCCR[6];
    volatile uint32_t pad[7];
    volatile uint32_t GTCNT; /* offset 0x48, as on the RA4M1 */
} host_gpt_t;
_Static_assert(__builtin_offsetof(host_gpt_t, GTCNT) == 0x48, "GTCNT offset");

typedef struct {
    volatile uint32_t MSTPCRD;
} host_mstp_t;
typedef struct {
    volatile uint32_t IELSR[32];
} host_icu_t;
typedef struct {
    volatile uint32_t ICSR;
} host_scb_t;

extern host_mstp_t host_mstp;
extern host_icu_t host_icu;
extern host_scb_t host_scb;
extern void (*hw_read_hook)(void);
void host_hw_init(void);
void NVIC_SetPendingIRQ(IRQn_Type irq);
void NVIC_ClearPendingIRQ(IRQn_Type irq);
uint32_t kcycles(void);

static inline host_gpt_t *host_gpt(void)
{
    if (hw_read_hook != 0) {
        hw_read_hook();
    }
    return (host_gpt_t *)(uintptr_t)0x40078000u;
}

#define R_GPT0                 host_gpt()
#define R_MSTP                 (&host_mstp)
#define R_ICU                  (&host_icu)
#define SCB                    (&host_scb)
#define SCB_ICSR_PENDSVSET_Msk (1u << 28)

/* just enough of the ADC path for drivers/adc/adc.c */
typedef struct {
    volatile uint16_t ADCSR, ADCER, ADANSA[2], ADDR[16];
} host_adc_t;
typedef struct {
    struct {
        struct {
            volatile uint32_t PmnPFS;
        } PIN[16];
    } PORT[10];
} host_pfs_t;
typedef struct {
    volatile uint8_t PWPR;
} host_pmisc_t;
extern host_adc_t host_adc;
extern host_pfs_t host_pfs;
extern host_pmisc_t host_pmisc;
extern host_gpt_t host_gpt2;
#define R_ADC0            (&host_adc)
#define R_PFS             (&host_pfs)
#define R_PMISC           (&host_pmisc)
#define R_GPT2            (&host_gpt2)
#define KESTREL_PRCR_PRC1 2u
#define ra_prcr_unlock(b) ((void)(b))
#define ra_prcr_lock()    ((void)0)

#define KPRIO_TIMER  1u
#define KPRIO_DEVICE 2u

static inline kcrit_t kcrit_enter(void)
{
    return 0u;
}

static inline void kcrit_exit(kcrit_t s)
{
    (void)s;
}

static inline void __disable_irq(void)
{
}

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
