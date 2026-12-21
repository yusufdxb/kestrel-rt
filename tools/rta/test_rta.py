#!/usr/bin/env python3
"""Regression tests for Kestrel-RT Fixed-Priority RTA & Schedulability Analyzer."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.rta.models import (  # noqa: E402
    IrqSpec,
    MutexSpec,
    OverheadSpec,
    SystemModel,
    TaskSpec,
    apply_results_override,
    load_model,
)
from tools.rta.rta_analyze import (  # noqa: E402
    analyze_system,
    audsley_opa,
    compute_breakdown_factor,
    compute_ipcp_blocking,
    hyperbolic_product,
    irq_arrivals_in_window,
    liu_layland_bound,
    sensitivity_sweep,
    storm_sweep,
    verify_hardware_sweep,
)

TASKSETS_DIR = REPO_ROOT / "tools" / "rta" / "tasksets"


class TestTextbookRta(unittest.TestCase):
    """Verify exact RTA against classic Lehoczky / Joseph & Pandya / Audsley textbook cases."""

    def test_joseph_pandya_classic_exact_response_times(self) -> None:
        # Classic 3-task RM example (Burns & Wellings / Audsley et al. 1993):
        #   T1: C=3, T=7, D=7, prio=3  -> R1 = 3
        #   T2: C=3, T=12, D=12, prio=2 -> R2 = 3 + ceil(6/7)*3 = 6
        #   T3: C=5, T=20, D=20, prio=1 -> w0=5, w1=5+3+3=11, w2=5+6+3=14, w3=5+6+6=17, w4=5+9+6=20 -> R3 = 20
        # Total U = 3/7 + 3/12 + 5/20 = 0.9286 > L&L(3)=0.7798, yet EXACTLY schedulable!
        model = SystemModel(
            name="textbook_3task",
            description="Classic 3-task exact fixed-point RTA",
            clock_hz=1_000_000,
            tasks=(
                TaskSpec(name="T1", priority=3, period_cyc=7, deadline_cyc=7, wcet_cyc=3),
                TaskSpec(name="T2", priority=2, period_cyc=12, deadline_cyc=12, wcet_cyc=3),
                TaskSpec(name="T3", priority=1, period_cyc=20, deadline_cyc=20, wcet_cyc=5),
            ),
        )
        rep = analyze_system(model)
        self.assertFalse(rep.liu_layland_pass)
        self.assertTrue(rep.all_schedulable)
        by_name = {t.name: t for t in rep.tasks}
        self.assertEqual(by_name["T1"].response_cyc, 3)
        self.assertEqual(by_name["T2"].response_cyc, 6)
        self.assertEqual(by_name["T3"].response_cyc, 20)
        self.assertAlmostEqual(rep.liu_layland_bound, 3 * (2 ** (1 / 3) - 1), places=6)

    def test_lehoczky_boundary_unschedulable_detection(self) -> None:
        # Increase T3 WCET from 5 to 6 in the classic 3-task set -> T3 misses D=20.
        model = SystemModel(
            name="textbook_3task_miss",
            description="T3 exceeds D=20",
            clock_hz=1_000_000,
            tasks=(
                TaskSpec(name="T1", priority=3, period_cyc=7, deadline_cyc=7, wcet_cyc=3),
                TaskSpec(name="T2", priority=2, period_cyc=12, deadline_cyc=12, wcet_cyc=3),
                TaskSpec(name="T3", priority=1, period_cyc=20, deadline_cyc=20, wcet_cyc=6),
            ),
        )
        rep = analyze_system(model)
        self.assertFalse(rep.all_schedulable)
        by_name = {t.name: t for t in rep.tasks}
        self.assertTrue(by_name["T1"].schedulable)
        self.assertTrue(by_name["T2"].schedulable)
        self.assertFalse(by_name["T3"].schedulable)
        self.assertGreater(by_name["T3"].response_cyc or 999, 20)

    def test_divergence_when_hp_utilization_exceeds_one(self) -> None:
        # When U_hp(L) >= 1, the fixed-point recurrence for L strictly diverges (no finite R_L).
        model = SystemModel(
            name="overload_diverge",
            description="U_hp(L) > 1 causes lowest-priority task response to diverge",
            clock_hz=1_000_000,
            tasks=(
                TaskSpec(name="H1", priority=3, period_cyc=10, deadline_cyc=10, wcet_cyc=6),
                TaskSpec(name="H2", priority=2, period_cyc=10, deadline_cyc=10, wcet_cyc=5),
                TaskSpec(name="L", priority=1, period_cyc=20, deadline_cyc=20, wcet_cyc=2),
            ),
        )
        rep = analyze_system(model)
        self.assertFalse(rep.all_schedulable)
        by_name = {t.name: t for t in rep.tasks}
        self.assertTrue(by_name["H1"].schedulable)
        self.assertEqual(by_name["H1"].response_cyc, 6)
        # H2 converges past its deadline (w=5 -> 11 -> 17 > D=10) since U_hp(H2) = 0.6 < 1.
        self.assertFalse(by_name["H2"].schedulable)
        self.assertTrue(by_name["H2"].converged)
        self.assertEqual(by_name["H2"].response_cyc, 17)
        # L diverges because U_hp(L) = 1.1 > 1.0.
        self.assertFalse(by_name["L"].schedulable)
        self.assertFalse(by_name["L"].converged)
        self.assertIsNone(by_name["L"].response_cyc)

    def test_release_jitter_exact_rta(self) -> None:
        # Audsley et al. (1993) release jitter: R_i = J_i + w_i, where hp interference uses (w + J_j).
        # H: C=2, T=10, D=10, J=4 -> R_H = 2 + 4 = 6
        # L: C=3, T=20, D=20, J=0 -> w0=3, w1=3 + ceil((3+4)/10)*2 = 5, w2=3 + ceil((5+4)/10)*2 = 5 -> R_L = 5
        # With J_H=6: w0=3, w1=3+ceil(9/10)*2=5, w2=3+ceil(11/10)*2=7, w3=3+ceil(13/10)*2=7 -> R_L = 7!
        model = SystemModel(
            name="jitter_test",
            description="Release jitter induces extra higher-priority preemption",
            clock_hz=1_000_000,
            tasks=(
                TaskSpec(name="H", priority=2, period_cyc=10, deadline_cyc=10, wcet_cyc=2, jitter_cyc=6),
                TaskSpec(name="L", priority=1, period_cyc=20, deadline_cyc=20, wcet_cyc=3, jitter_cyc=0),
            ),
        )
        rep = analyze_system(model)
        by_name = {t.name: t for t in rep.tasks}
        self.assertEqual(by_name["H"].response_cyc, 8)
        self.assertEqual(by_name["L"].response_cyc, 7)

    def test_audsley_opa_finds_dm_when_rm_fails(self) -> None:
        # Constrained deadline D < T: RM assigns T1 (T=10, D=10, C=4) above T2 (T=20, D=5, C=4),
        # which makes T2 miss (R2 = 8 > 5). Audsley OPA assigns T2 above T1 -> BOTH schedulable!
        model_rm = SystemModel(
            name="rm_fails_dm_passes",
            description="Constrained deadline where RM fails but OPA succeeds",
            clock_hz=1_000_000,
            tasks=(
                TaskSpec(name="T1", priority=2, period_cyc=10, deadline_cyc=10, wcet_cyc=4),
                TaskSpec(name="T2", priority=1, period_cyc=20, deadline_cyc=5, wcet_cyc=4),
            ),
        )
        rep_rm = analyze_system(model_rm)
        self.assertFalse(rep_rm.all_schedulable)
        feasible, order = audsley_opa(model_rm)
        self.assertTrue(feasible)
        self.assertEqual(order, ["T2", "T1"])

    def test_hyperbolic_and_liu_layland_bounds(self) -> None:
        self.assertAlmostEqual(liu_layland_bound(1), 1.0, places=6)
        self.assertAlmostEqual(liu_layland_bound(2), 2 * (2 ** 0.5 - 1), places=6)
        # prod(U_i + 1) <= 2 allows U > L&L for skewed utilizations
        self.assertLessEqual(hyperbolic_product([0.5, 0.3]), 2.0)


class TestIpcpBlockingAndIrqs(unittest.TestCase):
    """Test IPCP priority-ceiling blocking, plain-mutex inversion, and burst-bounded ISRs."""

    def test_ipcp_blocking_only_from_lower_prio_with_ceiling_ge_self(self) -> None:
        tasks = (
            TaskSpec(name="T_top", priority=7, period_cyc=100, deadline_cyc=100, wcet_cyc=10),
            TaskSpec(name="T_hi", priority=5, period_cyc=100, deadline_cyc=100, wcet_cyc=10),
            TaskSpec(name="T_med", priority=4, period_cyc=100, deadline_cyc=100, wcet_cyc=10),
            TaskSpec(name="T_lo", priority=2, period_cyc=100, deadline_cyc=100, wcet_cyc=10),
        )
        # Mutex m1 has ceiling=5 (shared by T_hi and T_lo).
        # T_top (prio 7 > ceiling 5) must suffer ZERO blocking.
        # T_hi (prio 5) and T_med (prio 4) suffer blocking from T_lo's CS (15 cyc).
        # T_lo (lowest prio) suffers ZERO blocking.
        m1 = MutexSpec(
            name="m1",
            protocol="ceiling",
            ceiling_priority=5,
            critical_sections_cyc={"T_hi": 5, "T_lo": 15},
        )
        self.assertEqual(compute_ipcp_blocking(tasks[0], tasks, (m1,))[0], 0)
        self.assertEqual(compute_ipcp_blocking(tasks[1], tasks, (m1,))[0], 15)
        self.assertEqual(compute_ipcp_blocking(tasks[2], tasks, (m1,))[0], 15)
        self.assertEqual(compute_ipcp_blocking(tasks[3], tasks, (m1,))[0], 0)

    def test_plain_mutex_shows_priority_inversion_vs_ipcp(self) -> None:
        m_ipcp = load_model(TASKSETS_DIR / "kestrel_inversion.json")
        rep_ipcp = analyze_system(m_ipcp)
        h_ipcp = next(t for t in rep_ipcp.tasks if t.name == "H")
        # IPCP bounds H blocking to ~1000 us + kernel blocking (~1018 us)
        self.assertAlmostEqual(h_ipcp.blocking_mutex_cyc / 48.0, 1000.0, places=1)
        self.assertLess(h_ipcp.response_us or 99999, 1500.0)

        # Switch m_res to plain protocol: M (5050 us) + comms (790 us) invert H!
        plain_mutex = replace(m_ipcp.mutexes[0], protocol="plain")
        m_plain = replace(m_ipcp, mutexes=(plain_mutex,))
        rep_plain = analyze_system(m_plain)
        h_plain = next(t for t in rep_plain.tasks if t.name == "H")
        self.assertGreater(h_plain.blocking_mutex_cyc / 48.0, 6000.0)
        self.assertGreater((h_plain.response_us or 0), (h_ipcp.response_us or 0) + 5000.0)

    def test_burst_bounded_storm_guard_irq_monotonicity(self) -> None:
        # SCI1 ERI storm guard: 32 errors at 480 cyc spacing per 960,000 cyc (20 ms) mute window
        irq = IrqSpec(
            name="sci1_eri_storm_guarded",
            nvic_priority=2,
            wcet_cyc=200,
            min_interarrival_cyc=480,
            burst_count=32,
            burst_window_cyc=960_000,
        )
        self.assertEqual(irq_arrivals_in_window(irq, 1), 1)
        self.assertEqual(irq_arrivals_in_window(irq, 480 * 10), 10)
        self.assertEqual(irq_arrivals_in_window(irq, 480 * 32), 32)
        self.assertEqual(irq_arrivals_in_window(irq, 48_000), 32)  # 1 ms: capped at 32!
        self.assertEqual(irq_arrivals_in_window(irq, 960_000), 32)  # end of mute window
        self.assertEqual(irq_arrivals_in_window(irq, 960_001), 33)  # next burst begins
        self.assertEqual(irq_arrivals_in_window(irq, 960_000 * 2), 64)
        # Verify strict monotonicity across window boundary
        prev = 0
        for w in [1, 480, 481, 15_360, 48_000, 959_999, 960_000, 960_001, 960_480, 1_920_000]:
            cur = irq_arrivals_in_window(irq, w)
            self.assertGreaterEqual(cur, prev)
            prev = cur


class TestKestrelTaskSets(unittest.TestCase):
    """Verify Kestrel-RT Phase 1, Phase 2, storm, and hardware sweep models."""

    def test_phase1_schedulable_and_upper_bounds_hardware(self) -> None:
        model = load_model(TASKSETS_DIR / "kestrel_phase1.json")
        rep = analyze_system(model)
        self.assertTrue(rep.all_schedulable)
        self.assertTrue(rep.critical_schedulable)
        self.assertLess(rep.utilization_total, 0.55)
        self.assertIn("logger", rep.aperiodic_tasks)

        # Every predicted RTA bound must upper-bound the measured hardware maximum response time
        for t in rep.tasks:
            self.assertIsNotNone(t.response_us)
            self.assertIsNotNone(t.measured_resp_max_us)
            self.assertGreaterEqual(t.response_us, t.measured_resp_max_us)
            self.assertGreater(t.slack_us or 0.0, 0.0)

        # Sensitivity: Phase 1 must survive up to 2.0x WCET scaling
        sens = sensitivity_sweep(model)
        self.assertGreater(sens["breakdown_factor_all_periodic"], 2.0)
        self.assertGreater(sens["breakdown_factor_critical_only"], 3.0)
        for pt in sens["points"]:
            self.assertTrue(pt["all_schedulable"], f"Phase 1 unexpectedly failed at {pt['wcet_scale']}x")

    def test_phase2_nominal_flood_and_f12_break_storm(self) -> None:
        model = load_model(TASKSETS_DIR / "kestrel_phase2.json")
        rep = analyze_system(model)
        self.assertTrue(rep.all_schedulable)
        self.assertTrue(rep.critical_schedulable)
        by_name = {t.name: t for t in rep.tasks}
        self.assertIn("link", by_name)
        self.assertEqual(by_name["link"].priority, 4)

        # Every predicted bound upper-bounds hardware envelope max across B1/FF5/soak_p2
        for t in rep.tasks:
            self.assertIsNotNone(t.response_us)
            self.assertIsNotNone(t.measured_resp_max_us)
            self.assertGreaterEqual(t.response_us, t.measured_resp_max_us)

        # Critical tasks must survive 2.0x scaling even under F5 flood envelope
        sens = sensitivity_sweep(model)
        self.assertGreater(sens["breakdown_factor_all_periodic"], 1.5)
        self.assertGreater(sens["breakdown_factor_critical_only"], 2.5)
        pt_2x = next(p for p in sens["points"] if p["wcet_scale"] == 2.0)
        self.assertTrue(pt_2x["critical_schedulable"])

        # Enable F12 break-line storm-guarded SCI1 ERI: all periodic tasks must remain schedulable
        irqs_f12 = tuple(
            replace(i, enabled=True) if i.name == "sci1_eri_storm_guarded" else i
            for i in model.interrupts
        )
        rep_f12 = analyze_system(replace(model, interrupts=irqs_f12))
        self.assertTrue(rep_f12.all_schedulable)
        self.assertTrue(rep_f12.critical_schedulable)

    def test_storm_overload_degradation(self) -> None:
        model = load_model(TASKSETS_DIR / "kestrel_phase1.json")
        rows = storm_sweep(model)
        by_hz = {r["storm_hz"]: r for r in rows}
        # Hardware passed 0..300 kHz with 0 misses; model agrees
        self.assertTrue(by_hz[0]["all_schedulable"])
        self.assertTrue(by_hz[300_000]["all_schedulable"])
        # At 400 kHz, lower-priority tasks fail while control stays protected
        self.assertFalse(by_hz[400_000]["all_schedulable"])
        self.assertNotIn("control", by_hz[400_000]["failing_tasks"])
        # At 500 kHz, total overload causes control to miss as well
        self.assertIn("control", by_hz[500_000]["failing_tasks"])

    def test_hardware_sweep_zero_false_safe(self) -> None:
        model = load_model(TASKSETS_DIR / "kestrel_phase1.json")
        sw = verify_hardware_sweep(model, REPO_ROOT / "results" / "sweep_kestrel.json")
        self.assertEqual(sw["steps_checked"], 11)
        self.assertEqual(sw["false_safe_predictions"], 0)

    def test_results_overlay_live_files(self) -> None:
        base_p1 = load_model(TASKSETS_DIR / "kestrel_phase1.json")
        ov_p1 = apply_results_override(base_p1, REPO_ROOT / "results" / "cmp_kestrel_v2.json")
        rep_p1 = analyze_system(ov_p1)
        self.assertTrue(rep_p1.all_schedulable)

        base_p2 = load_model(TASKSETS_DIR / "kestrel_phase2.json")
        ov_p2 = apply_results_override(
            base_p2, REPO_ROOT / "results" / "phase2" / "soak_p2.json", use_soak_after=True
        )
        rep_p2 = analyze_system(ov_p2)
        self.assertTrue(rep_p2.all_schedulable)

    def test_breakdown_factor_precision(self) -> None:
        # Single task: C=25, T=100, D=100, no overhead -> exact breakdown factor = 4.0
        model = SystemModel(
            name="single_task",
            description="Exact alpha* check",
            clock_hz=1_000_000,
            tasks=(TaskSpec(name="T1", priority=1, period_cyc=100, deadline_cyc=100, wcet_cyc=25),),
        )
        alpha = compute_breakdown_factor(model)
        self.assertAlmostEqual(alpha, 4.0, delta=0.01)

    def test_cli_smoke(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "tools" / "rta" / "rta_analyze.py"),
                "--model",
                str(TASKSETS_DIR / "kestrel_phase2.json"),
                "--sensitivity",
                "--fail-unschedulable",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(proc.stdout)
        self.assertTrue(parsed["report"]["all_schedulable"])
        self.assertTrue(parsed["audsley_opa"]["feasible"])
        self.assertIn("sensitivity", parsed)


if __name__ == "__main__":
    unittest.main()
