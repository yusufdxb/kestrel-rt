#define _GNU_SOURCE
#include "arch/armv7m/cpu.h"
#include "drivers/icu/icu.h"
#include "kernel/kernel_priv.h"
#include "safety/fault/fault.h"
#include "trace/trace.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>

host_mstp_t host_mstp;
host_icu_t host_icu;
host_scb_t host_scb;
host_adc_t host_adc;
host_pfs_t host_pfs;
host_pmisc_t host_pmisc;
host_gpt_t host_gpt2;
void (*hw_read_hook)(void);

void host_hw_init(void)
{
    void *want = (void *)(uintptr_t)0x40078000u;
    static bool mapped;
    if (!mapped) {
        void *p = mmap(want, 4096, PROT_READ | PROT_WRITE,
                       MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
        if (p != want) {
            perror("mmap fake GPT page");
            exit(2);
        }
        mapped = true;
    }
    memset(want, 0, 4096);
    memset((void *)&host_icu, 0, sizeof(host_icu));
    host_scb.ICSR = 0u;
    hw_read_hook = 0;
}

/* Weak defaults for firmware functions a test does not exercise. Tests override what they check. */
#define WEAK __attribute__((weak))
WEAK uint32_t g_trace_mask;
WEAK volatile uint32_t k_pendsv_entry, k_pendsv_exit;
WEAK uint32_t kcycles(void)
{
    return 0u;
}
WEAK void NVIC_SetPendingIRQ(IRQn_Type irq)
{
    (void)irq;
}
WEAK void NVIC_ClearPendingIRQ(IRQn_Type irq)
{
    (void)irq;
}
WEAK int icu_is_pending(uint32_t line)
{
    (void)line;
    return 0;
}
WEAK void icu_route_mode(uint32_t line, uint32_t event, kestrel_isr_t isr, uint32_t prio,
                         uint32_t mode)
{
    (void)line;
    (void)event;
    (void)isr;
    (void)prio;
    (void)mode;
}
WEAK void trace_emit_slow(uint8_t type, uint8_t id, uint16_t data)
{
    (void)type;
    (void)id;
    (void)data;
}
WEAK void trace_job_locked(const job_record_t *jr)
{
    (void)jr;
}
WEAK void k_dwt_guard(void)
{
}
WEAK void k_supervisor_tick(uint64_t now)
{
    (void)now;
}
WEAK void kfault_record_software(ktcb_t *t, const uint32_t *f, uint16_t kind, uint32_t d)
{
    (void)t;
    (void)f;
    (void)kind;
    (void)d;
    abort();
}
WEAK void k_task_fault(ktcb_t *t, uint16_t kind)
{
    (void)t;
    (void)kind;
    abort();
}
WEAK void kmpu_init(void)
{
}
WEAK void kmpu_switch(const ktcb_t *t)
{
    (void)t;
}
WEAK void kmpu_prepare(ktcb_t *t)
{
    (void)t;
}
