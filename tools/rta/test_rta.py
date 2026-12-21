#!/usr/bin/env python3
"""Tests of the response-time analysis: known answers, the real scheduler, and the source."""
from __future__ import annotations

import random
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.rta import core, kernel_sim, model, rta_analyze  # noqa: E402
from tools.rta.core import Irq, Kernel, ModelError, Mutex, System, Task, ceil_div  # noqa: E402

SEED = 20261221
CASES = 4000


def simple(*rows, **kw) -> System:
    """rows: (C, T, D), highest priority first."""
    n = len(rows)
    return System(tuple(Task(f"t{i}", n - i, T, D, C) for i, (C, T, D) in enumerate(rows)), **kw)


def bounds(s):
    return [r.R for r in core.analyze(s)]


class KnownAnswers(unittest.TestCase):
    def test_burns_wellings(self):
        # Burns & Wellings, Real-Time Systems and Programming Languages, process sets A, B and C.
        r = core.analyze(simple((10, 30, 30), (10, 40, 40), (12, 50, 50)))
        self.assertEqual([x.R for x in r], [10, 20, 52])
        self.assertEqual([x.ok for x in r], [True, True, False])
        self.assertEqual(bounds(simple((4, 16, 16), (5, 40, 40), (32, 80, 80))), [4, 9, 58])
        # Set C has utilization 1.0 and still meets every deadline.
        r = core.analyze(simple((5, 20, 20), (10, 40, 40), (40, 80, 80)))
        self.assertEqual([x.R for x in r], [5, 15, 80])
        self.assertTrue(all(x.ok for x in r))

    def test_lehoczky_sha_ding(self):
        self.assertEqual(bounds(simple((40, 100, 100), (40, 150, 150), (100, 350, 350))), [40, 80, 300])

    def test_audsley_constrained_deadlines(self):
        self.assertEqual(bounds(simple((1, 4, 3), (1, 5, 4), (2, 6, 5), (1, 11, 10))), [1, 2, 4, 10])

    def test_jitter_and_blocking_by_hand(self):
        s = System((Task("a", 3, 10, 10, 2, J=3), Task("b", 2, 20, 20, 4), Task("c", 1, 50, 50, 5)),
                   (Mutex("m", "ceiling", 3, {"a": 1, "c": 3}),))
        # a: 3+2, plus J 3. b: 3+4=7, one a gives 9, ceil(12/10)=2 gives 11, and ceil(14/10)=2.
        # c: 5, then 5+2+4=11, then 5+4+4=13, and ceil(16/10)=2.
        self.assertEqual(bounds(s), [8, 11, 13])

    def test_overutilization_terminates_without_a_number(self):
        r = core.analyze(simple((6, 10, 10), (6, 11, 11)))
        self.assertTrue(r[0].ok)
        self.assertIsNone(r[1].R)
        self.assertIn("overutilized", r[1].reason)


class Restrictions(unittest.TestCase):
    def test_rejects_what_the_kernel_rejects_or_the_analysis_does_not_cover(self):
        bad = [
            simple((1, 10, 11)),  # D > T
            System((Task("a", 1, 10, 10, 1), Task("b", 1, 20, 20, 1))),  # equal priorities
            System((Task("a", 1, 10, 10, 1), Task("b", 2, 0, 0, 0))),  # aperiodic on top
            System((Task("a", 2, 10, 10, 1),), (Mutex("m", "ceiling", 1, {"a": 1}),)),
            System((Task("a", 2, 10, 10, 1),), (Mutex("m", "inherit", 2, {"a": 1}),)),
            System((Task("a", 2, 10, 10, 1, n_susp=1),)),
        ]
        for s in bad:
            with self.assertRaises(ModelError):
                core.analyze(s)

    def test_plain_mutex_has_no_bound(self):
        s = System((Task("top", 4, 100, 100, 5), Task("h", 3, 100, 100, 5), Task("m", 2, 100, 100, 5), Task("l", 1, 100, 100, 5)),
                   (Mutex("x", "plain", 0, {"h": 1, "l": 2}),))
        r = {x.name: x for x in core.analyze(s)}
        self.assertTrue(r["top"].ok)
        self.assertEqual([r[n].R for n in "hml"], [None, None, None])


