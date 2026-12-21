"""Timing metrics from external GPIO edges: periods, start latency, response, anomalies."""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Sequence

from .parsers import DigitalCapture, Edge


@dataclass(frozen=True)
class Pulse:
    index: int
    rise_s: float
    fall_s: float

    @property
    def width_us(self) -> float:
        return (self.fall_s - self.rise_s) * 1e6


@dataclass(frozen=True)
class DistributionStats:
    n: int
    mean_us: float
    std_us: float
    min_us: float
    p50_us: float
    p95_us: float
    p99_us: float
    p99_9_us: float
    max_us: float


@dataclass(frozen=True)
class AnomalyReport:
    dropped_edge_events: int  # gaps in the pulse train
    estimated_missing_periods: int
    overlong_pulses: int  # at least one period long: a lost pair of edges, or an overrun
    unpaired_pulses: int  # no release edge of their own
    runt_pulses: int
    unclosed_trailing_pulse: bool
    stuck_pin: bool
    miss_pin_pulses: int
    deadline_miss_indices: tuple[int, ...]


@dataclass(frozen=True)
class ExternalMetricsReport:
    source_path: str
    format_name: str
    task_channel: str
    nominal_period_us: float
    deadline_us: float
    release_source: str  # "hardware_pin", or "none": then no latency, response or miss is reported
    pulse_count: int
    capture_duration_s: float
    sample_period_us: float | None  # each edge is late by up to this much
    period_stats: DistributionStats | None
    period_jitter_p2p_us: float | None
    cycle_to_cycle_jitter_max_us: float | None
    clock_drift_vs_nominal_ppm: float | None  # positive: the board clock is slow
    exec_stats: DistributionStats | None
    release_to_start_stats: DistributionStats | None
    response_stats: DistributionStats | None
    isr_stats: DistributionStats | None
    missed_deadlines: int | None  # None: not observable from the probed pins
    anomalies: AnomalyReport


def percentile_sorted(sorted_vals: Sequence[float], q: float) -> float:
    """Nearest-rank percentile, as in the host tools."""
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, math.ceil((q / 100.0) * len(sorted_vals)) - 1))
    return float(sorted_vals[idx])


def summarize_us(values: Sequence[float]) -> DistributionStats | None:
    if not values:
        return None
    sv = sorted(values)
    p = [percentile_sorted(sv, q) for q in (50.0, 95.0, 99.0, 99.9)]
    return DistributionStats(len(sv), statistics.fmean(sv), statistics.pstdev(sv), sv[0], *p, sv[-1])


def extract_pulses(edges: Sequence[Edge], *,
                   min_pulse_us: float = 0.05) -> tuple[list[Pulse], int, bool]:
    """Active-high pulses as (pulses, runts, unclosed trailing pulse)."""
    pulses: list[Pulse] = []
    rise: float | None = None
    runts = 0
    for e in edges:
        if e.level == 1:
            rise = e.time_s if rise is None else rise
        elif rise is not None:
            if (e.time_s - rise) * 1e6 < min_pulse_us:
                runts += 1
            else:
                pulses.append(Pulse(len(pulses), rise, e.time_s))
            rise = None
    return pulses, runts, rise is not None


def grid_indices(times_s: Sequence[float], nominal_period_us: float) -> list[int]:
    """Period number of each event. Gaps are counted with the median observed period, because at
    1 % clock error the nominal one is off by a whole period after 50 lost pulses."""
    if not times_s:
        return []
    near = [b - a for a, b in zip(times_s, times_s[1:])
            if 0.5 < (b - a) * 1e6 / nominal_period_us < 1.5]
    T = statistics.median(near) if near else nominal_period_us * 1e-6
    out = [0]
    for a, b in zip(times_s, times_s[1:]):
        out.append(out[-1] + max(1, round((b - a) / T)))
    return out


def _fit_period(times_s: Sequence[float], index: Sequence[int]) -> float | None:
    """Least-squares period in seconds."""
    if len(times_s) < 2:
        return None
    mx, my = statistics.fmean(index), statistics.fmean(times_s)
    return (sum((k - mx) * (t - my) for k, t in zip(index, times_s))
            / sum((k - mx) ** 2 for k in index))


def pair_with_release(pulses: Sequence[Pulse],
                      releases_s: Sequence[float]) -> list[float | None]:
    """Release time of each pulse: the latest release before it, used only once."""
    out: list[float | None] = []
    r, used = -1, -1
    for p in pulses:
        while r + 1 < len(releases_s) and releases_s[r + 1] <= p.rise_s:
            r += 1
        out.append(releases_s[r] if r > used else None)
        used = max(used, r)
    return out


