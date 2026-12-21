"""Parsers for Saleae Logic 2 CSV, sigrok/PulseView CSV, and Rigol oscilloscope CSV captures."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True)
class Edge:
    """Single digital level transition."""

    time_s: float
    level: int  # 0 or 1


@dataclass(frozen=True)
class DigitalCapture:
    """Transitions per channel. The level at the first sample is not a transition, so a capture that
    starts inside a pulse does not produce a false rising edge."""

    source_path: str
    format_name: str
    channels: dict[str, tuple[Edge, ...]]
    start_time_s: float
    end_time_s: float
    sample_count: int
    sample_rate_hz: float | None = None  # None: not known, timing resolution cannot be stated


def _level(token: str) -> int:
    try:
        v = float(token)
    except ValueError:
        v = -1.0
    if v not in (0.0, 1.0):
        raise ValueError(f"not a digital sample: {token!r} (wrong format or column?)")
    return int(v)


def _forward(t: float, previous: float | None, path: Path) -> None:
    if previous is not None and t < previous:
        raise ValueError(f"{path}: time runs backwards at {t} s (analyzer counter wrap or joined "
                         "captures); split the file there")


def _rename_channels(
    raw_edges: dict[str, list[Edge]], channel_map: Mapping[str, str] | None
) -> dict[str, tuple[Edge, ...]]:
    out: dict[str, tuple[Edge, ...]] = {}
    for ch, edges in raw_edges.items():
        name = channel_map.get(ch, ch) if channel_map else ch
        out[name] = tuple(edges)
    return out


def parse_saleae_csv(
    path: str | Path,
    *,
    sample_rate_hz: float | None = None,
    channel_map: Mapping[str, str] | None = None,
) -> DigitalCapture:
    """Parse Saleae Logic 2 digital CSV export (`Time [s], Channel 0, ...`).

    Accepts both edge-only exports and dense/uniform exports; redundant same-level rows
    are deduplicated into pure transitions.
    """
    p = Path(path)
    with p.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header or len(header) < 2:
            raise ValueError(f"Invalid Saleae CSV header in {p}")
        ch_names = [h.strip() for h in header[1:]]
        edges: dict[str, list[Edge]] = {name: [] for name in ch_names}
        last_level: dict[str, int | None] = {name: None for name in ch_names}

        t_start: float | None = None
        t_end: float = 0.0
        rows = 0
        for row in reader:
            if not row or not row[0].strip():
                continue
            t = float(row[0].strip())
            _forward(t, t_end if rows else None, p)
            if t_start is None:
                t_start = t
            t_end = t
            rows += 1
            for idx, name in enumerate(ch_names):
                if idx + 1 >= len(row):
                    continue
                val_s = row[idx + 1].strip()
                if val_s == "":
                    continue
                lvl = _level(val_s)
                if last_level[name] is not None and lvl != last_level[name]:
                    edges[name].append(Edge(time_s=t, level=lvl))
                last_level[name] = lvl

    return DigitalCapture(
        source_path=str(p),
        format_name="saleae_csv",
        channels=_rename_channels(edges, channel_map),
        start_time_s=t_start if t_start is not None else 0.0,
        end_time_s=t_end,
        sample_count=rows,
        sample_rate_hz=sample_rate_hz,
    )


def parse_sigrok_csv(
    path: str | Path,
    *,
    sample_rate_hz: float | None = None,
    channel_map: Mapping[str, str] | None = None,
) -> DigitalCapture:
    """Parse sigrok-cli / PulseView CSV export.

    Handles comment lines (`;` or `#`), optional metadata header (`; Samplerate: 24 MHz`),
    and either an explicit Time column or uniform sample-index rows with `sample_rate_hz`.
    """
    p = Path(path)
    inferred_rate = sample_rate_hz
    data_lines: list[str] = []

    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            if s.startswith(";") or s.startswith("#"):
                low = s.lower()
                if "samplerate" in low and inferred_rate is None:
                    # e.g. "; Samplerate: 24000000 Hz" or "; Samplerate: 24 MHz"
                    rhs = s.split(":", 1)[1].strip()
                    parts = rhs.split()
                    val = float(parts[0])
                    unit = parts[1].lower() if len(parts) > 1 else "hz"
                    mult = {"hz": 1.0, "khz": 1e3, "mhz": 1e6, "ghz": 1e9}.get(unit, 1.0)
                    inferred_rate = val * mult
                continue
            data_lines.append(s)

    if not data_lines:
        raise ValueError(f"No data rows found in sigrok CSV {p}")

    reader = csv.reader(data_lines)
    first_row = [c.strip() for c in next(reader)]

    # Detect whether first row is a column header or direct 0/1 sample data
    def _is_numeric(tok: str) -> bool:
        try:
            float(tok)
            return True
        except ValueError:
            return False

    has_header = not all(_is_numeric(c) for c in first_row)
    if has_header:
        cols = first_row
        first_data_row: list[str] | None = None
    else:
        cols = [f"D{i}" for i in range(len(first_row))]
        first_data_row = first_row

    # libsigrok labels a time column "Time" or with its unit, depending on version and rate.
    label = cols[0].lower()
    units = {"seconds": 1.0, "milliseconds": 1e-3, "microseconds": 1e-6, "nanoseconds": 1e-9}
    has_time_col = has_header and (label in units or "time" in label or label in ("t", "t(s)"))
    time_scale = units.get(label, 1.0)
    if not has_time_col and inferred_rate is None:
        raise ValueError(
            "sigrok CSV without Time column requires sample_rate_hz or '; Samplerate:' comment"
        )

    ch_names = cols[1:] if has_time_col else cols
    edges: dict[str, list[Edge]] = {name: [] for name in ch_names}
    last_level: dict[str, int | None] = {name: None for name in ch_names}

    t_start: float | None = None
    t_end = 0.0
    sample_idx = 0

    def _process_row(row: list[str]) -> None:
        nonlocal t_start, t_end, sample_idx
        if has_time_col:
            t = float(row[0].strip()) * time_scale
            _forward(t, t_end if sample_idx else None, p)
            vals = row[1:]
        else:
            assert inferred_rate is not None
            t = sample_idx / inferred_rate
            vals = row
        if t_start is None:
            t_start = t
        t_end = t
        for idx, name in enumerate(ch_names):
            if idx >= len(vals):
                continue
            lvl = _level(vals[idx].strip())
            if last_level[name] is not None and lvl != last_level[name]:
                edges[name].append(Edge(time_s=t, level=lvl))
            last_level[name] = lvl
        sample_idx += 1

    if first_data_row is not None:
        _process_row(first_data_row)
    for row in reader:
        if row:
            _process_row([c.strip() for c in row])

    return DigitalCapture(
        source_path=str(p),
        format_name="sigrok_csv",
        channels=_rename_channels(edges, channel_map),
        start_time_s=t_start if t_start is not None else 0.0,
        end_time_s=t_end,
        sample_count=sample_idx,
        sample_rate_hz=inferred_rate,
    )


def parse_rigol_csv(
    path: str | Path,
    *,
    threshold_v: float = 1.65,
    hysteresis_v: float = 0.2,
    channel_map: Mapping[str, str] | None = None,
) -> DigitalCapture:
    """Parse Rigol oscilloscope CSV export with Schmitt-trigger threshold edge detection.

    Supports both:
      1. Rigol 2-row metadata format:
           Row 1: X,CH1,CH2,Start,Increment
           Row 2: Sequence,Volt,Volt,-1.0e-3,2.0e-7
           Row 3+: 0,0.02,3.28
      2. Explicit time/voltage CSV:
           Time(s),CH1(V),CH2(V)
           0.000000,0.01,3.30
    Performs linear sub-sample interpolation at `threshold_v` for accurate edge timing.
    """
    p = Path(path)
    if hysteresis_v < 0.0:
        raise ValueError("hysteresis_v must be non-negative")
    v_hi = threshold_v + 0.5 * hysteresis_v
    v_lo = threshold_v - 0.5 * hysteresis_v

    with p.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        row1 = next(reader, None)
        if not row1 or len(row1) < 2:
            raise ValueError(f"Invalid Rigol CSV header in {p}")
        hdr = [c.strip() for c in row1]

        rigol_meta = "Start" in hdr and "Increment" in hdr
        start_s = 0.0
        inc_s = 0.0
        if rigol_meta:
            row2 = next(reader, None)
            if not row2:
                raise ValueError(f"Missing Rigol metadata row 2 in {p}")
            idx_start = hdr.index("Start")
            idx_inc = hdr.index("Increment")
            start_s = float(row2[idx_start].strip())
            inc_s = float(row2[idx_inc].strip())
            ch_indices = [
                i for i in range(1, len(hdr)) if i not in (idx_start, idx_inc) and hdr[i] != ""
            ]
            ch_names = [hdr[i] for i in ch_indices]
        else:
            ch_indices = list(range(1, len(hdr)))
            ch_names = [hdr[i].split("(")[0].strip() for i in ch_indices]

        edges: dict[str, list[Edge]] = {name: [] for name in ch_names}
        state: dict[str, int | None] = {name: None for name in ch_names}
        prev_t: float | None = None
        prev_v: dict[str, float] = {}
        t_start: float | None = None
        t_end = 0.0
        rows = 0

        for row in reader:
            if not row or not row[0].strip():
                continue
            if rigol_meta:
                seq = float(row[0].strip())
                t = start_s + seq * inc_s
            else:
                t = float(row[0].strip())
            _forward(t, prev_t, p)
            if t_start is None:
                t_start = t
            t_end = t
            rows += 1

            for col_idx, name in zip(ch_indices, ch_names):
                if col_idx >= len(row) or not row[col_idx].strip():
                    continue
                v = float(row[col_idx].strip())
                st = state[name]
                if st is None:
                    state[name] = 1 if v >= threshold_v else 0
                elif st == 0 and v >= v_hi:
                    # Rising edge: interpolate exact threshold crossing between prev_t and t
                    v0 = prev_v[name]
                    if prev_t is not None and v > v0:
                        frac = max(0.0, min(1.0, (threshold_v - v0) / (v - v0)))
                        t_cross = prev_t + frac * (t - prev_t)
                    else:
                        t_cross = t
                    state[name] = 1
                    edges[name].append(Edge(time_s=t_cross, level=1))
                elif st == 1 and v <= v_lo:
                    # Falling edge: interpolate exact threshold crossing
                    v0 = prev_v[name]
                    if prev_t is not None and v0 > v:
                        frac = max(0.0, min(1.0, (v0 - threshold_v) / (v0 - v)))
                        t_cross = prev_t + frac * (t - prev_t)
                    else:
                        t_cross = t
                    state[name] = 0
                    edges[name].append(Edge(time_s=t_cross, level=0))
                prev_v[name] = v
            prev_t = t

    return DigitalCapture(
        source_path=str(p),
        format_name="rigol_csv",
        channels=_rename_channels(edges, channel_map),
        start_time_s=t_start if t_start is not None else 0.0,
        end_time_s=t_end,
        sample_count=rows,
        sample_rate_hz=(rows - 1) / (t_end - t_start) if rows > 1 and t_end > t_start else None,
    )


def detect_format(path: str | Path) -> str:
    """Auto-detect Saleae, sigrok, or Rigol CSV format from file header."""
    p = Path(path)
    with p.open("r", encoding="utf-8") as fh:
        lines = []
        for _ in range(10):
            line = fh.readline()
            if not line:
                break
            if line.strip():
                lines.append(line.strip())
    if not lines:
        raise ValueError(f"Empty capture file: {p}")
    if lines[0].startswith(";") or lines[0].startswith("#"):
        return "sigrok"
    first_low = lines[0].lower()
    if "time [s]" in first_low:
        return "saleae"
    if ("start" in first_low and "increment" in first_low) or "(v)" in first_low or "ch1" in first_low:
        return "rigol"
    return "sigrok"


def load_capture(
    path: str | Path,
    *,
    fmt: str = "auto",
    sample_rate_hz: float | None = None,
    threshold_v: float = 1.65,
    hysteresis_v: float = 0.2,
    channel_map: Mapping[str, str] | None = None,
) -> DigitalCapture:
    """Load an external logic-analyzer or oscilloscope capture into normalized edges."""
    chosen = detect_format(path) if fmt == "auto" else fmt.lower()
    if chosen == "saleae":
        return parse_saleae_csv(path, sample_rate_hz=sample_rate_hz, channel_map=channel_map)
    if chosen == "sigrok":
        return parse_sigrok_csv(path, sample_rate_hz=sample_rate_hz, channel_map=channel_map)
    if chosen == "rigol":
        return parse_rigol_csv(
            path,
            threshold_v=threshold_v,
            hysteresis_v=hysteresis_v,
            channel_map=channel_map,
        )
    raise ValueError(f"Unsupported capture format: {chosen}")
