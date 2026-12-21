"""Reconcile external GPIO logic-analyzer captures against Kestrel-RT internal DWT/GPT logs."""

from __future__ import annotations

import json
import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .metrics import ExternalMetricsReport, Pulse, percentile_sorted

TICK_HZ = 48_000_000.0
KR_MAGIC = b"KR"
KR_VERSION = 1
KF_JOBS = 0x03


@dataclass(frozen=True)
class InternalJobRecord:
    """Single Kestrel-RT internal job record (12-byte job_record_t from trace/trace.h)."""

    task_id: int
    seq: int
    flags: int
    release_lat_us: float
    start_lat_us: float
    exec_us: float
    response_us: float

    @property
    def missed_deadline(self) -> bool:
        return (self.flags & 0x01) != 0


@dataclass(frozen=True)
class ToleranceConfig:
    """Pass/fail verification gates for external-vs-internal timing reconciliation."""

    max_clock_drift_ppm: float = 15_000.0  # RA4M1 HOCO spec is ~+-1.0% (10,000 ppm) + margin
    max_exec_residual_p99_us: float = 5.0  # p99 |C_ext - C_int - offset|
    max_exec_residual_max_us: float = 15.0  # max |C_ext - C_int - offset|
    max_systematic_offset_us: float = 25.0  # Allowed fixed GPIO toggle + job-end syscall delta
    max_period_jitter_p2p_us: float = 60.0  # Max peak-to-peak period jitter
    max_missed_deadlines: int = 0
    max_dropped_edges: int = 0


@dataclass(frozen=True)
class GateResult:
    """Individual tolerance gate pass/fail outcome."""

    name: str
    passed: bool
    observed: float
    limit: float
    unit: str
    detail: str


@dataclass(frozen=True)
class ReconciliationReport:
    """Full cross-correlation and tolerance-gate report comparing external vs internal timing."""

    aligned_pairs: int
    best_lag_jobs: int
    correlation_r: float
    clock_drift_ppm: float
    systematic_exec_offset_us: float
    exec_residual_mean_us: float
    exec_residual_p95_us: float
    exec_residual_p99_us: float
    exec_residual_max_us: float
    internal_exec_p50_us: float
    internal_exec_p99_us: float
    internal_exec_max_us: float
    external_exec_p50_us: float
    external_exec_p99_us: float
    external_exec_max_us: float
    internal_misses: int
    external_misses: int
    all_gates_passed: bool
    gates: tuple[GateResult, ...]


def crc16_ccitt(data: bytes, crc: int = 0xFFFF) -> int:
    """CRC-16/CCITT-FALSE matching trace/crc16.c and host/kestrel_link.py."""
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if (crc & 0x8000) else (crc << 1) & 0xFFFF
    return crc


def decode_kestrel_bin_jobs(raw: bytes, *, task_id: int = 0) -> list[InternalJobRecord]:
    """Decode KF_JOBS frames from a raw Kestrel-RT binary stream into InternalJobRecord objects."""
    buf = bytearray(raw)
    jobs: list[InternalJobRecord] = []
    pos = 0
    n = len(buf)
    while pos < n:
        idx = buf.find(KR_MAGIC, pos)
        if idx < 0 or idx + 8 > n:
            break
        ver, ftype, _seq, ln = struct.unpack_from("<BBHH", buf, idx + 2)
        if ver != KR_VERSION or ln > 480 or idx + 10 + ln > n:
            pos = idx + 2
            continue
        body = bytes(buf[idx + 2 : idx + 8 + ln])
        (rx_crc,) = struct.unpack_from("<H", buf, idx + 8 + ln)
        if crc16_ccitt(body) != rx_crc:
            pos = idx + 2
            continue
        if ftype == KF_JOBS:
            payload = buf[idx + 8 : idx + 8 + ln]
            for off in range(0, len(payload) - 11, 12):
                tid, flags, jseq, rlat, slat, e16, resp16 = struct.unpack_from(
                    "<BBHHHHH", payload, off
                )
                if tid == task_id:
                    jobs.append(
                        InternalJobRecord(
                            task_id=tid,
                            seq=jseq,
                            flags=flags,
                            release_lat_us=rlat * 1e6 / TICK_HZ,
                            start_lat_us=slat * 1e6 / TICK_HZ,
                            exec_us=(e16 * 16) * 1e6 / TICK_HZ,
                            response_us=(resp16 * 16) * 1e6 / TICK_HZ,
                        )
                    )
        pos = idx + 10 + ln
    return jobs


