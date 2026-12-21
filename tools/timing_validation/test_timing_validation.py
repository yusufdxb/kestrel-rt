#!/usr/bin/env python3
"""Unit and end-to-end verification tests for external timing capture & validation tooling."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.timing_validation.metrics import compute_external_metrics, extract_pulses  # noqa: E402
from tools.timing_validation.parsers import load_capture, parse_sigrok_csv  # noqa: E402
from tools.timing_validation.reconcile import (  # noqa: E402
    ToleranceConfig,
    load_internal_jobs,
    reconcile_external_vs_internal,
)
from tools.timing_validation.synthetic_gen import (  # noqa: E402
    SyntheticScenario,
    generate_synthetic_bundle,
)


class TestExternalTimingValidation(unittest.TestCase):
    """End-to-end tests using deterministic synthetic captures (not hardware data)."""

    def test_nominal_saleae_sigrok_rigol_all_pass_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sc = SyntheticScenario(
                seed=101,
                num_jobs=80,
                clock_drift_ppm=320.0,
                gpio_syscall_offset_us=-10.5,
            )
            bundle = generate_synthetic_bundle(td, sc, formats=("saleae", "sigrok", "rigol"))
            int_jobs = load_internal_jobs(bundle["internal_bin"], task_id=0)
            self.assertEqual(len(int_jobs), 80)

            for fmt_key, ch_map in [
                ("saleae", None),
                ("sigrok", None),
                ("rigol", {"CH1": "control_pin", "CH2": "release_pin"}),
            ]:
                cap = load_capture(bundle[fmt_key], fmt="auto", channel_map=ch_map)
                ext = compute_external_metrics(
                    cap,
                    task_channel="control_pin",
                    nominal_period_us=1000.0,
                    deadline_us=1000.0,
                    release_channel="release_pin",
                    isr_channel="isr_pin" if fmt_key != "rigol" else None,
                    miss_channel="miss_pin" if fmt_key != "rigol" else None,
                )
                self.assertEqual(ext.pulse_count, 80, f"format={fmt_key}")
                self.assertEqual(ext.missed_deadlines, 0, f"format={fmt_key}")
                self.assertEqual(ext.anomalies.dropped_edge_events, 0, f"format={fmt_key}")
                self.assertAlmostEqual(ext.clock_drift_vs_nominal_ppm or 0.0, 320.0, delta=25.0)
                if fmt_key != "rigol":
                    self.assertIsNotNone(ext.isr_stats)
                    self.assertAlmostEqual(ext.isr_stats.p50_us, 9.0, delta=0.5)

                pulses, _, _ = extract_pulses(cap.channels["control_pin"])
                rec = reconcile_external_vs_internal(pulses, ext, int_jobs)
                self.assertTrue(rec.all_gates_passed, f"format={fmt_key} gates={rec.gates}")
                self.assertEqual(rec.best_lag_jobs, 0)
                self.assertGreater(rec.correlation_r, 0.95)
                self.assertAlmostEqual(rec.systematic_exec_offset_us, -10.5, delta=1.2)
                self.assertLess(rec.exec_residual_max_us, 3.0)

    def test_clock_skew_gate_failure_detected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Inject +22,000 ppm (+2.2%) skew, exceeding 15,000 ppm HOCO tolerance gate
            sc = SyntheticScenario(seed=202, num_jobs=60, clock_drift_ppm=22_000.0)
            bundle = generate_synthetic_bundle(td, sc, formats=("saleae",))
            cap = load_capture(bundle["saleae"])
            ext = compute_external_metrics(
                cap,
                task_channel="control_pin",
                nominal_period_us=1000.0,
                deadline_us=1000.0,
                release_channel="release_pin",
            )
            self.assertAlmostEqual(ext.clock_drift_vs_nominal_ppm or 0.0, 22_000.0, delta=50.0)
            pulses, _, _ = extract_pulses(cap.channels["control_pin"])
            int_jobs = load_internal_jobs(bundle["internal_bin"], task_id=0)
            rec = reconcile_external_vs_internal(
                pulses, ext, int_jobs, tolerances=ToleranceConfig(max_clock_drift_ppm=15_000.0)
            )
            self.assertFalse(rec.all_gates_passed)
            drift_gate = next(g for g in rec.gates if g.name == "clock_drift_ppm")
            self.assertFalse(drift_gate.passed)

    def test_dropped_edge_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Drop single pulse at 15 and two consecutive pulses at 40, 41
            sc = SyntheticScenario(seed=303, num_jobs=70, dropped_indices=(15, 40, 41))
            bundle = generate_synthetic_bundle(td, sc, formats=("saleae",))
            cap = load_capture(bundle["saleae"])
            ext = compute_external_metrics(
                cap,
                task_channel="control_pin",
                nominal_period_us=1000.0,
                deadline_us=1000.0,
                release_channel="release_pin",
            )
            self.assertEqual(ext.pulse_count, 67)
            self.assertEqual(ext.anomalies.dropped_edge_events, 2)
            self.assertEqual(ext.anomalies.estimated_missing_periods, 3)

            pulses, _, _ = extract_pulses(cap.channels["control_pin"])
            int_jobs = load_internal_jobs(bundle["internal_bin"], task_id=0)
            rec = reconcile_external_vs_internal(pulses, ext, int_jobs)
            self.assertFalse(rec.all_gates_passed)
            drop_gate = next(g for g in rec.gates if g.name == "dropped_edges")
            self.assertFalse(drop_gate.passed)

    def test_deadline_miss_detection_both_width_and_miss_pin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Constrained deadline D=800 us within T=1000 us -> exact indices (12, 33) without skipping
            sc = SyntheticScenario(
                seed=404, num_jobs=50, nominal_period_us=1000.0, deadline_us=800.0, miss_indices=(12, 33)
            )
            bundle = generate_synthetic_bundle(td, sc, formats=("saleae",))
            cap = load_capture(bundle["saleae"])
            ext = compute_external_metrics(
                cap,
                task_channel="control_pin",
                nominal_period_us=1000.0,
                deadline_us=800.0,
                release_channel="release_pin",
                miss_channel="miss_pin",
            )
            self.assertEqual(ext.missed_deadlines, 2)
            self.assertEqual(ext.anomalies.miss_pin_pulses, 2)
            self.assertEqual(ext.anomalies.deadline_miss_indices, (12, 33))

            pulses, _, _ = extract_pulses(cap.channels["control_pin"])
            int_jobs = load_internal_jobs(bundle["internal_bin"], task_id=0)
            rec = reconcile_external_vs_internal(pulses, ext, int_jobs)
            self.assertFalse(rec.all_gates_passed)
            self.assertEqual(rec.internal_misses, 2)
            self.assertEqual(rec.external_misses, 2)
            miss_gate = next(g for g in rec.gates if g.name == "missed_deadlines")
            self.assertFalse(miss_gate.passed)

    def test_period_overrun_triggers_skip_and_miss(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Full period overrun (D=T=1000 us, exec > 1000 us): next release (13) is skipped
            sc = SyntheticScenario(
                seed=405, num_jobs=40, nominal_period_us=1000.0, deadline_us=1000.0, miss_indices=(12,)
            )
            bundle = generate_synthetic_bundle(td, sc, formats=("saleae",))
            cap = load_capture(bundle["saleae"])
            ext = compute_external_metrics(
                cap,
                task_channel="control_pin",
                nominal_period_us=1000.0,
                deadline_us=1000.0,
                release_channel="release_pin",
                miss_channel="miss_pin",
            )
            self.assertEqual(ext.pulse_count, 39)  # job 13 skipped due to job 12 overrun
            self.assertEqual(ext.missed_deadlines, 1)
            self.assertEqual(ext.anomalies.dropped_edge_events, 1)
            self.assertEqual(ext.anomalies.estimated_missing_periods, 1)

    def test_lag_alignment_and_exec_discrepancy_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Internal stream leads external capture by 7 jobs -> lag finder must lock onto +7
            sc = SyntheticScenario(
                seed=505,
                num_jobs=90,
                internal_lead_jobs=7,
                exec_corrupt_indices={25: 42.0},  # 42 us external-only discrepancy
            )
            bundle = generate_synthetic_bundle(td, sc, formats=("saleae",))
            cap = load_capture(bundle["saleae"])
            ext = compute_external_metrics(
                cap,
                task_channel="control_pin",
                nominal_period_us=1000.0,
                deadline_us=1000.0,
                release_channel="release_pin",
            )
            pulses, _, _ = extract_pulses(cap.channels["control_pin"])
            int_jobs = load_internal_jobs(bundle["internal_bin"], task_id=0)
            self.assertEqual(len(int_jobs), 97)
            rec = reconcile_external_vs_internal(pulses, ext, int_jobs)
            self.assertEqual(rec.best_lag_jobs, 7)
            self.assertFalse(rec.all_gates_passed)
            max_res_gate = next(g for g in rec.gates if g.name == "exec_residual_max_us")
            self.assertFalse(max_res_gate.passed)
            self.assertGreater(rec.exec_residual_max_us, 35.0)

    def test_sigrok_headerless_sample_rate_and_grid_estimation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Raw sigrok export without Time column (1 MHz sample rate -> 1 us/sample)
            csv_path = Path(td) / "raw_sigrok.csv"
            lines = ["; Samplerate: 1 MHz"]
            for period in range(5):
                # 200 samples HIGH (200 us), 800 samples LOW (800 us) -> 1000 us period
                lines.extend(["1"] * 200)
                lines.extend(["0"] * 800)
            csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            cap = parse_sigrok_csv(csv_path, channel_map={"D0": "control_pin"})
            ext = compute_external_metrics(
                cap,
                task_channel="control_pin",
                nominal_period_us=1000.0,
                deadline_us=1000.0,
            )
            self.assertEqual(ext.release_source, "estimated_nominal_grid")
            self.assertEqual(ext.pulse_count, 5)
            self.assertAlmostEqual(ext.exec_stats.p50_us, 200.0, places=3)
            self.assertAlmostEqual(ext.period_stats.p50_us, 1000.0, places=3)
            self.assertEqual(ext.missed_deadlines, 0)

    def test_cli_end_to_end_pass_and_fail_exit_codes(self) -> None:
        cli = str(REPO_ROOT / "tools" / "timing_validation" / "validate_timing.py")
        with tempfile.TemporaryDirectory() as td:
            # 1. Generate clean synthetic bundle
            gen = subprocess.run(
                [sys.executable, cli, "generate-synthetic", td, "--jobs", "40", "--drift-ppm", "150"],
                capture_output=True,
                text=True,
                check=True,
            )
            paths = json.loads(gen.stdout)

            # 2. Reconcile clean bundle -> exit 0
            ok_proc = subprocess.run(
                [
                    sys.executable,
                    cli,
                    "reconcile",
                    paths["saleae"],
                    paths["internal_bin"],
                    "--release-channel",
                    "release_pin",
                    "--fail-on-gate",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            res_ok = json.loads(ok_proc.stdout)
            self.assertTrue(res_ok["reconciliation"]["all_gates_passed"])

            # 3. Tight drift limit (50 ppm < 150 ppm) -> exit 1
            fail_proc = subprocess.run(
                [
                    sys.executable,
                    cli,
                    "reconcile",
                    paths["saleae"],
                    paths["internal_bin"],
                    "--release-channel",
                    "release_pin",
                    "--max-drift-ppm",
                    "50",
                    "--fail-on-gate",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(fail_proc.returncode, 1)
            res_fail = json.loads(fail_proc.stdout)
            self.assertFalse(res_fail["reconciliation"]["all_gates_passed"])


if __name__ == "__main__":
    unittest.main()
