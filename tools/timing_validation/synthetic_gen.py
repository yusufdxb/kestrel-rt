"""Deterministic synthetic trace generator for external GPIO timing validation testing.

Generates matched external logic-analyzer/oscilloscope CSV captures (Saleae, sigrok, Rigol)
and internal Kestrel-RT binary `KR` job-record streams (`job_record_t`, CRC-16 framed).
Synthetic data for testing the tools. It says nothing about the board.
"""

from __future__ import annotations

import csv
import math
import random
import struct
from dataclasses import dataclass, field
from pathlib import Path

from .reconcile import KF_JOBS, KR_MAGIC, KR_VERSION, TICK_HZ, crc16_ccitt


@dataclass(frozen=True)
class SyntheticScenario:
    """Parameters controlling a deterministic synthetic capture bundle."""

    seed: int = 20260115
    num_jobs: int = 200
    nominal_period_us: float = 1000.0
    deadline_us: float = 1000.0
    base_exec_us: float = 172.0
    exec_variation_us: float = 8.0
    base_start_lat_us: float = 24.5
    start_jitter_us: float = 12.0
    gpio_offset_us: float = -1.5  # pin marks sit just inside the interval the kernel times
    clock_drift_ppm: float = 250.0  # Simulated RA4M1 HOCO skew vs analyzer quartz
    dropped_indices: tuple[int, ...] = ()  # Indices where GPIO pulse is missing
    miss_indices: tuple[int, ...] = ()  # Indices where job overruns deadline
    exec_corrupt_indices: dict[int, float] = field(default_factory=dict)  # Extra GPIO-only error (us)
    internal_lead_jobs: int = 0  # Internal log starts earlier by this many jobs
    first_seq: int = 1  # 16-bit job number of the first record
    lost_records: tuple[int, ...] = ()  # job records missing from the telemetry
    sample_rate_hz: float = 24e6  # edges are reported at the next sample


def _encode_kr_frame(ftype: int, seq: int, payload: bytes) -> bytes:
    body = struct.pack("<BBHH", KR_VERSION, ftype, seq & 0xFFFF, len(payload)) + payload
    return KR_MAGIC + body + struct.pack("<H", crc16_ccitt(body))


