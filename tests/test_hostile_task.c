/* What a hostile or broken unprivileged task can do to the kernel.
 *
 * The task is played at the level of the ABI: any value in r0-r3 of any system call, and any bytes
 * in the memory it may write. Everything goes through the real k_svc_dispatch() and the real ADC
 * interrupt handler, under ASan and UBSan, so an access outside a kernel object aborts the test.
 * The file uses no mutex type or handle, so it also builds against the kernel before the fix
 * (906c49c), where most cases fail: tests/hostile_on_old_kernel.sh. */
#define _GNU_SOURCE
#include "arch/armv7m/cpu.h"
#include "drivers/adc/adc.h"
#include "drivers/icu/icu.h"
#include "drivers/wdt/wdt.h"
#include "kernel/kernel_priv.h"
#include "test_util.h"

#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

void k_svc_dispatch(uint32_t *frame, uint32_t svc_num, uint32_t exc_return);

enum { FLAGS_WAIT = 8, FLAGS_SET = 9, MUTEX_LOCK = 10, MUTEX_UNLOCK = 11, LAST_SVC = 16 };
#define SHARED     0x20006000u /* .app_shared, placed as on the board (tests/Makefile) */
#define SHARED_END 0x20006800u

/* the ADC driver's shared variables, collected by the section attribute in tests/Makefile */
extern uint8_t __start_app_shared[], __stop_app_shared[];

static uint32_t s_stack[3][256] __attribute__((aligned(1024)));
static kestrel_isr_t s_adc_isr;

void icu_route_mode(uint32_t line, uint32_t event, kestrel_isr_t isr, uint32_t prio, uint32_t mode)
{
    (void)event;
    (void)prio;
    (void)mode;
    if (line == IRQ_LINE_ADC) {
        s_adc_isr = isr;
    }
}
wdt_status_t wdt_start(void)
{
    return WDT_OK;
}
void wdt_feed(void)
{
}
void kfault_record_stall(ktcb_t *t, uint32_t mask)
{
    (void)t;
    (void)mask;
}
void k_task_exit_trap(void)
{
}
void k_start_first(uint32_t *top)
{
    (void)top;
    abort();
}
/* assert and task-exit calls: the task is parked, as for a noncritical task on the board */
void kfault_record_software(ktcb_t *t, const uint32_t *f, uint16_t kind, uint32_t d)
{
    (void)t;
    (void)f;
    (void)kind;
    (void)d;
}
void k_task_fault(ktcb_t *t, uint16_t kind)
{
    (void)kind;
    t->state = KS_FAULTED;
    g_k.ready_levels &= ~(1u << t->level);
}
static void entry(void *arg)
{
    (void)arg;
}

