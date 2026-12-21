"""Reconcile external GPIO logic-analyzer captures against Kestrel-RT internal DWT/GPT logs."""

from __future__ import annotations

import json
import statistics
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .metrics import (
    ExternalMetricsReport,
    Pulse,
    grid_indices,
    pair_with_release,
    percentile_sorted,
)

TICK_HZ = 48_000_000.0
KR_MAGIC = b"KR"
KR_VERSION = 1
KF_JOBS = 0x03
JR_FLAG_MISS, JR_FLAG_OVERRUN, JR_FLAG_SATURATED = 0x01, 0x02, 0x04  # trace/trace.h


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
        return (self.flags & JR_FLAG_MISS) != 0


@dataclass(frozen=True)
class ToleranceConfig:
    """Acceptance limits, fixed before any capture exists. Reasons are in
    docs/EXTERNAL_TIMING_VALIDATION.md."""

    min_aligned_pairs: int = 1000
    max_unmatched_fraction: float = 0.001
    max_sample_period_us: float = 0.1
    max_clock_drift_ppm: float = 15_000.0
    max_exec_residual_p99_us: float = 1.0
    max_exec_residual_max_us: float = 5.0
    max_systematic_offset_us: float = 5.0
    max_response_residual_p99_us: float = 2.0
    max_period_jitter_p2p_us: float = 60.0


@dataclass(frozen=True)
class GateResult:
    name: str
    passed: bool
    observed: float | None  # None: could not be measured, which counts as a failure
    limit: float
    detail: str


@dataclass(frozen=True)
class ReconciliationReport:
    aligned_pairs: int
    lag_jobs: int
    alignment_unique: bool
    clock_drift_ppm: float | None
    systematic_exec_offset_us: float
    exec_residual_p99_us: float
    exec_residual_max_us: float
    response_offset_us: float | None
    response_residual_p99_us: float | None
    saturated_records: int
    unmatched_pulses: int
    internal_misses: int
    external_misses: int | None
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


def job_index(jobs: Sequence[InternalJobRecord]) -> list[int]:
    """Release number of each record. Undoes the 16-bit wrap of seq (every 65.5 s at 1 kHz) and
    counts the release skipped by an overrun, which seq does not. A telemetry gap of 65536 jobs or
    more cannot be seen in seq."""
    out: list[int] = []
    for prev, j in zip([None, *jobs], jobs):
        if prev is None:
            out.append(j.seq)
            continue
        step = (j.seq - prev.seq) & 0xFFFF
        if step == 0 or step > 0x7FFF:
            raise ValueError(f"job records out of order or duplicated at seq {j.seq}")
        out.append(out[-1] + step + (1 if prev.flags & JR_FLAG_OVERRUN else 0))
    return out


