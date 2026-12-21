#!/usr/bin/env python3
"""CLI for Kestrel-RT external GPIO timing validation and internal-trace reconciliation.

Subcommands:
  analyze            Parse Saleae/sigrok/Rigol CSV and compute independent external metrics.
  reconcile          Cross-correlate external capture with Kestrel-RT internal binary/JSON logs.
  generate-synthetic Generate deterministic synthetic captures + internal KR stream for testing.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.timing_validation.metrics import compute_external_metrics, extract_pulses
    from tools.timing_validation.parsers import load_capture
    from tools.timing_validation.reconcile import (
        ToleranceConfig,
        load_internal_jobs,
        reconcile_external_vs_internal,
    )
    from tools.timing_validation.synthetic_gen import SyntheticScenario, generate_synthetic_bundle
else:
    from .metrics import compute_external_metrics, extract_pulses
    from .parsers import load_capture
    from .reconcile import ToleranceConfig, load_internal_jobs, reconcile_external_vs_internal
    from .synthetic_gen import SyntheticScenario, generate_synthetic_bundle


def _parse_channel_map(pairs: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in pairs:
        if "=" not in p:
            raise ValueError(f"Expected SRC=DST channel mapping, got: {p}")
        src, dst = p.split("=", 1)
        out[src.strip()] = dst.strip()
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Kestrel-RT External Timing Capture & Validation CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    # --- analyze ---
    pa = sub.add_parser("analyze", help="Compute external timing metrics from logic/scope CSV")
    pa.add_argument("capture", help="Path to Saleae, sigrok, or Rigol CSV")
    pa.add_argument("--format", default="auto", choices=["auto", "saleae", "sigrok", "rigol"])
    pa.add_argument("--task-channel", default="control_pin")
    pa.add_argument("--release-channel", default=None)
    pa.add_argument("--isr-channel", default=None)
    pa.add_argument("--miss-channel", default=None)
    pa.add_argument("--period-us", type=float, default=1000.0)
    pa.add_argument("--deadline-us", type=float, default=1000.0)
    pa.add_argument("--sample-rate-hz", type=float, default=None)
    pa.add_argument("--threshold-v", type=float, default=1.65)
    pa.add_argument("--hysteresis-v", type=float, default=0.2)
    pa.add_argument("--map-channel", action="append", default=[], help="Rename channel SRC=DST")
    pa.add_argument("--json-out", default=None)

    # --- reconcile ---
    pr = sub.add_parser("reconcile", help="Reconcile external CSV capture vs internal Kestrel log")
    pr.add_argument("capture", help="Path to external CSV capture")
    pr.add_argument("internal", help="Path to internal Kestrel .bin or .json job log")
    pr.add_argument("--format", default="auto", choices=["auto", "saleae", "sigrok", "rigol"])
    pr.add_argument("--task-id", type=int, default=0)
    pr.add_argument("--task-channel", default="control_pin")
    pr.add_argument("--release-channel", default=None)
    pr.add_argument("--isr-channel", default=None)
    pr.add_argument("--miss-channel", default=None)
    pr.add_argument("--period-us", type=float, default=1000.0)
    pr.add_argument("--deadline-us", type=float, default=1000.0)
    pr.add_argument("--sample-rate-hz", type=float, default=None)
    pr.add_argument("--threshold-v", type=float, default=1.65)
    pr.add_argument("--hysteresis-v", type=float, default=0.2)
    pr.add_argument("--map-channel", action="append", default=[])
    pr.add_argument("--max-drift-ppm", type=float, default=15_000.0)
    pr.add_argument("--max-residual-p99-us", type=float, default=1.0)
    pr.add_argument("--max-residual-max-us", type=float, default=5.0)
    pr.add_argument("--max-jitter-p2p-us", type=float, default=60.0)
    pr.add_argument("--min-pairs", type=int, default=1000)
    pr.add_argument("--fail-on-gate", action="store_true")
    pr.add_argument("--json-out", default=None)

    # --- generate-synthetic ---
    pg = sub.add_parser("generate-synthetic", help="Generate deterministic synthetic capture bundle")
    pg.add_argument("out_dir", help="Directory for generated CSVs and internal binary stream")
    pg.add_argument("--jobs", type=int, default=100)
    pg.add_argument("--seed", type=int, default=20260115)
    pg.add_argument("--drift-ppm", type=float, default=250.0)
    pg.add_argument("--drop", type=int, action="append", default=[], help="Job index to drop")
    pg.add_argument("--miss", type=int, action="append", default=[], help="Job index to overrun")

    args = ap.parse_args(argv)

    if args.cmd == "generate-synthetic":
        sc = SyntheticScenario(
            seed=args.seed,
            num_jobs=args.jobs,
            clock_drift_ppm=args.drift_ppm,
            dropped_indices=tuple(args.drop),
            miss_indices=tuple(args.miss),
        )
        written = generate_synthetic_bundle(args.out_dir, sc)
        print(json.dumps({k: str(v) for k, v in written.items()}, indent=2))
        return 0

    ch_map = _parse_channel_map(args.map_channel)
    cap = load_capture(
        args.capture,
        fmt=args.format,
        sample_rate_hz=args.sample_rate_hz,
        threshold_v=args.threshold_v,
        hysteresis_v=args.hysteresis_v,
        channel_map=ch_map or None,
    )
    ext_rep = compute_external_metrics(
        cap,
        task_channel=args.task_channel,
        nominal_period_us=args.period_us,
        deadline_us=args.deadline_us,
        release_channel=args.release_channel,
        isr_channel=args.isr_channel,
        miss_channel=args.miss_channel,
    )

    if args.cmd == "analyze":
        payload = asdict(ext_rep)
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(payload, indent=2))
        return 0

    # reconcile
    pulses, _, _ = extract_pulses(cap.channels[args.task_channel])
    releases = None
    if args.release_channel:
        releases = [e.time_s for e in cap.channels[args.release_channel] if e.level == 1]
    int_jobs = load_internal_jobs(args.internal, task_id=args.task_id)
    tol = ToleranceConfig(
        max_clock_drift_ppm=args.max_drift_ppm,
        max_exec_residual_p99_us=args.max_residual_p99_us,
        max_exec_residual_max_us=args.max_residual_max_us,
        max_period_jitter_p2p_us=args.max_jitter_p2p_us,
        min_aligned_pairs=args.min_pairs,
    )
    rec = reconcile_external_vs_internal(pulses, ext_rep, int_jobs, releases_s=releases, tolerances=tol)
    payload = {"external": asdict(ext_rep), "reconciliation": asdict(rec)}
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2))
    if args.fail_on_gate and not rec.all_gates_passed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
