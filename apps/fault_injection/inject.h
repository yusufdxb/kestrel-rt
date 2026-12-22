/* Deliberate fault injection, requested by the host and executed by the targeted task at the start
 * of its next job (a defined safe point), never asynchronously. */
#ifndef KESTREL_INJECT_H
#define KESTREL_INJECT_H
#include <stdint.h>

enum inject_kind {
    INJ_NONE = 0,
    INJ_NULL_READ = 1,
    INJ_NULL_WRITE = 2,
    INJ_ILLEGAL_INSN = 3,
    INJ_DIV_ZERO = 4,
    INJ_UNMAPPED_READ = 5,  /* 0x70000000: no memory there */
    INJ_KERNEL_WRITE = 6,   /* write into kernel data: MPU must stop an unprivileged task */
    INJ_STACK_OVERFLOW = 7, /* unbounded recursion into the stack guard */
    INJ_ASSERT = 8,
    INJ_HANG = 9,      /* infinite loop: no votes, no job completion */
    INJ_EXEC_RAM = 10, /* jump into SRAM: XN must stop it */
    INJ_RETURN = 11,   /* task entry returns */
    INJ_SPIN_MS = 12,  /* busy-wait arg ms inside one job (overload one job) */
    /* misuse of kernel services; an accepted hostile call asserts, a refused one leaves a trace
       mark */
    INJ_HOSTILE_CALLS = 13, /* forged mutexes, bad mutex ids, addresses outside the task's memory */
    INJ_ADC_DAMAGE = 14,    /* overwrite the ADC ring (arg = seed), then require new samples */
    INJ_STACK_POINTER = 15, /* move SP into shared memory and wait for a context switch */
    INJ_SP_ZERO = 16,       /* SP = 0: the next exception cannot stack its frame */
    INJ_SP_SHARED_FPU = 17, /* as 15, with the FPU in use */
    INJ_SP_TOP_FPU = 18,    /* FPU in use, SP 72 bytes above the task's own stack */
    INJ_BREAKPOINT = 19,    /* BKPT without a debugger */
    INJ_CALL_BAD_SP = 21,   /* system call with SP = 0 (arg 0) or in the stack guard (arg 1) */
    INJ_FPU_INTEGRITY = 20, /* S0-S31 must survive 50 ms of preemption by tasks that use the FPU */
};

typedef struct {
    volatile uint8_t kind;
    volatile uint8_t task;
    volatile uint16_t arg;
} inject_req_t;

extern inject_req_t g_inject;
/* Called by a task at job start; performs the injection if it targets `task_id`. Returns
 * INJ_RETURN when the task must return from its entry function (that case needs the caller). */
uint8_t inject_check(uint8_t task_id);
#endif