def load_internal_jobs(path: str | Path, *, task_id: int = 0) -> list[InternalJobRecord]:
    """Load Kestrel-RT internal job records from a raw `.bin` stream or `.json` file."""
    p = Path(path)
    if p.suffix.lower() == ".json":
        data = json.loads(p.read_text(encoding="utf-8"))
        rows = data["jobs"] if isinstance(data, dict) and "jobs" in data else data
        out: list[InternalJobRecord] = []
        for idx, r in enumerate(rows):
            tid = int(r.get("task_id", task_id))
            if tid != task_id:
                continue
            out.append(
                InternalJobRecord(
                    task_id=tid,
                    seq=int(r.get("seq", idx)),
                    flags=int(r.get("flags", 0)),
                    release_lat_us=float(r.get("release_lat_us", 0.0)),
                    start_lat_us=float(r.get("start_lat_us", 0.0)),
                    exec_us=float(r["exec_us"]),
                    response_us=float(r.get("response_us", r["exec_us"])),
                )
            )
        return out
    return decode_kestrel_bin_jobs(p.read_bytes(), task_id=task_id)


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx < 1e-12 or dy < 1e-12:
        # Constant sequences: agreement is determined by residual magnitude, not correlation slope
        return 1.0 if (dx < 1e-12 and dy < 1e-12) else 0.0
    return num / (dx * dy)