def compute_external_metrics(
    capture: DigitalCapture,
    *,
    task_channel: str,
    nominal_period_us: float,
    deadline_us: float,
    release_channel: str | None = None,
    isr_channel: str | None = None,
    miss_channel: str | None = None,
    min_pulse_us: float = 0.05,
) -> ExternalMetricsReport:
    for ch in (task_channel, release_channel, isr_channel, miss_channel):
        if ch is not None and ch not in capture.channels:
            raise KeyError(f"channel '{ch}' not found; available: {sorted(capture.channels)}")
    edges = capture.channels[task_channel]
    pulses, runts, unclosed = extract_pulses(edges, min_pulse_us=min_pulse_us)
    index = grid_indices([p.rise_s for p in pulses], nominal_period_us)
    steps = [b - a for a, b in zip(index, index[1:])]
    periods = [(b.rise_s - a.rise_s) * 1e6 for a, b in zip(pulses, pulses[1:])]
    regular = [dt for dt, n in zip(periods, steps) if n == 1]
    # Cycle-to-cycle jitter only across two adjacent regular periods.
    c2c = [abs(b - a) for a, b, m, n in zip(periods, periods[1:], steps, steps[1:]) if m == n == 1]

    # The release edge has less jitter than the dispatch, so it is the better clock reference.
    ref, ref_index = [p.rise_s for p in pulses], index
    releases: list[float] = []
    if release_channel is not None:
        releases = [e.time_s for e in capture.channels[release_channel] if e.level == 1]
        if len(releases) >= 2:
            ref, ref_index = releases, grid_indices(releases, nominal_period_us)
    T = _fit_period(ref, ref_index)
    drift = None if T is None else (T * 1e6 / nominal_period_us - 1.0) * 1e6

    latency: list[float] = []
    response: list[float] = []
    miss: list[int] = []
    unpaired = 0
    if release_channel is not None:
        # The deadline is a count of board clock ticks, so it stretches with the board clock.
        limit = deadline_us * (1.0 + (drift or 0.0) * 1e-6)
        for p, rel in zip(pulses, pair_with_release(pulses, releases)):
            if rel is None:
                unpaired += 1
                continue
            latency.append((p.rise_s - rel) * 1e6)
            response.append((p.fall_s - rel) * 1e6)
            if response[-1] > limit:
                miss.append(p.index)

    def widths(ch):
        return [p.width_us for p in extract_pulses(capture.channels[ch], min_pulse_us=min_pulse_us)[0]]
    miss_pulses = len(widths(miss_channel)) if miss_channel is not None else 0
    observable = release_channel is not None or miss_channel is not None
    period_stats = summarize_us(regular)
    return ExternalMetricsReport(
        source_path=capture.source_path,
        format_name=capture.format_name,
        task_channel=task_channel,
        nominal_period_us=nominal_period_us,
        deadline_us=deadline_us,
        release_source="hardware_pin" if release_channel is not None else "none",
        pulse_count=len(pulses),
        capture_duration_s=max(0.0, capture.end_time_s - capture.start_time_s),
        sample_period_us=1e6 / capture.sample_rate_hz if capture.sample_rate_hz else None,
        period_stats=period_stats,
        period_jitter_p2p_us=period_stats.max_us - period_stats.min_us if period_stats else None,
        cycle_to_cycle_jitter_max_us=max(c2c) if c2c else None,
        clock_drift_vs_nominal_ppm=drift,
        exec_stats=summarize_us([p.width_us for p in pulses]),
        release_to_start_stats=summarize_us(latency),
        response_stats=summarize_us(response),
        isr_stats=summarize_us(widths(isr_channel)) if isr_channel is not None else None,
        missed_deadlines=max(len(miss), miss_pulses) if observable else None,
        anomalies=AnomalyReport(
            dropped_edge_events=sum(n > 1 for n in steps),
            estimated_missing_periods=sum(n - 1 for n in steps),
            overlong_pulses=sum(p.width_us >= nominal_period_us for p in pulses),
            unpaired_pulses=unpaired,
            runt_pulses=runts,
            unclosed_trailing_pulse=unclosed,
            stuck_pin=not pulses,
            miss_pin_pulses=miss_pulses,
            deadline_miss_indices=tuple(miss),
        ),
    )
