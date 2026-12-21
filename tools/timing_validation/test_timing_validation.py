#!/usr/bin/env python3
"""Tests of the external timing tools. Every capture here is synthetic."""
from __future__ import annotations

import json
import random
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.timing_validation.metrics import (  # noqa: E402
    compute_external_metrics, extract_pulses, grid_indices)
from tools.timing_validation.parsers import load_capture  # noqa: E402
from tools.timing_validation.reconcile import (  # noqa: E402
    InternalJobRecord, ToleranceConfig, align, job_index, load_internal_jobs,
    reconcile_external_vs_internal)
from tools.timing_validation.synthetic_gen import (  # noqa: E402
    SyntheticScenario, generate_synthetic_bundle)

BASE = SyntheticScenario(seed=7, num_jobs=300)
TOL = ToleranceConfig(min_aligned_pairs=100)


class Case(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.dir = Path(self._dir.name)
        self.addCleanup(self._dir.cleanup)

    def capture(self, sc=BASE, fmt="saleae", edit=None, **metric_args):
        paths = generate_synthetic_bundle(self.dir, sc, formats=(fmt,))
        if edit:
            paths[fmt].write_text(edit(paths[fmt].read_text()))
        cap = load_capture(paths[fmt], sample_rate_hz=sc.sample_rate_hz if fmt == "saleae" else None,
                           channel_map={"CH1": "control_pin", "CH2": "release_pin"})
        args = {"release_channel": "release_pin", "deadline_us": sc.deadline_us, **metric_args}
        ext = compute_external_metrics(cap, task_channel="control_pin", nominal_period_us=1000.0, **args)
        return cap, ext, load_internal_jobs(paths["internal_bin"])

    def reconcile(self, sc=BASE, tol=TOL, **kw):
        cap, ext, jobs = self.capture(sc, **kw)
        pulses = extract_pulses(cap.channels["control_pin"])[0]
        rel = None
        if ext.release_source == "hardware_pin":
            rel = [e.time_s for e in cap.channels["release_pin"] if e.level == 1]
        return reconcile_external_vs_internal(pulses, ext, jobs, releases_s=rel, tolerances=tol)

    def failed(self, rec):
        return sorted(g.name for g in rec.gates if not g.passed)


class Parsing(Case):
    def text(self, content, **kw):
        p = self.dir / "c.csv"
        p.write_text(content)
        return load_capture(p, **kw)

    def test_all_formats_agree(self):
        for fmt in ("saleae", "sigrok", "rigol"):
            with self.subTest(fmt):
                _, ext, _ = self.capture(replace(BASE, num_jobs=100), fmt)
                self.assertEqual(ext.pulse_count, 100)
                self.assertAlmostEqual(ext.clock_drift_vs_nominal_ppm, 250.0, delta=25.0)

    def test_capture_that_starts_inside_a_pulse(self):
        cap = self.text("Time [s],a\n0.0,1\n0.0001,0\n0.001,1\n0.0012,0\n")
        pulses = extract_pulses(cap.channels["a"])[0]
        self.assertEqual([round(p.width_us) for p in pulses], [200])

    def test_time_going_backwards_is_refused(self):
        for text in ("Time [s],a\n0.0,0\n0.9,1\n0.1,0\n", "; x\nTime,a\n0.5,0\n0.4,1\n",
                     "Time(s),CH1(V)\n0.5,0\n0.4,5\n"):
            with self.assertRaisesRegex(ValueError, "backwards"):
                self.text(text)

    def test_non_digital_values_are_refused(self):
        with self.assertRaisesRegex(ValueError, "digital"):
            self.text("Time [s],a\n0.0,0\n0.1,3.3\n")

    def test_sigrok_time_units_and_sample_index(self):
        cap = self.text("; Samplerate: 1 MHz\nMicroseconds,a\n0,0\n5,1\n9,0\n")
        self.assertAlmostEqual(cap.channels["a"][0].time_s, 5e-6)
        cap = self.text("; Samplerate: 1 MHz\n" + "0\n" * 5 + "1\n" * 200 + "0\n" * 10)
        self.assertEqual(round(extract_pulses(cap.channels["D0"])[0][0].width_us), 200)
        self.assertEqual(cap.sample_rate_hz, 1e6)


class Metrics(Case):
    def test_numbering_survives_long_gaps_with_clock_error(self):
        T = 1010e-6  # board clock 1 % slow
        keep = [k for k in range(400) if not 100 <= k < 300]
        self.assertEqual(grid_indices([k * T for k in keep], 1000.0), keep)

    def test_deadline_follows_the_board_clock(self):
        """At -1 % a 995 us real response is later than the deadline, at +1 % 1005 us is not."""
        for ppm, resp_us, misses in ((-10_000, 995, 20), (10_000, 1005, 0)):
            rows, T = ["Time [s],release_pin,control_pin", "0,0,0"], 1000e-6 * (1 + ppm * 1e-6)
            for k in range(20):
                t = 0.001 + k * 2 * T  # every other period, so that long jobs do not overlap
                rows += [f"{t:.9f},1,0", f"{t + 2e-5:.9f},0,1", f"{t + resp_us * 1e-6:.9f},0,0"]
            p = self.dir / "d.csv"
            p.write_text("\n".join(rows) + "\n")
            ext = compute_external_metrics(load_capture(p), task_channel="control_pin",
                                           nominal_period_us=2000.0, deadline_us=1000.0,
                                           release_channel="release_pin")
            self.assertEqual(ext.missed_deadlines, misses, ppm)

    def test_misses_are_unknown_without_a_release_or_miss_pin(self):
        _, ext, _ = self.capture(release_channel=None)
        self.assertIsNone(ext.missed_deadlines)
        self.assertIsNone(ext.response_stats)

    def test_dropped_pulses(self):
        _, ext, _ = self.capture(replace(BASE, dropped_indices=(15, 40, 41)))
        self.assertEqual((ext.anomalies.dropped_edge_events, ext.anomalies.estimated_missing_periods),
                         (2, 3))

    def test_lost_edge_pair_merges_two_pulses(self):
        def edit(text):  # hide one low phase of control_pin
            lines, out, falls, hide = text.splitlines(), [], 0, False
            prev = "0"
            for ln in lines:
                f = ln.split(",")
                if f[1] in "01":
                    falls += prev == "1" and f[1] == "0"
                    hide = falls == 50 and f[1] == "0"
                    prev = f[1]
                    if hide:
                        f[1] = "1"
                out.append(",".join(f))
            return "\n".join(out) + "\n"
        _, ext, _ = self.capture(edit=edit)
        self.assertEqual(ext.anomalies.overlong_pulses, 1)
        self.assertEqual(ext.pulse_count, BASE.num_jobs - 1)

    def test_deadline_miss_seen_on_both_pins(self):
        sc = replace(BASE, deadline_us=800.0, miss_indices=(12, 33))
        _, ext, _ = self.capture(sc, miss_channel="miss_pin")
        self.assertEqual(ext.anomalies.deadline_miss_indices, (12, 33))
        self.assertEqual(ext.anomalies.miss_pin_pulses, 2)


class Reconcile(Case):
    def test_clean_capture_passes(self):
        for ppm in (-10_000.0, 0.0, 250.0, 10_000.0):
            with self.subTest(ppm=ppm):
                rec = self.reconcile(replace(BASE, clock_drift_ppm=ppm))
                self.assertEqual(self.failed(rec), [])
                self.assertAlmostEqual(rec.systematic_exec_offset_us, -1.5, delta=0.3)
                self.assertEqual(rec.aligned_pairs, BASE.num_jobs)

    def test_log_and_capture_may_start_seconds_apart(self):
        rec = self.reconcile(replace(BASE, internal_lead_jobs=5000))
        self.assertEqual(self.failed(rec), [])
        self.assertEqual(rec.lag_jobs, 5001)

    def test_job_number_wrap(self):
        rec = self.reconcile(replace(BASE, first_seq=65400))
        self.assertEqual(self.failed(rec), [])

        def rec_at(seq, flags=0):
            return InternalJobRecord(0, seq, flags, 0, 0, 0, 0)
        self.assertEqual(job_index([rec_at(65534), rec_at(65535, 2), rec_at(0), rec_at(3)]),
                         [65534, 65535, 65537, 65540])
        with self.assertRaises(ValueError):
            job_index([rec_at(5), rec_at(5)])

    def test_a_dropped_pulse_does_not_shift_the_other_pairs(self):
        rec = self.reconcile(replace(BASE, dropped_indices=(150,)))
        self.assertEqual(self.failed(rec), ["signal_integrity", "unmatched_fraction"])
        self.assertLess(rec.exec_residual_max_us, 1.5)

    def test_lost_job_records_do_not_shift_the_other_pairs(self):
        rec = self.reconcile(replace(BASE, lost_records=tuple(range(100, 120))))
        self.assertEqual(self.failed(rec), ["unmatched_fraction"])
        self.assertEqual(rec.unmatched_pulses, 20)
        self.assertLess(rec.exec_residual_max_us, 1.5)

    def test_overrun_keeps_numbering(self):
        rec = self.reconcile(replace(BASE, miss_indices=(120,)))
        self.assertIn("missed_deadlines", self.failed(rec))
        self.assertLess(rec.exec_residual_max_us, 1.5)

    def test_one_wrong_execution_time_is_found(self):
        rec = self.reconcile(replace(BASE, exec_corrupt_indices={25: 6.0}))
        self.assertEqual(self.failed(rec), ["exec_residual_max_us"])

    def test_constant_execution_time_cannot_be_aligned(self):
        flat = {k: 172.0 for k in range(500)}
        self.assertFalse(align({k: 170.0 for k in range(300)}, flat)[1])

    def test_work_marks_make_a_quiet_signal_alignable(self):
        """The marks sent by `kestrel_link.py record --mark`, on nearly constant execution time."""
        sys.path.insert(0, str(ROOT / "host"))
        from kestrel_link import mark_schedule
        rng = random.Random(5)
        exec_us = [170.0 + rng.uniform(-0.3, 0.3) for _ in range(60_000)]
        marks = mark_schedule(60.0)
        for (a, _), (b, _) in zip(marks[::2], marks[1::2]):
            for k in range(int(a * 1000), int(b * 1000)):
                exec_us[k] += 34.0
        log = {k: round(v * 3) / 3 for k, v in enumerate(exec_us)}
        pins = {k - 5000: exec_us[k] - 1.5 + rng.gauss(0, 0.05) for k in range(5000, 50_000)}
        self.assertEqual(align(pins, log), (5000, True))

    def test_clock_error_outside_the_limit(self):
        self.assertIn("clock_drift_ppm", self.failed(self.reconcile(replace(BASE, clock_drift_ppm=22e3))))

    def test_slow_sampling_fails(self):
        rec = self.reconcile(replace(BASE, sample_rate_hz=1e6))
        self.assertIn("sample_period_us", self.failed(rec))

    def test_missing_evidence_fails_instead_of_passing(self):
        rec = self.reconcile(release_channel=None)
        self.assertEqual(self.failed(rec), ["missed_deadlines", "response_residual_p99_us"])
        rec = self.reconcile(tol=ToleranceConfig())
        self.assertEqual(self.failed(rec), ["aligned_pairs"])

    def test_saturated_records_are_not_compared(self):
        cap, ext, jobs = self.capture()
        jobs[10] = replace(jobs[10], flags=0x04, exec_us=21845.0)
        rec = reconcile_external_vs_internal(extract_pulses(cap.channels["control_pin"])[0], ext, jobs,
                                             tolerances=TOL)
        self.assertEqual(rec.saturated_records, 1)
        self.assertLess(rec.exec_residual_max_us, 1.5)

    def test_cli_exit_codes(self):
        cli = str(ROOT / "tools/timing_validation/validate_timing.py")
        gen = subprocess.run([sys.executable, cli, "generate-synthetic", str(self.dir), "--jobs", "200"],
                             capture_output=True, text=True, check=True)
        p = json.loads(gen.stdout)
        cmd = [sys.executable, cli, "reconcile", p["saleae"], p["internal_bin"], "--release-channel",
               "release_pin", "--sample-rate-hz", "24e6", "--fail-on-gate", "--min-pairs"]
        self.assertEqual(subprocess.run([*cmd, "100"], capture_output=True).returncode, 0)
        self.assertEqual(subprocess.run([*cmd, "1000"], capture_output=True).returncode, 1)


if __name__ == "__main__":
    unittest.main()