def align(ext: dict[int, float], internal: dict[int, float], *,
          probe: int = 64) -> tuple[int, bool]:
    """Offset d such that pulse number k is job number k + d, and whether it is unambiguous.

    Every possible offset is tried, so the capture and the log may start at any time. The score is
    the mean absolute deviation of (external - internal) from its median, over `probe` pulses for
    all offsets and over all pulses for the best ones."""
    keys = sorted(ext)
    # Probe where the execution time varies most: a constant stretch fits everywhere.
    best_start, best_spread = 0, -1.0
    for i in range(0, max(1, len(keys) - probe + 1), max(1, probe // 2)):
        spread = statistics.pstdev([ext[k] for k in keys[i:i + probe]])
        if spread > best_spread:
            best_start, best_spread = i, spread
    window = keys[best_start:best_start + probe]

    def score(offset: int, over: Sequence[int]) -> float | None:
        d = [ext[k] - internal[k + offset] for k in over if k + offset in internal]
        if len(d) < max(3, 0.8 * min(len(over), len(internal))):
            return None
        mid = statistics.median(d)
        return statistics.fmean(abs(x - mid) for x in d)

    first, last = min(internal), max(internal)
    ranked = sorted((v, o) for o in range(first - window[-1], last - window[0] + 1) if (v := score(o, window)) is not None)
    if not ranked:
        raise ValueError("no overlap between the capture and the job log")
    # Compare finalists on the pulses around the probe as well, then demand a clear winner.
    wide = keys[max(0, best_start - 4 * probe):best_start + 5 * probe]
    finals = sorted((v, o) for _, o in ranked[:20]
                    if (v := score(o, [k for k in wide if first <= k + o <= last]))
                    is not None)
    if not finals:
        raise ValueError("no overlap between the capture and the job log")
    unique = len(finals) == 1 or finals[0][0] < 0.5 * finals[1][0]
    return finals[0][1], unique


def reconcile_external_vs_internal(
    pulses: Sequence[Pulse],
    report: ExternalMetricsReport,
    jobs: Sequence[InternalJobRecord],
    *,
    releases_s: Sequence[float] | None = None,
    tolerances: ToleranceConfig | None = None,
) -> ReconciliationReport:
    """Match pulses to job records one to one and apply every gate."""
    tol = tolerances or ToleranceConfig()
    if not pulses or not jobs:
        raise ValueError("nothing to reconcile: no pulses or no job records")
    usable = {i: j for i, j in zip(job_index(jobs), jobs) if not j.flags & JR_FLAG_SATURATED}
    saturated = len(jobs) - len(usable)
    numbered = dict(zip(grid_indices([p.rise_s for p in pulses], report.nominal_period_us), pulses))
    offset, unique = align({k: p.width_us for k, p in numbered.items()},
                           {i: j.exec_us for i, j in usable.items()})
    lo, hi = min(usable), max(usable)
    inside = [k for k in numbered if lo <= k + offset <= hi]
    pairs = [(numbered[k], usable[k + offset]) for k in inside if k + offset in usable]
    unmatched = len(inside) - len(pairs)
    # Jobs without a pulse, inside the capture.
    first, last = min(numbered) + offset, max(numbered) + offset
    unmatched += sum(first <= i <= last and i - offset not in numbered for i in usable)

    # A board microsecond lasts (1 + drift) real ones.
    drift = report.clock_drift_vs_nominal_ppm
    scale = 1.0 + (drift or 0.0) * 1e-6

    def residuals(diffs):
        mid = statistics.median(diffs)
        return mid, sorted(abs(d - mid) for d in diffs)
    off, res = residuals([p.width_us - j.exec_us * scale for p, j in pairs])
    r_off = r_p99 = None
    if releases_s is not None:
        # The release pin rises in the timer interrupt, so the internal release latency comes off.
        d = [(p.fall_s - rel) * 1e6 - (j.response_us - j.release_lat_us) * scale
             for (p, j), rel in zip(pairs, pair_with_release([p for p, _ in pairs], releases_s))
             if rel is not None]
        if d:
            r_off, r_res = residuals(d)
            r_p99 = percentile_sorted(r_res, 99.0)
    int_miss = sum(j.missed_deadline for _, j in pairs)
    ext_miss = report.missed_deadlines
    a = report.anomalies
    broken = a.dropped_edge_events + a.overlong_pulses + a.unpaired_pulses + a.runt_pulses

    gates: list[GateResult] = []

    def at_most(name, value, limit, detail):
        gates.append(GateResult(name, value is not None and value <= limit,
                                None if value is None else round(value, 4), limit, detail))
    gates.append(GateResult("aligned_pairs", len(pairs) >= tol.min_aligned_pairs, len(pairs),
                            tol.min_aligned_pairs, "matched pulse and job pairs (minimum)"))
    gates.append(GateResult("alignment_unique", unique, float(unique), 1.0,
                            "best offset is at least twice as good as any other"))
    at_most("unmatched_fraction", unmatched / max(1, len(pairs)), tol.max_unmatched_fraction,
            "pulses without a record plus records without a pulse")
    at_most("saturated_records", float(saturated), 0.0, "records with a clipped 16-bit field")
    at_most("sample_period_us", report.sample_period_us, tol.max_sample_period_us,
            "time resolution of one edge")
    at_most("clock_drift_ppm", None if drift is None else abs(drift), tol.max_clock_drift_ppm,
            "board clock against the analyzer")
    at_most("systematic_offset_us", abs(off), tol.max_systematic_offset_us,
            f"median pulse width minus recorded execution: {off:+.3f} us")
    at_most("exec_residual_p99_us", percentile_sorted(res, 99.0), tol.max_exec_residual_p99_us,
            "after removing the offset and the clock drift")
    at_most("exec_residual_max_us", res[-1], tol.max_exec_residual_max_us, "same, maximum")
    at_most("response_residual_p99_us", r_p99, tol.max_response_residual_p99_us,
            "release edge to job end against the recorded response")
    at_most("period_jitter_p2p_us", report.period_jitter_p2p_us, tol.max_period_jitter_p2p_us,
            "dispatch to dispatch")
    at_most("signal_integrity", float(broken), 0.0,
            "gaps, overlong pulses, pulses without a release, runts")
    at_most("missed_deadlines", None if ext_miss is None else float(max(ext_miss, int_miss)), 0.0,
            f"external {ext_miss}, internal {int_miss}")
    return ReconciliationReport(
        aligned_pairs=len(pairs), lag_jobs=offset, alignment_unique=unique, clock_drift_ppm=drift,
        systematic_exec_offset_us=round(off, 3),
        exec_residual_p99_us=round(percentile_sorted(res, 99.0), 3),
        exec_residual_max_us=round(res[-1], 3),
        response_offset_us=None if r_off is None else round(r_off, 3),
        response_residual_p99_us=None if r_p99 is None else round(r_p99, 3),
        saturated_records=saturated, unmatched_pulses=unmatched, internal_misses=int_miss,
        external_misses=ext_miss, all_gates_passed=all(g.passed for g in gates), gates=tuple(gates))
