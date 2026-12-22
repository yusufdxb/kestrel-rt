#!/usr/bin/env python3
"""Mutation check: break the firmware source one line at a time and require a test to fail.

    python3 tests/mutate.py            (make mutation-test)

Works on a temporary copy of the tracked files. Each entry names the test that must notice."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHED, MUTEX = "kernel/scheduler/sched.c", "kernel/ipc/mutex.c"
TIME, SUP = "kernel/time/timebase.c", "kernel/watchdog/supervisor.c"
SINGLE = "single_alarm"  # tools/rta: the experimental build
LIMIT_S = 120
RTA = "rta"  # tools/rta: real scheduler against the analysis

MUTATIONS = [
    # file, original, broken, test that must fail
    (MUTEX, "2u * m->ceiling + 1u", "2u * m->ceiling", "test_mutex_ipcp"),
    (MUTEX, "if (lvl > t->level) {", "if (0) {", "test_mutex_ipcp"),
    (MUTEX, "if (lvl > t->level) {", "if (0) {", RTA),
    (MUTEX, "(m->users & KMUTEX_USER(t->base_level / 2u)) == 0u", "false", "test_mutex_ipcp"),
    (MUTEX, "id > KESTREL_MAX_MUTEXES || ", "", "test_hostile_task"),
    (MUTEX, " || g_k.mtx[id - 1u].users == 0u", "", "test_mutex_ipcp"),
    (MUTEX, " || t->ceil_held[t->ceil_depth - 1u] != id", "", "test_mutex_ipcp"),
    (MUTEX, "(uint8_t)(31u - __CLZ(users))", "7u", "test_mutex_ipcp"),
    ("kernel/syscall.c", "size <= end - a", "a + size <= end", "test_hostile_task"),
    ("kernel/syscall.c", "(a & 3u) == 0u && ", "", "test_hostile_task"),
    ("drivers/adc/adc.c", "if (head - tail > ADC_QCAP) {", "if (0) {", "test_hostile_task"),
    ("drivers/adc/adc.c", "s_ring.slot[s_head % ADC_QCAP] = smp;", "s_ring.slot[s_ring.head] = smp;",
     "test_hostile_task"),
    (MUTEX, "t->ceil_depth >= KESTREL_MAX_HELD", "false", "test_mutex_ipcp"),
    (MUTEX, "k_set_level(t, back);\n        }\n        k_reschedule();", "k_set_level(t, back);\n        }",
     "test_mutex_ipcp"),
    (MUTEX, "k_set_level(t, back);", "k_set_level(t, t->base_level);", "test_mutex_ipcp"),
    (MUTEX, "for (int32_t lvl = (int32_t)KNUM_LEVELS - 1; m->protocol == KMUTEX_PLAIN && lvl >= 0; lvl--)",
     "for (int32_t lvl = 0; m->protocol == KMUTEX_PLAIN && lvl < (int32_t)KNUM_LEVELS; lvl++)", "test_mutex_ipcp"),
    (MUTEX, " && w->wait_obj == m) {\n            m->owner", ") {\n            m->owner", "test_mutex_ipcp"),
    (MUTEX, " && w->wait_obj == m) {\n                k_wake", ") {\n                k_wake", "test_mutex_ipcp"),
    (MUTEX, "        m->abandoned = 1u;\n", "", "test_mutex_ipcp"),
    (MUTEX, "k_set_level(t, t->base_level);", ";", "test_mutex_ipcp"),
    (MUTEX, "if ((m->abandoned != 0u) != recover) {", "if (0) {", "test_mutex_ipcp"),
    (MUTEX, "    m->abandoned = 0u;\n    return KOK;", "    return KOK;", "test_mutex_ipcp"),
    ("kernel/syscall.c", "if (t->state == KS_FAULTED) {", "if (0) {", "test_hostile_task"),
    (SCHED, "g_k.level_owner[t->level] = 0; /* leaving a ceiling level */", ";", "test_mutex_ipcp"),
    (SCHED, "return 31u - __CLZ(g_k.ready_levels);", "return (uint32_t)__builtin_ctz(g_k.ready_levels);",
     RTA),
    (SCHED, "        KPROF(4);\n        k_reschedule();", "        KPROF(4);", RTA),
    (SCHED, "t->next_release = ideal + t->period;\n                        t->abs_deadline",
     "t->next_release = now + t->period;\n                        t->abs_deadline", RTA),
    (SCHED, "ne = t->wake_at;", "ne = t->wake_at + 480000u;", RTA),
    (SCHED, "t->next_release = ideal + skipped * t->period;", "t->next_release = ideal + t->period;",
     "test_task_create"),
    (TIME, "if (lead < (int64_t)KT_MIN_LEAD_TICKS) {", "if (lead < 0) {", "test_timebase_hw"),
    (TIME, "if ((int32_t)((uint32_t)when - after) <= 0) {", "if (0) {", "test_timebase_hw"),
    (TIME, "icu_is_pending(IRQ_LINE_TIMER_OVF) != 0;", "false;", "test_timebase_hw"),
    (TIME, "when = now + 0x7FFFFFFFu;", ";", "test_timebase_hw"),
    ("kernel/time/timebase.h", "if (overflow_pending && low < 0x80000000u) {", "if (0) {",
     "test_timebase_hw"),
    (SUP, "> t->wd_window || t->state == KS_FAULTED", "> t->wd_window", "test_supervisor_stack"),
    (SUP, "if (t->critical) {", "if (1) {", "test_supervisor_stack"),
    (SUP, "        if (!s_withholding) {\n            wdt_feed();\n        }", "        wdt_feed();",
     "test_supervisor_stack"),
    ("safety/stack/stack.c", "base[KSTACK_GUARD_WORDS] = KSTACK_CANARY;", ";", "test_supervisor_stack"),
    ("kernel/task/task.c", "cfg->deadline_us > cfg->period_us", "0", "test_task_create"),
    ("kernel/task/task.c", "g_k.level_owner[2u * cfg->priority] != 0", "0", "test_task_create"),
    # wrong versions of the experimental fix
    (SCHED, "if (now >= next) {\n            next = KNO_TIME;\n        }", "next = KNO_TIME;", SINGLE),
    (SCHED, "if (now >= next) {", "if (now > next) {", SINGLE),
    (SCHED, "if (now >= next) {\n            next = KNO_TIME;", "if (now >= next) {\n            next = now + 1000u;",
     SINGLE),
    ("link/xlink.c", "if (!take_token(r, now_ms)) {", "(void)take_token(r, now_ms);\n    if (0) {", "test_xlink_stress"),
]


def run(tree: Path, test: str) -> bool:
    """True if the test passes. A test that does not end has noticed the mutation."""
    try:
        return run_once(tree, test)
    except subprocess.TimeoutExpired:
        return False


def run_once(tree: Path, test: str) -> bool:
    if test == SINGLE:
        cmd = [sys.executable, "-m", "unittest", "tools.rta.test_rta.SingleAlarmBuild"]
        return subprocess.run(cmd, cwd=tree, capture_output=True, timeout=LIMIT_S).returncode == 0
    if test == RTA:
        cmd = [sys.executable, "-m", "unittest", "tools.rta.test_rta.RealScheduler"]
        return subprocess.run(cmd, cwd=tree, capture_output=True, timeout=LIMIT_S).returncode == 0
    # A mutation must be caught by a test, not by a warning that happens to be an error.
    build = subprocess.run(["make", "-s", "-C", "tests", f"build/{test}", "WERROR="], cwd=tree,
                           capture_output=True, text=True)
    if build.returncode:
        raise SystemExit(f"{test}: does not compile, mutation is invalid\n{build.stderr[-800:]}")
    return subprocess.run([f"build/{test}"], cwd=tree / "tests", capture_output=True, timeout=LIMIT_S).returncode == 0


def main() -> int:
    files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, text=True,
                           capture_output=True, check=True).stdout.split("\n")
    survivors = 0
    with tempfile.TemporaryDirectory() as d:
        tree = Path(d)
        for f in filter(None, files):
            if (ROOT / f).is_file() and not f.startswith(("third_party/", "docs/", "esp/", "results/raw")):
                (tree / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / f, tree / f)
        for test in sorted({m[3] for m in MUTATIONS}):
            if not run(tree, test):
                raise SystemExit(f"{test} fails on the unmodified source")
        for path, old, new, test in MUTATIONS:
            p = tree / path
            text = p.read_text(encoding="utf-8")
            if text.count(old) != 1:
                raise SystemExit(f"{path}: expected one match for: {old}")
            p.write_text(text.replace(old, new), encoding="utf-8")
            caught = not run(tree, test)
            survivors += not caught
            print(f"{'caught  ' if caught else 'SURVIVED'} {test:22} {path}: {old.splitlines()[0][:60]}")
            p.write_text(text, encoding="utf-8")
    print(f"{len(MUTATIONS) - survivors} of {len(MUTATIONS)} mutations caught")
    return 1 if survivors else 0


if __name__ == "__main__":
    raise SystemExit(main())