class RealScheduler(unittest.TestCase):
    """tests/kernel_sim.c runs sched.c, mutex.c, task.c and timebase.c. Simulated time, not a board."""

    @classmethod
    def setUpClass(cls):
        rng = random.Random(SEED)
        cls.plain = [kernel_sim.random_case(rng, False) for _ in range(CASES)]
        cls.full = [kernel_sim.random_case(rng, True) for _ in range(CASES)]
        cls.plain_out = kernel_sim.simulate(cls.plain)
        cls.full_out = kernel_sim.simulate(cls.full)

    @staticmethod
    def compare(cases, outputs, alter=lambda s: s):
        """(pairs with a bound, violations) using the bound of the altered system."""
        n = bad = 0
        for case, out in zip(cases, outputs):
            res = {r.name: r for r in core.analyze(alter(case["system"]))}
            for t, o in zip(case["system"].tasks, out):
                if res[t.name].ok:
                    n += 1
                    bad += o["max_response"] > res[t.name].R or o["misses"] > 0
        return n, bad

    def test_exact_without_overhead(self):
        n = 0
        for case, out in zip(self.plain, self.plain_out):
            all_higher_ok = True
            for r, o in zip(core.analyze(case["system"]), out):
                all_higher_ok &= r.ok
                if all_higher_ok:
                    n += 1
                    self.assertEqual(o["max_response"], r.R, case)
        self.assertGreater(n, 10000)

    def test_never_above_the_bound(self):
        n, bad = self.compare(self.full, self.full_out)
        self.assertGreater(n, 10000)
        self.assertEqual(bad, 0)

    def test_releases_stay_on_the_grid(self):
        """The analysis uses no release jitter because the kernel never lets a late release shift
        the next one."""
        for out in self.plain_out + self.full_out:
            self.assertTrue(all(o["grid"] == 0 for o in out))

    def test_every_term_is_needed(self):
        """Dropping a term must produce violations, otherwise the comparison proves nothing."""
        def no_blocking(s):
            return replace(s, mutexes=())

        def no_irqs(s):
            return replace(s, irqs=())

        def ignore_deadline_alarm(s):
            return replace(s, tasks=tuple(replace(t, D=t.T) for t in s.tasks))

        for alter in (no_blocking, no_irqs, ignore_deadline_alarm):
            with self.subTest(alter.__name__):
                self.assertGreater(self.compare(self.full, self.full_out, alter)[1], 0)
        with mock.patch.object(core, "SUPERVISOR_ALARMS", 1):
            self.assertGreater(self.compare(self.full, self.full_out)[1], 0)

    def test_charging_only_own_timer_interrupts_is_unsafe(self):
        """The first version of this tool charged a release interrupt only to the released task."""
        bad = 0
        for case, out in zip(self.full, self.full_out):
            s, k = case["system"], case["system"].kernel
            for t, o in zip(s.tasks, out):
                own = k.alarm + 2 * k.pendsv
                w, prev = t.C + t.susp + own, 0
                b = max(k.svc, k.pendsv) + core.mutex_blocking(s, t)
                while w != prev and w <= t.D:
                    prev = w
                    w = b + t.C + t.susp + own + sum(
                        ceil_div(prev, u.T) * (u.C + u.susp + own) for u in s.tasks if u.prio > t.prio)
                    w += sum(ceil_div(prev, q.T) * q.C for q in s.irqs)
                bad += w <= t.D and o["max_response"] > w
        self.assertGreater(bad, 100)

    def test_deadline_misses_are_found_when_overloaded(self):
        # The simulator must be able to show a miss, or "no violation" would be meaningless.
        self.assertGreater(sum(o["misses"] for out in self.full_out for o in out), 0)