def generate_synthetic_bundle(
    out_dir: str | Path,
    scenario: SyntheticScenario | None = None,
    *,
    formats: tuple[str, ...] = ("saleae", "sigrok", "rigol"),
) -> dict[str, Path]:
    """Generate synthetic external CSVs + matching internal binary Kestrel-RT job stream."""
    sc = scenario or SyntheticScenario()
    rng = random.Random(sc.seed)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    drift_scale = 1.0 + sc.clock_drift_ppm * 1e-6
    total_jobs = sc.num_jobs + sc.internal_lead_jobs

    # Generate ground-truth jobs in RA4M1 internal domain + external wall-clock domain
    int_records: list[bytes] = []
    # Events: (time_s, channel, level)
    events: list[tuple[float, str, int]] = []
    t_origin_s = 0.001  # 1 ms initial pre-trigger margin
    last_ext_fall_s = -1.0
    skipped = 0

    for k in range(total_jobs):
        # Smooth deterministic variation + random jitter so lag cross-correlation has strong signature
        exec_int_us = sc.base_exec_us + rng.uniform(-sc.exec_variation_us, sc.exec_variation_us)
        start_lat_us = max(4.0, sc.base_start_lat_us + rng.uniform(0.0, sc.start_jitter_us))
        rel_lat_us = 3.92 + rng.uniform(0.0, 0.8)
        flags = 0x08  # JR_FLAG_TASK_OBSERVED

        ext_idx = k - sc.internal_lead_jobs
        is_miss = ext_idx in sc.miss_indices
        if is_miss:
            # Exceed deadline_us; if deadline_us < nominal_period_us, finishes before next release.
            exec_int_us = sc.deadline_us + 45.0
            flags |= 0x01  # JR_FLAG_MISS

        resp_int_us = start_lat_us + exec_int_us
        rlat_ticks = min(0xFFFF, int(round(rel_lat_us * TICK_HZ / 1e6)))
        slat_ticks = min(0xFFFF, int(round(start_lat_us * TICK_HZ / 1e6)))
        e16 = min(0xFFFF, int(round((exec_int_us * TICK_HZ / 1e6) / 16.0)))
        r16 = min(0xFFFF, int(round((resp_int_us * TICK_HZ / 1e6) / 16.0)))

        if ext_idx < 0:
            int_records.append(
                struct.pack("<BBHHHHH", 0, flags, (k - skipped + sc.first_seq) & 0xFFFF, rlat_ticks, slat_ticks, e16, r16)
            )
            continue

        # External analyzer timestamps scaled by HOCO drift relative to analyzer crystal
        t_rel_s = t_origin_s + (ext_idx * sc.nominal_period_us * 1e-6) * drift_scale
        # Mirror Kestrel-RT overrun skip policy: if previous job is still running at t_rel, skip.
        if t_rel_s < last_ext_fall_s:
            skipped += 1
            # The kernel sets JR_FLAG_OVERRUN on the job that ran past this release.
            prev = bytearray(int_records[-1])
            prev[1] |= 0x02
            int_records[-1] = bytes(prev)
            continue

        int_records.append(
            struct.pack("<BBHHHHH", 0, flags, (k - skipped + sc.first_seq) & 0xFFFF, rlat_ticks, slat_ticks, e16, r16)
        )

        # Pins as in kernel/timing_pins.h: all inside the timer interrupt, which starts rel_lat late.
        t_isr_s = t_rel_s + rel_lat_us * 1e-6 * drift_scale
        events.append((t_isr_s + 2.0e-6, "release_pin", 1))
        events.append((t_isr_s + 9.0e-6, "release_pin", 0))
        events.append((t_rel_s + (rel_lat_us * 1e-6) * drift_scale, "isr_pin", 1))
        events.append((t_rel_s + ((rel_lat_us + 9.0) * 1e-6) * drift_scale, "isr_pin", 0))

        if ext_idx in sc.dropped_indices:
            continue

        t_rise_s = t_rel_s + (start_lat_us * 1e-6) * drift_scale
        corrupt = sc.exec_corrupt_indices.get(ext_idx, 0.0)
        exec_ext_us = max(
            1.0,
            (exec_int_us + sc.gpio_offset_us + corrupt + rng.gauss(0.0, 0.15)) * drift_scale,
        )
        t_fall_s = t_rise_s + exec_ext_us * 1e-6
        last_ext_fall_s = t_fall_s
        events.append((t_rise_s, "control_pin", 1))
        events.append((t_fall_s, "control_pin", 0))

        if is_miss:
            t_dl_s = t_rel_s + (sc.deadline_us * 1e-6) * drift_scale
            events.append((t_dl_s, "miss_pin", 1))
            events.append((t_dl_s + 5.0e-6, "miss_pin", 0))

    # Write internal binary Kestrel-RT frame file (20 job records per KF_JOBS frame)
    bin_path = out / "internal_kestrel_jobs.bin"
    raw_frames = bytearray()
    int_records = [rec for i, rec in enumerate(int_records) if i not in sc.lost_records]
    fseq = 0
    for off in range(0, len(int_records), 20):
        payload = b"".join(int_records[off : off + 20])
        raw_frames += _encode_kr_frame(KF_JOBS, fseq, payload)
        fseq += 1
    bin_path.write_bytes(bytes(raw_frames))

    written: dict[str, Path] = {"internal_bin": bin_path}
    dt = 1.0 / sc.sample_rate_hz
    events = [(math.ceil(t / dt) * dt, ch, lvl) for t, ch, lvl in events]
    events.sort(key=lambda e: e[0])
    channels = ["control_pin", "release_pin", "isr_pin", "miss_pin"]

    if "saleae" in formats:
        saleae_path = out / "capture_saleae.csv"
        state = {c: 0 for c in channels}
        with saleae_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["Time [s]"] + channels)
            w.writerow(["0.000000000"] + [0] * len(channels))
            for t_s, ch, lvl in events:
                state[ch] = lvl
                w.writerow([f"{t_s:.9f}"] + [state[c] for c in channels])
        written["saleae"] = saleae_path

    if "sigrok" in formats:
        sigrok_path = out / "capture_sigrok.csv"
        state = {c: 0 for c in channels}
        with sigrok_path.open("w", encoding="utf-8", newline="") as fh:
            fh.write("; Kestrel-RT synthetic capture (sigrok CSV format)\n")
            fh.write(f"; Samplerate: {sc.sample_rate_hz / 1e6:g} MHz\n")
            w = csv.writer(fh)
            w.writerow(["Time"] + channels)
            w.writerow(["0.000000000"] + [0] * len(channels))
            for t_s, ch, lvl in events:
                state[ch] = lvl
                w.writerow([f"{t_s:.9f}"] + [state[c] for c in channels])
        written["sigrok"] = sigrok_path

    if "rigol" in formats:
        # Uniformly sampled analog waveform at 1 MS/s (1 us step) for concise file size + sub-us
        # linear threshold interpolation on CH1 (control_pin) and CH2 (release_pin).
        rigol_path = out / "capture_rigol.csv"
        dt_s = 1.0e-6
        t_end_s = (events[-1][0] + 0.0005) if events else 0.01
        # Limit Rigol waveform to first min(num_jobs, 40) ms if very long, or full capture for tests
        max_samples = min(int(t_end_s / dt_s) + 1, 250_000)
        rigol_chs = ["control_pin", "release_pin"]
        ch_ev = {c: [(t, lvl) for t, ch, lvl in events if ch == c] for c in rigol_chs}
        ev_pos = {c: 0 for c in rigol_chs}
        cur_lvl = {c: 0 for c in rigol_chs}
        with rigol_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["X", "CH1", "CH2", "Start", "Increment"])
            w.writerow(["Sequence", "Volt", "Volt", "0.000000e+00", f"{dt_s:.6e}"])
            for s_idx in range(max_samples):
                t_s = s_idx * dt_s
                volts: list[str] = []
                for c in rigol_chs:
                    elist = ch_ev[c]
                    pos = ev_pos[c]
                    while pos < len(elist) and elist[pos][0] <= t_s:
                        cur_lvl[c] = elist[pos][1]
                        pos += 1
                    ev_pos[c] = pos
                    # Realistic 3.3 V CMOS levels with +-15 mV oscilloscope noise
                    v_base = 3.30 if cur_lvl[c] == 1 else 0.02
                    v = v_base + rng.gauss(0.0, 0.015)
                    volts.append(f"{v:.4f}")
                w.writerow([s_idx] + volts)
        written["rigol"] = rigol_path

    return written
