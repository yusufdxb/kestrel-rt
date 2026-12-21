#!/usr/bin/env python3
"""Tests of the response-time analysis: known answers, the real scheduler, and the source."""
from __future__ import annotations

import random
import sys
import tempfile
import types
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
    """Worked examples small enough to iterate by hand."""

    def test_implicit_deadlines(self):
        r = core.analyze(simple((10, 30, 30), (10, 40, 40), (12, 50, 50)))
        self.assertEqual([x.R for x in r], [10, 20, 52])
        self.assertEqual([x.ok for x in r], [True, True, False])
        self.assertEqual(bounds(simple((4, 16, 16), (5, 40, 40), (32, 80, 80))), [4, 9, 58])
        self.assertEqual(bounds(simple((40, 100, 100), (40, 150, 150), (100, 350, 350))), [40, 80, 300])

    def test_full_utilization_can_still_fit(self):
        r = core.analyze(simple((5, 20, 20), (10, 40, 40), (40, 80, 80)))
        self.assertEqual([x.R for x in r], [5, 15, 80])
        self.assertTrue(all(x.ok for x in r))

    def test_constrained_deadlines(self):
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


# Each entry removes one term from the source text of core.py.
TERMS = {
    "blocking by a system call": ("max(k.svc, k.pendsv)", "k.pendsv"),
    "blocking by a context switch": ("max(k.svc, k.pendsv)", "k.svc"),
    "interrupt latency": (" + k.latency", ""),
    "mutex blocking": (" + mb)", ")"),
    "blocking after each resumption": ("blocking = resumes * (", "blocking = 1 * ("),
    "own switch-in": ("resumes * k.pendsv + t.n", "(resumes - 1) * k.pendsv + t.n"),
    "own switch-in after a sleep": ("resumes * k.pendsv + t.n", "k.pendsv + t.n"),
    "own suspension": ("t.C + t.susp +", "t.C +"),
    "second switch of a higher job": ("(2 * k.pendsv + k.svc)", "(k.pendsv + k.svc)"),
    "job-end call of a higher job": ("(2 * k.pendsv + k.svc)", "(2 * k.pendsv)"),
    "suspension of a higher job": ("u.C + u.susp +", "u.C +"),
    "switches after a higher job's sleep": ("(u.n_susp + 1) * (2", "(2"),
    "timer interrupts of lower tasks": ("for u in periodic:\n            timer += (2",
                                        "for u in hp + [t]:\n            timer += (2"),
    "deadline alarm": ("timer += (2 if u.D < u.T else 1)", "timer += 1"),
    "wake-up alarm": ("timer += u.n_susp * ceil_div(w + u.D, u.T) if u.n_susp else 0", "pass"),
    "supervisor": ("timer += k.supervisor_alarms * ceil_div(w, k.supervisor_T)", "pass"),
    "empty timer interrupt": ("timer += k.supervisor_alarms *", "timer += 1 *"),
    "device interrupts": ("q.arrivals(w) * q.C", "0"),
    "interrupt jitter": ("ceil_div(w + self.J, self.T)", "ceil_div(w, self.T)"),
    "second error burst": ("self.window) + 1))", "self.window)))"),
}


class EveryTermMatters(unittest.TestCase):
    """Without the term the simulated kernel must exceed the bound, so the simulator tests it.
    Three details are not reached this way and rest on derivation alone: the time of the sleep call
    itself, the drift of wake-up alarms, and the jitter of the error counter reset."""

    @classmethod
    def setUpClass(cls):
        rng = random.Random(SEED)
        cls.cases = [kernel_sim.tight_case(rng) for _ in range(25_000)]
        cls.cases += [kernel_sim.random_case(rng, True) for _ in range(CASES)]
        cls.out = kernel_sim.simulate(cls.cases)

    def violations(self, old, new, stop=None):
        text = Path(core.__file__).read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1 if old else len(text) + 1, old)
        mod = types.ModuleType("core_without_term")
        with mock.patch.dict(sys.modules, {mod.__name__: mod}):
            exec(compile(text.replace(old, new) if old else text, mod.__name__, "exec"), mod.__dict__)
        n = bad = 0
        for case, out in zip(self.cases, self.out):
            s = case["system"]
            s = replace(s, irqs=tuple(mod.Irq(**vars(q)) for q in s.irqs))
            seen = {t.name: o for t, o in zip(s.tasks, out)}
            for r in mod.analyze(s):
                if r.ok:
                    n += 1
                    bad += seen[r.name]["max_response"] > r.R or seen[r.name]["misses"] > 0
            if stop and bad >= stop:
                break
        return n, bad

    def test_complete_equation_holds(self):
        n, bad = self.violations("", "")
        self.assertGreater(n, 50_000)
        self.assertEqual(bad, 0)

    def test_without_each_term_it_does_not(self):
        for name, (old, new) in TERMS.items():
            with self.subTest(name):
                self.assertGreater(self.violations(old, new, stop=1)[1], 0)


def single_alarm(s):
    return replace(s, kernel=replace(s.kernel, supervisor_alarms=1))