/* task 0: control, priority 7; task 1: priority 4; task 2: the attacker, priority 1 */
static ktcb_t *const ATT = &g_k.tcb[2];
static void boot(void)
{
    static const uint8_t prio[3] = {7u, 4u, 1u};
    static kestrel_task_cfg_t cfg[3];
    static uint8_t *ram;
    if (ram == 0) {
        ram = mmap((void *)(uintptr_t)0x20000000u, 0x8000u, PROT_READ | PROT_WRITE,
                   MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
        CHECK(ram == (void *)(uintptr_t)0x20000000u);
    }
    memset(ram, 0, 0x8000u);
    host_hw_init();
    memset(&g_k, 0, sizeof(g_k));
    for (uint32_t i = 0; i < 3u; i++) {
        cfg[i] = (kestrel_task_cfg_t){
            "t", entry, 0, 10000u, 10000u, prio[i], 0u, s_stack[i], sizeof(s_stack[i]), 0u};
        CHECK(kestrel_task_create(&cfg[i]) == KOK);
        k_make_ready(&g_k.tcb[i]);
    }
    g_k.ready_levels |= 1u;
    g_k.level_owner[0] = &g_k.tcb[KIDLE_ID];
    g_k.started = true;
    g_k.current = ATT;
}
static uint32_t *words(uint32_t addr)
{
    return (uint32_t *)(uintptr_t)addr;
}
static uint32_t call(uint32_t svc, uint32_t r0, uint32_t r1, uint32_t r2, uint32_t r3)
{
    static uint32_t frame[8];
    memset(frame, 0, sizeof(frame));
    frame[0] = r0;
    frame[1] = r1;
    frame[2] = r2;
    frame[3] = r3;
    k_svc_dispatch(frame, svc, 0xFFFFFFFDu);
    return frame[0];
}
/* The kernel tables that decide who runs are consistent, and control still outranks the attacker.
 */
static void check_kernel(void)
{
    CHECK(ATT->ceil_depth <= 4u);
    CHECK(ATT->level < g_k.tcb[0].level);
    for (uint32_t i = 0; i < 3u; i++) {
        const ktcb_t *t = &g_k.tcb[i];
        CHECK(t->level < KNUM_LEVELS && g_k.level_owner[t->level] == t);
    }
    for (uint32_t l = 0; l < KNUM_LEVELS; l++) {
        const ktcb_t *t = g_k.level_owner[l];
        CHECK(t == 0 || t == &g_k.tcb[KIDLE_ID] || (t >= g_k.tcb && t < &g_k.tcb[3]));
    }
}
/* {protocol, ceiling, owner, 0}, contentions: the object layout the old kernel accepted */
static void forge(uint32_t protocol, uint32_t ceiling, uint32_t owner)
{
    words(SHARED)[0] = protocol | ceiling << 8 | owner << 16;
    words(SHARED)[1] = 0u;
}
static bool refused(uint32_t r)
{
    return (int32_t)r < 0;
}

static void ceiling_beyond_the_table(void)
{
    boot();
    forge(1u, 20u, 0u);
    CHECK(refused(call(MUTEX_LOCK, SHARED, 0u, 0u, 0u)));
    check_kernel();
}
static void ceiling_above_control(void)
{
    boot();
    forge(1u, 7u, 0u);
    CHECK(refused(call(MUTEX_LOCK, SHARED, 0u, 0u, 0u)));
    check_kernel();
}
static void forged_owner(void)
{
    boot();
    forge(1u, 7u, ATT->id + 1u);
    CHECK(refused(call(MUTEX_UNLOCK, SHARED, 0u, 0u, 0u)));
    check_kernel();
}
static void wrapping_address(void)
{
    boot();
    CHECK(!k_user_ptr_ok(ATT, words(0xFFFFFFFCu), 4u));
    ktcb_t priv = *ATT;
    priv.privileged = true;
    CHECK(!k_user_ptr_ok(&priv, words(0xFFFFFFFCu), 4u));
    (void)call(FLAGS_SET, 0xFFFFFFFCu, 1u, 0u, 0u); /* crashes here if accepted */
    check_kernel();
}
static void address_edges(void)
{
    boot();
    CHECK(k_user_ptr_ok(ATT, words(SHARED), 4u));
    CHECK(k_user_ptr_ok(ATT, words(SHARED_END - 4u), 4u));
    CHECK(k_user_ptr_ok(ATT, words(SHARED), SHARED_END - SHARED));
    const uint32_t bad[] = {0u,          SHARED - 4u, SHARED - 1u, SHARED_END,  SHARED_END - 1u,
                            SHARED + 1u, SHARED + 2u, 0xFFFFFFF8u, 0xFFFFFFFFu, 0x40078048u};
    for (uint32_t i = 0; i < sizeof(bad) / sizeof(bad[0]); i++) {
        CHECK(!k_user_ptr_ok(ATT, words(bad[i]), 4u));
    }
    CHECK(!k_user_ptr_ok(ATT, words(SHARED), SHARED_END - SHARED + 1u));
    CHECK(!k_user_ptr_ok(ATT, words(SHARED + 4u), 0xFFFFFFFFu));
}

static uint32_t hostile_word(unsigned *seed)
{
    static const uint32_t edge[] = {0u,          1u,          2u,          8u,
                                    9u,          0x7FFFFFFFu, 0x80000000u, 0xFFFFFFFFu,
                                    0xFFFFFFFCu, 0xFFFFFFF8u, SHARED - 4u, SHARED_END - 4u,
                                    SHARED_END,  0x20000000u};
    unsigned r = xs32(seed);
    switch (r % 4u) {
    case 0u:
        return edge[(r >> 8) % (sizeof(edge) / sizeof(edge[0]))];
    case 1u:
        return SHARED + ((r >> 8) % (SHARED_END - SHARED));
    case 2u:
        return (r >> 8) % 300u;
    default:
        return xs32(seed);
    }
}
/* Any call, any arguments, any contents of shared memory. */
static void random_calls(void)
{
    unsigned seed = 0x5EED1234u;
    for (uint32_t round = 0; round < 200u; round++) {
        boot();
        for (uint32_t n = 0; n < 200u; n++) {
            for (uint32_t k = 0; k < 8u; k++) {
                words(SHARED)[xs32(&seed) % 512u] = hostile_word(&seed);
            }
            uint32_t svc = xs32(&seed) % (LAST_SVC + 1u);
            (void)call(svc, hostile_word(&seed), hostile_word(&seed), hostile_word(&seed),
                       hostile_word(&seed));
            check_kernel();
            if (ATT->state != KS_READY) { /* it blocked or was parked: let it run again */
                ATT->wait_frame = 0;
                k_make_ready(ATT);
            }
        }
    }
}
/* A call that arrives for a task already parked must not make it runnable or change anything. */
static void calls_after_death(void)
{
    for (uint32_t svc = 0u; svc <= LAST_SVC; svc++) {
        boot();
        k_task_fault(ATT, 4u);
        kernel_t before = g_k;
        (void)call(svc, SHARED, 1u, 0u, 1000u);
        CHECK(ATT->state == KS_FAULTED && (g_k.ready_levels & (1u << ATT->level)) == 0u);
        CHECK(ATT->wake_at == before.tcb[2].wake_at && ATT->next_event == before.tcb[2].next_event);
    }
}
/* The interrupt handler with every shared byte under the attacker's control. */
static void damaged_adc_queue(void)
{
    unsigned seed = 0xADC0ADC0u;
    boot();
    CHECK(adc_init() == ADC_OK && s_adc_isr != 0);
    size_t size = (size_t)(__stop_app_shared - __start_app_shared);
    uint8_t *clean = malloc(size);
    CHECK(clean != 0);
    memcpy(clean, __start_app_shared, size);
    for (uint32_t n = 0; n < 2000u; n++) {
        for (size_t i = 0; i < size; i++) {
            if ((xs32(&seed) & 3u) == 0u) {
                __start_app_shared[i] = (uint8_t)xs32(&seed);
            }
        }
        s_adc_isr(); /* ASan stops any write outside the ring */
        adc_sample_t s;
        (void)adc_take_latest(&s); /* must return: bounded whatever the indices say */
        /* two samples later the queue works again */
        R_ADC0->ADDR[9] = (uint16_t)n;
        s_adc_isr();
        (void)adc_take_latest(&s);
        s_adc_isr();
        CHECK(adc_take_latest(&s) && s.code == (uint16_t)n);
    }
    free(clean);
}

int main(int argc, char **argv)
{
    alarm(30); /* work caused by damaged data must be bounded: a hang is a failure */
    static const struct {
        const char *name;
        void (*run)(void);
    } cases[] = {{"ceiling_beyond_the_table", ceiling_beyond_the_table},
                 {"ceiling_above_control", ceiling_above_control},
                 {"forged_owner", forged_owner},
                 {"wrapping_address", wrapping_address},
                 {"address_edges", address_edges},
                 {"random_calls", random_calls},
                 {"calls_after_death", calls_after_death},
                 {"damaged_adc_queue", damaged_adc_queue}};
    bool found = false;
    for (uint32_t i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
        if (argc < 2 || strcmp(argv[1], cases[i].name) == 0) {
            cases[i].run();
            found = true;
        }
    }
    CHECK(found);
    DONE();
    return 0;
}