def find_best_alignment_lag(
    ext_exec_us: Sequence[float],
    int_exec_us: Sequence[float],
    *,
    max_lag: int = 50,
) -> tuple[int, float]:
    """Align external pulses to internal job records by minimizing mean-centered MAE + maximizing r.

    A positive lag `k` means external pulse `i` corresponds to internal job `i + k`.
    A negative lag `-k` means external pulse `i + k` corresponds to internal job `i`.
    """
    n_ext = len(ext_exec_us)
    n_int = len(int_exec_us)
    if n_ext == 0 or n_int == 0:
        return 0, 0.0

    best_lag = 0
    best_score = -1e18
    best_r = 0.0
    bound = min(max_lag, max(n_ext, n_int) - 1)

    for lag in range(-bound, bound + 1):
        ext_start = max(0, -lag)
        int_start = max(0, lag)
        overlap = min(n_ext - ext_start, n_int - int_start)
        if overlap < max(3, min(n_ext, n_int) // 2):
            continue
        es = ext_exec_us[ext_start : ext_start + overlap]
        ins = int_exec_us[int_start : int_start + overlap]
        diffs = [e - i for e, i in zip(es, ins)]
        mean_d = sum(diffs) / overlap
        mae = sum(abs(d - mean_d) for d in diffs) / overlap
        r = _pearson(es, ins)
        # Prefer high Pearson correlation and low mean-centered MAE; break ties toward lag=0
        score = r - 0.02 * mae - 1e-6 * abs(lag)
        if score > best_score:
            best_score = score
            best_lag = lag
            best_r = r

    return best_lag, best_r


def reconcile_external_vs_internal(
    external_pulses: Sequence[Pulse],
    external_report: ExternalMetricsReport,
    internal_jobs: Sequence[InternalJobRecord],
    *,
    tolerances: ToleranceConfig | None = None,
    max_lag: int = 50,
) -> ReconciliationReport:
    """Cross-correlate and gate-check external GPIO pulses against internal DWT/GPT job logs."""
    tol = tolerances or ToleranceConfig()
    ext_exec = [p.width_us for p in external_pulses]
    int_exec = [j.exec_us for j in internal_jobs]

    lag, corr_r = find_best_alignment_lag(ext_exec, int_exec, max_lag=max_lag)
    ext_start = max(0, -lag)
    int_start = max(0, lag)
    overlap = min(len(external_pulses) - ext_start, len(internal_jobs) - int_start)
    if overlap <= 0:
        raise ValueError("No overlapping external pulses and internal job records to reconcile")

    aligned_ext = external_pulses[ext_start : ext_start + overlap]
    aligned_int = internal_jobs[int_start : int_start + overlap]

    raw_diffs = [p.width_us - j.exec_us for p, j in zip(aligned_ext, aligned_int)]
    sys_offset = sum(raw_diffs) / overlap
    abs_residuals = sorted(abs(d - sys_offset) for d in raw_diffs)

    res_mean = sum(abs_residuals) / overlap
    res_p95 = percentile_sorted(abs_residuals, 95.0)
    res_p99 = percentile_sorted(abs_residuals, 99.0)
    res_max = abs_residuals[-1]

    drift_ppm = (
        external_report.clock_drift_vs_nominal_ppm
        if external_report.clock_drift_vs_nominal_ppm is not None
        else 0.0
    )

    ext_sorted = sorted(p.width_us for p in aligned_ext)
    int_sorted = sorted(j.exec_us for j in aligned_int)
    int_misses = sum(1 for j in aligned_int if j.missed_deadline)
    ext_misses = external_report.missed_deadlines
    p2p_jitter = external_report.period_jitter_p2p_us or 0.0
    dropped = external_report.anomalies.dropped_edge_events

    gates = (
        GateResult(
            name="clock_drift_ppm",
            passed=abs(drift_ppm) <= tol.max_clock_drift_ppm,
            observed=round(abs(drift_ppm), 2),
            limit=tol.max_clock_drift_ppm,
            unit="ppm",
            detail=f"Signed external clock skew vs nominal period: {drift_ppm:+.1f} ppm",
        ),
        GateResult(
            name="exec_residual_p99_us",
            passed=res_p99 <= tol.max_exec_residual_p99_us,
            observed=round(res_p99, 3),
            limit=tol.max_exec_residual_p99_us,
            unit="us",
            detail=f"p99 |C_ext - C_int - offset| (offset={sys_offset:+.2f} us)",
        ),
        GateResult(
            name="exec_residual_max_us",
            passed=res_max <= tol.max_exec_residual_max_us,
            observed=round(res_max, 3),
            limit=tol.max_exec_residual_max_us,
            unit="us",
            detail="Max per-job execution-time discrepancy after systematic GPIO offset",
        ),
        GateResult(
            name="systematic_offset_us",
            passed=abs(sys_offset) <= tol.max_systematic_offset_us,
            observed=round(abs(sys_offset), 3),
            limit=tol.max_systematic_offset_us,
            unit="us",
            detail=f"Mean (C_ext - C_int) = {sys_offset:+.3f} us (GPIO toggle + syscall delta)",
        ),
        GateResult(
            name="period_jitter_p2p_us",
            passed=p2p_jitter <= tol.max_period_jitter_p2p_us,
            observed=round(p2p_jitter, 3),
            limit=tol.max_period_jitter_p2p_us,
            unit="us",
            detail="Peak-to-peak external period jitter (non-dropped intervals)",
        ),
        GateResult(
            name="missed_deadlines",
            passed=(ext_misses <= tol.max_missed_deadlines)
            and (int_misses <= tol.max_missed_deadlines),
            observed=float(max(ext_misses, int_misses)),
            limit=float(tol.max_missed_deadlines),
            unit="count",
            detail=f"external={ext_misses}, internal={int_misses}",
        ),
        GateResult(
            name="dropped_edges",
            passed=dropped <= tol.max_dropped_edges,
            observed=float(dropped),
            limit=float(tol.max_dropped_edges),
            unit="events",
            detail=f"dropped_edge_events={dropped}, missing_periods={external_report.anomalies.estimated_missing_periods}",
        ),
    )

    return ReconciliationReport(
        aligned_pairs=overlap,
        best_lag_jobs=lag,
        correlation_r=round(corr_r, 6),
        clock_drift_ppm=round(drift_ppm, 2),
        systematic_exec_offset_us=round(sys_offset, 3),
        exec_residual_mean_us=round(res_mean, 3),
        exec_residual_p95_us=round(res_p95, 3),
        exec_residual_p99_us=round(res_p99, 3),
        exec_residual_max_us=round(res_max, 3),
        internal_exec_p50_us=round(percentile_sorted(int_sorted, 50.0), 3),
        internal_exec_p99_us=round(percentile_sorted(int_sorted, 99.0), 3),
        internal_exec_max_us=round(int_sorted[-1], 3),
        external_exec_p50_us=round(percentile_sorted(ext_sorted, 50.0), 3),
        external_exec_p99_us=round(percentile_sorted(ext_sorted, 99.0), 3),
        external_exec_max_us=round(ext_sorted[-1], 3),
        internal_misses=int_misses,
        external_misses=ext_misses,
        all_gates_passed=all(g.passed for g in gates),
        gates=gates,
    )