class SingleAlarmBuild(unittest.TestCase):
    """KESTREL_EXP_SINGLE_ALARM against the default kernel, both simulated. Never run on hardware.
    The simulator aborts if an event has no timer interrupt armed or pending for it, if a timer
    interrupt leaves a due event unhandled, or if a release is lost."""

    def both(self, cases):
        return kernel_sim.run(cases), kernel_sim.run(cases, single_alarm=True)

    def test_removes_exactly_one_interrupt_per_tick(self):
        rng = random.Random(SEED)
        for a, b in zip(*self.both([kernel_sim.random_case(rng, False) for _ in range(500)])):
            self.assertEqual((a["empty"], b["empty"]), (a["ticks"], 0))
            self.assertEqual(a["alarms"] - b["alarms"], a["ticks"])
            self.assertEqual(a["tasks"], b["tasks"])

    def test_benchmark_rate(self):
        s = replace(model.build(model.load("phase1"), margin=1.0), mutexes=(), irqs=())
        s = replace(s, tasks=tuple(t for t in s.tasks if t.T))
        case = {"system": s, "scripts": [[("R", t.C)] for t in s.tasks],
                "offsets": [0] * len(s.tasks), "irq_offsets": [], "preload": 0}
        a, b = (r[0] for r in self.both_long(case))
        self.assertAlmostEqual(a["alarms"] / a["tasks"][0]["jobs"], 1.2, places=2)
        self.assertAlmostEqual(b["alarms"] / b["tasks"][0]["jobs"], 1.0, places=2)

    @staticmethod
    def both_long(case):
        return [kernel_sim.run([case], 2_000_000, single_alarm=x) for x in (False, True)]

    def test_events_next_to_the_tick(self):
        """Releases, deadlines and wake-ups within 400 cycles of a tick, with the counter moving
        between register accesses inside the interrupt."""
        rng = random.Random(SEED)
        cases = [kernel_sim.boundary_case(rng) for _ in range(6000)]
        a = kernel_sim.run(cases, 82_000)  # does not end on a tick
        b = kernel_sim.run(cases, 82_000, single_alarm=True)
        self.assertEqual([i for i, (x, y) in enumerate(zip(a, b)) if x["ticks"] != y["ticks"]], [])
        self.assertGreater(sum(t["misses"] for x in b for t in x["tasks"]), 1000)
        self.assertLess(sum(x["empty"] for x in b), sum(x["empty"] for x in a))

    def test_stays_below_the_smaller_bound(self):
        rng = random.Random(SEED + 1)
        cases = [kernel_sim.random_case(rng, True) for _ in range(CASES)]
        out = [r["tasks"] for r in kernel_sim.run(cases, single_alarm=True)]
        n, bad = RealScheduler.compare(cases, out, single_alarm)
        self.assertGreater(n, 10000)
        self.assertEqual(bad, 0)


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
            rep = rta_analyze.make_report(name)
            self.assertIs(rep["proven_wcet"], False)
            runs = [rep["nominal"], rep["observed_maxima_no_margin"]]
            runs += [x for r in rep["with_error_interrupts"].values() for x in r.values()]
            for r in runs:
                v = r["verdict"]
                self.assertTrue(v.startswith(("CONDITIONALLY SCHEDULABLE, assuming",
                                              "NOT SHOWN SCHEDULABLE, assuming")), v)
                self.assertIn("observed maximum", v)
                self.assertIn("no WCET is known", v)

    def test_committed_reports_are_current(self):
        self.assertEqual(rta_analyze.main(["report", "--check"]), 0)

    def test_no_recorded_response_above_its_bound(self):
        h = rta_analyze.against_hardware()
        self.assertGreater(h["pairs_checked"], 200)
        self.assertEqual(h["violations"], [])
        s = rta_analyze.against_sweep()
        self.assertEqual((s["predicted_ok_but_missed"], s["response_above_bound"]), (0, 0))

    def test_every_recorded_run_is_used_or_excluded_with_a_reason(self):
        m = model.load("phase1")
        m["spec"]["exec_results"].remove("results/tx_stall_kestrel.json")
        self.assertTrue(any("tx_stall" in d for d in model.check(m)))

    def test_maxima_are_found_in_every_layout(self):
        """Status frames, second readings and per-step sweeps all have to be accounted for."""
        for name, group, path in (("phase1", "overload sweep", "sweep_kestrel_swd.json"),
                                  ("phase1", "overload sweep", "sweep_kestrel.json")):
            m = model.load(name)
            for g in m["spec"]["excluded_runs"]:
                if g["group"] == group:
                    g["pattern"] = r"results/sweep_kestrel_x(?!1\.json).*\.json"
            self.assertTrue(any(path in d for d in model.check(m)), path)
        m = model.load("phase2")
        m["spec"]["exec_results"].remove("results/phase2/F4.json")
        self.assertTrue(any("phase2/F4.json" in d for d in model.check(m)))

    def test_unknown_layout_with_maxima_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "results").mkdir()
            (Path(d) / "results/new.json").write_text('{"runs": [{"control": {"exec_max_us": 200}}]}')
            with mock.patch.object(model, "ROOT", Path(d)), self.assertRaisesRegex(ModelError, "layout"):
                model.recorded_runs(False)

    def test_link_time_of_other_link_jobs_is_not_an_input(self):
        """F5 ran before the receive limit, N4 burns a fixed time. Their other values count."""
        link = next(t for t in model.load("phase2")["derived"]["tasks"] if t["name"] == "link")
        for f in ("results/p2_F5.json", "results/p2_N4.json"):
            self.assertIn(f, model.load("phase2")["spec"]["exec_results"])
            self.assertGreater(model.maxima(f)[0][6], link["exec_max_cyc"])

    def test_exceptions_stand_next_to_the_verdict(self):
        rep = rta_analyze.make_report("phase2")
        self.assertEqual(len(rep["not_shown_schedulable_under"]), 2)
        lines = [x for x in rta_analyze.table(rep).splitlines() if x]
        self.assertTrue(lines[1].startswith("CONDITIONALLY SCHEDULABLE"))
        self.assertTrue(lines[2].startswith("**Not shown schedulable**"))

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