class ErrorBurst(unittest.TestCase):
    def test_storm_guard_arrivals(self):
        """Play the counter in sci1_link.c against the arrival bound. The service (link_task) runs
        once per period with jitter below one period; reception mutes at 32 errors for 20 ms."""
        T_ch, W, N = 480, 240_000, 32
        q = Irq("e", 1, T_ch, burst=N, window=W, window_jitter=W)
        rng = random.Random(SEED)
        worst = 0
        for _ in range(300):
            jitter = rng.choice([0, W // 10, W // 2, W - 1])
            service = [k * W + rng.randint(0, jitter) for k in range(12)]
            gap = rng.choice([1, 1, 1, 2, 16])
            count, muted_since, times = 0, None, []
            t, si = 0, 0
            while t < 11 * W:
                while si < len(service) and service[si] <= t:
                    if muted_since is None or service[si] - muted_since >= 20 * 48_000:
                        count, muted_since = 0, None
                    si += 1
                if muted_since is None:
                    times.append(t)
                    count += 1
                    if count >= N:
                        muted_since = service[si] if si < len(service) else t
                t += gap * T_ch
            for w in (T_ch, 20 * T_ch, 48_000, W, 3 * W):
                lo = 0
                for hi in range(len(times)):
                    while times[hi] - times[lo] >= w:
                        lo += 1
                    self.assertLessEqual(hi - lo + 1, q.arrivals(w))
                    if w == 48_000:
                        worst = max(worst, hi - lo + 1)
        self.assertGreater(worst, N, "two bursts can meet around one service instant")


class SourceSync(unittest.TestCase):
    def test_models_match_source_and_results(self):
        for name in rta_analyze.NAMES:
            self.assertEqual(model.check(model.load(name)), [], name)

    def changed(self, name, path, old, new):
        original = model.read

        def patched(p):
            text = original(p)
            if p != path:
                return text
            self.assertIn(old, text)
            return text.replace(old, new, 1)
        with mock.patch.object(model, "read", patched):
            try:
                return model.check(model.load(name))
            except ModelError as e:
                return [str(e)]

    def test_source_changes_are_noticed(self):
        edits = [
            ("phase1", "apps/benchmark/main.c", "1000u, 1000u, 7u", "500u, 500u, 7u"),
            ("phase1", "apps/benchmark/main.c", "20000u},", "20000u},\n{\"new\", x, 0, 9u, 9u, 4u, 0u, s, 1, 0u},"),
            ("phase2", "link/link_task.h", "LINK_PERIOD_US       5000u", "LINK_PERIOD_US       2000u"),
            ("phase2", "drivers/uart/sci1_link.h", "LINK_ERR_STORM 32u", "LINK_ERR_STORM 64u"),
            ("phase1", "kernel/kernel_priv.h", "KSUPERVISOR_PERIOD_US 5000u", "KSUPERVISOR_PERIOD_US 1000u"),
            ("phase1", "kernel/scheduler/sched.c", "uint64_t next = g_k.next_supervisor;", "uint64_t next = KNO_TIME;"),
            ("inversion", "kernel/ipc/mutex.c", "2u * m->ceiling + 1u", "2u * m->ceiling"),
            ("inversion", "apps/inversion/main.c", "spin_ticks(1000u * 48u)", "spin_ticks(2000u * 48u)"),
            ("inversion", "apps/inversion/main.c", "KMUTEX_PLAIN, 7u", "KMUTEX_PLAIN, 6u"),
        ]
        for edit in edits:
            with self.subTest(edit[1:]):
                self.assertTrue(self.changed(*edit))

    def test_comments_and_spacing_do_not_matter(self):
        self.assertEqual(self.changed("phase1", "kernel/ipc/mutex.c", "{", "{ \n "), [])

    def test_new_interrupt_is_noticed(self):
        lines = {**model.routed_lines(), "IRQ_LINE_CAN_RX": "KPRIO_DEVICE"}
        with mock.patch.object(model, "routed_lines", return_value=lines):
            self.assertTrue(any("CAN_RX" in d for d in model.check(model.load("phase1"))))


class Reporting(unittest.TestCase):
    def test_verdict_always_carries_its_assumptions(self):
        for name in rta_analyze.NAMES:
            v = rta_analyze.make_report(name)["nominal"]["verdict"]
            self.assertIn("assuming", v.lower())
            self.assertIn("observed maximum", v)
            self.assertNotIn("WCET", v)

    def test_committed_reports_are_current(self):
        self.assertEqual(rta_analyze.main(["report", "--check"]), 0)

    def test_no_recorded_response_above_its_bound(self):
        h = rta_analyze.against_hardware()
        self.assertGreater(h["pairs_checked"], 200)
        self.assertEqual(h["violations"], [])
        s = rta_analyze.against_sweep()
        self.assertEqual((s["predicted_ok_but_missed"], s["response_above_bound"]), (0, 0))

    def test_growth_limit_is_the_edge(self):
        m = model.load("phase2")
        unit = model.build(m, exec_margin=1.0)
        f = core.largest_factor(lambda x: core.scale_tasks(unit, x))
        self.assertTrue(core.schedulable(core.scale_tasks(unit, f)))
        self.assertFalse(core.schedulable(core.scale_tasks(unit, f + 0.002)))

    def test_recorded_runs_show_the_empty_timer_interrupt(self):
        # 1 ms control job plus one extra interrupt per 5 ms supervisor period.
        for f in ("results/cmp_kestrel_v2.json", "results/phase2/soak_p2.json"):
            st, tasks, _ = model.status(f)
            self.assertAlmostEqual(st["alarms"] / tasks[0]["jobs"], 1.2, places=3)


if __name__ == "__main__":
    unittest.main()
