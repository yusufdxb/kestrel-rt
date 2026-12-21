"""Independent external GPIO timing metrics, jitter, deadline-miss, and anomaly analysis."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from .parsers import DigitalCapture, Edge


@dataclass(frozen=True)
class Pulse:
    """Single active-high digital pulse (task job execution or ISR active window)."""

    index: int
    rise_s: float
    fall_s: float

    @property
    def width_us(self) -> float:
        return (self.fall_s - self.rise_s) * 1e6


@dataclass(frozen=True)
class DistributionStats:
    """Order statistics and spread for a sample sequence (in microseconds)."""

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
    """Signal integrity and timing anomalies detected on external GPIO probes."""

    dropped_edge_events: int
    estimated_missing_periods: int
    dropped_after_indices: tuple[int, ...]
    runt_pulses: int
    unclosed_trailing_pulse: bool
    stuck_pin: bool
    miss_pin_pulses: int
    deadline_miss_indices: tuple[int, ...]


@dataclass(frozen=True)
class ExternalMetricsReport:
    """Complete external timing validation metrics for one monitored task pin."""

    source_path: str
    format_name: str
    task_channel: str
    nominal_period_us: float
    deadline_us: float
    release_source: str  # "hardware_pin" or "estimated_nominal_grid"
    pulse_count: int
    capture_duration_s: float
    period_stats: DistributionStats | None
    period_jitter_p2p_us: float | None
    cycle_to_cycle_jitter_max_us: float | None
    clock_drift_vs_nominal_ppm: float | None
    exec_stats: DistributionStats | None
    release_to_start_stats: DistributionStats | None
    response_stats: DistributionStats | None
    isr_stats: DistributionStats | None
    missed_deadlines: int
    anomalies: AnomalyReport


def percentile_sorted(sorted_vals: Sequence[float], q: float) -> float:
    """Nearest-rank conservative percentile (matching Kestrel-RT host tools)."""
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, math.ceil((q / 100.0) * len(sorted_vals)) - 1))
    return float(sorted_vals[idx])


def summarize_us(values_us: Sequence[float]) -> DistributionStats | None:
    if not values_us:
        return None
    sv = sorted(values_us)
    n = len(sv)
    mean = sum(sv) / n
    var = sum((x - mean) ** 2 for x in sv) / n
    return DistributionStats(
        n=n,
        mean_us=mean,
        std_us=math.sqrt(var),
        min_us=sv[0],
        p50_us=percentile_sorted(sv, 50.0),
        p95_us=percentile_sorted(sv, 95.0),
        p99_us=percentile_sorted(sv, 99.0),
        p99_9_us=percentile_sorted(sv, 99.9),
        max_us=sv[-1],
    )


def extract_pulses(
    edges: Sequence[Edge],
    *,
    min_pulse_us: float = 0.05,
) -> tuple[list[Pulse], int, bool]:
    """Convert an edge list into active-high pulses.

    Returns (pulses, runt_pulse_count, unclosed_trailing_pulse).
    """
    pulses: list[Pulse] = []
    rise_t: float | None = None
    runts = 0
    for edge in edges:
        if edge.level == 1:
            if rise_t is None:
                rise_t = edge.time_s
        else:
            if rise_t is not None:
                width_us = (edge.time_s - rise_t) * 1e6
                if width_us < min_pulse_us:
                    runts += 1
                else:
                    pulses.append(Pulse(index=len(pulses), rise_s=rise_t, fall_s=edge.time_s))
                rise_t = None
    return pulses, runts, (rise_t is not None)


def _ols_grid_fit(times_s: Sequence[float], indices: Sequence[int]) -> tuple[float, float]:
    """Fit t(k) = t0 + k * T_est by ordinary least squares. Returns (t0_s, T_est_s)."""
    n = len(times_s)
    if n < 2:
        return (times_s[0] if times_s else 0.0), 0.0
    mx = sum(indices) / n
    my = sum(times_s) / n
    sxx = sum((k - mx) ** 2 for k in indices)
    if sxx == 0.0:
        return my, 0.0
    sxy = sum((k - mx) * (t - my) for k, t in zip(indices, times_s))
    slope = sxy / sxx
    intercept = my - slope * mx
    return intercept, slope


def compute_external_metrics(
    capture: DigitalCapture,
    *,
    task_channel: str,
    nominal_period_us: float,
    deadline_us: float,
    release_channel: str | None = None,
    isr_channel: str | None = None,
    miss_channel: str | None = None,
    dropped_edge_factor: float = 1.5,
    min_pulse_us: float = 0.05,
) -> ExternalMetricsReport:
    """Compute independent timing metrics from external GPIO probe edges."""
    if task_channel not in capture.channels:
        raise KeyError(
            f"Task channel '{task_channel}' not found; available: {sorted(capture.channels.keys())}"
        )

    edges = capture.channels[task_channel]
    pulses, runts, unclosed = extract_pulses(edges, min_pulse_us=min_pulse_us)
    stuck = len(edges) <= 1 and len(pulses) == 0

    # Period intervals & dropped-edge detection
    periods_us: list[float] = []
    valid_periods_us: list[float] = []
    dropped_after: list[int] = []
    est_missing = 0
    grid_indices: list[int] = []
    cur_grid_idx = 0

    for i, pulse in enumerate(pulses):
        if i == 0:
            grid_indices.append(0)
            continue
        dt_us = (pulse.rise_s - pulses[i - 1].rise_s) * 1e6
        periods_us.append(dt_us)
        if dt_us > dropped_edge_factor * nominal_period_us:
            step = max(2, int(round(dt_us / nominal_period_us)))
            est_missing += step - 1
            dropped_after.append(i - 1)
            cur_grid_idx += step
        else:
            valid_periods_us.append(dt_us)
            cur_grid_idx += 1
        grid_indices.append(cur_grid_idx)

    # Period stats are computed on non-dropped intervals so dropped edges don't mask normal jitter;
    # dropped edges are explicitly flagged in AnomalyReport.
    period_stats = summarize_us(valid_periods_us)
    p2p_jitter = (
        (period_stats.max_us - period_stats.min_us) if period_stats is not None else None
    )
    c2c_jitter = (
        max(abs(valid_periods_us[i] - valid_periods_us[i - 1]) for i in range(1, len(valid_periods_us)))
        if len(valid_periods_us) >= 2
        else None
    )

    # Clock drift vs nominal period from OLS over grid indices (unbiased by dropped edges).
    # Prefer hardware release_channel when present (free of task-dispatch jitter).
    drift_ppm: float | None = None
    t0_grid = 0.0
    t_est_s = nominal_period_us * 1e-6
    if len(pulses) >= 2:
        t0_grid, t_est_s = _ols_grid_fit([p.rise_s for p in pulses], grid_indices)
        if t_est_s > 0.0:
            drift_ppm = ((t_est_s * 1e6 - nominal_period_us) / nominal_period_us) * 1e6

    if release_channel is not None and release_channel in capture.channels:
        rel_rises_for_drift = [e.time_s for e in capture.channels[release_channel] if e.level == 1]
        if len(rel_rises_for_drift) >= 2:
            rel_idx = [0]
            for i in range(1, len(rel_rises_for_drift)):
                dt_r = (rel_rises_for_drift[i] - rel_rises_for_drift[i - 1]) * 1e6
                step_r = (
                    max(2, int(round(dt_r / nominal_period_us)))
                    if dt_r > dropped_edge_factor * nominal_period_us
                    else 1
                )
                rel_idx.append(rel_idx[-1] + step_r)
            _, rel_t_est_s = _ols_grid_fit(rel_rises_for_drift, rel_idx)
            if rel_t_est_s > 0.0:
                drift_ppm = ((rel_t_est_s * 1e6 - nominal_period_us) / nominal_period_us) * 1e6

    exec_us_list = [p.width_us for p in pulses]
    exec_stats = summarize_us(exec_us_list)

    # Release-to-start latency & response time
    start_lats_us: list[float] = []
    responses_us: list[float] = []
    miss_indices: list[int] = []

    if release_channel is not None and release_channel in capture.channels:
        release_source = "hardware_pin"
        rel_rises = [e.time_s for e in capture.channels[release_channel] if e.level == 1]
        r_idx = 0
        for p in pulses:
            # Find latest release rising edge <= p.rise_s
            while r_idx + 1 < len(rel_rises) and rel_rises[r_idx + 1] <= p.rise_s:
                r_idx += 1
            if r_idx < len(rel_rises) and rel_rises[r_idx] <= p.rise_s:
                lat_us = (p.rise_s - rel_rises[r_idx]) * 1e6
                resp_us = (p.fall_s - rel_rises[r_idx]) * 1e6
                start_lats_us.append(lat_us)
                responses_us.append(resp_us)
                if resp_us > deadline_us:
                    miss_indices.append(p.index)
    else:
        release_source = "estimated_nominal_grid"
        if pulses:
            # Shift nominal grid so minimum start latency is 0 (cannot observe absolute release offset
            # without a dedicated release pin; reports relative release-to-start jitter).
            raw_offsets = [
                (p.rise_s - (t0_grid + k * t_est_s)) * 1e6
                for p, k in zip(pulses, grid_indices)
            ]
            min_off = min(raw_offsets)
            for p, off in zip(pulses, raw_offsets):
                lat_us = off - min_off
                resp_us = lat_us + p.width_us
                start_lats_us.append(lat_us)
                responses_us.append(resp_us)
                if resp_us > deadline_us:
                    miss_indices.append(p.index)

    # Optional ISR channel metrics
    isr_stats: DistributionStats | None = None
    if isr_channel is not None and isr_channel in capture.channels:
        isr_pulses, _, _ = extract_pulses(capture.channels[isr_channel], min_pulse_us=min_pulse_us)
        isr_stats = summarize_us([ip.width_us for ip in isr_pulses])

    # Optional hardware deadline-miss pin
    miss_pin_pulses = 0
    if miss_channel is not None and miss_channel in capture.channels:
        mp, _, _ = extract_pulses(capture.channels[miss_channel], min_pulse_us=min_pulse_us)
        miss_pin_pulses = len(mp)

    total_misses = max(len(miss_indices), miss_pin_pulses)

    anomalies = AnomalyReport(
        dropped_edge_events=len(dropped_after),
        estimated_missing_periods=est_missing,
        dropped_after_indices=tuple(dropped_after),
        runt_pulses=runts,
        unclosed_trailing_pulse=unclosed,
        stuck_pin=stuck,
        miss_pin_pulses=miss_pin_pulses,
        deadline_miss_indices=tuple(miss_indices),
    )

    return ExternalMetricsReport(
        source_path=capture.source_path,
        format_name=capture.format_name,
        task_channel=task_channel,
        nominal_period_us=nominal_period_us,
        deadline_us=deadline_us,
        release_source=release_source,
        pulse_count=len(pulses),
        capture_duration_s=max(0.0, capture.end_time_s - capture.start_time_s),
        period_stats=period_stats,
        period_jitter_p2p_us=p2p_jitter,
        cycle_to_cycle_jitter_max_us=c2c_jitter,
        clock_drift_vs_nominal_ppm=drift_ppm,
        exec_stats=exec_stats,
        release_to_start_stats=summarize_us(start_lats_us),
        response_stats=summarize_us(responses_us),
        isr_stats=isr_stats,
        missed_deadlines=total_misses,
        anomalies=anomalies,
    )
