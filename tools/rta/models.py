"""Structured task-set, mutex, ISR, and kernel-overhead models for Kestrel-RT RTA."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MeasuredMetrics:
    """Hardware-measured execution and timing distributions (distinct from analytical WCET)."""

    source: str
    jobs: int = 0
    misses: int = 0
    exec_p50_us: float | None = None
    exec_p95_us: float | None = None
    exec_p99_us: float | None = None
    exec_max_us: float | None = None
    exec_wcet_cyc: int | None = None
    resp_p50_us: float | None = None
    resp_p99_us: float | None = None
    resp_max_us: float | None = None
    start_p50_us: float | None = None
    start_p99_us: float | None = None
    start_max_us: float | None = None
    stack_used_bytes: int | None = None


@dataclass(frozen=True)
class TaskSpec:
    """Periodic or aperiodic fixed-priority task model."""

    name: str
    priority: int  # Higher value = higher priority (Kestrel-RT: 1..7, idle=0)
    period_cyc: int  # 0 => aperiodic best-effort
    deadline_cyc: int  # Constrained deadline 0 < D <= T (0 for aperiodic)
    wcet_cyc: int  # Execution time C_i in CPU cycles (basis documented in wcet_basis)
    jitter_cyc: int = 0  # Release jitter J_i in cycles
    task_id: int | None = None
    critical: bool = False
    privileged: bool = False
    stack_budget_bytes: int = 1024
    wd_window_us: int = 0
    wcet_basis: str = "measured_hw_max"
    measured: MeasuredMetrics | None = None
    notes: str = ""

    @property
    def is_periodic(self) -> bool:
        return self.period_cyc > 0 and self.deadline_cyc > 0


@dataclass(frozen=True)
class MutexSpec:
    """Shared mutex with per-task critical-section lengths (in cycles)."""

    name: str
    protocol: str  # "ceiling" (KMUTEX_CEILING / IPCP) or "plain" (KMUTEX_PLAIN)
    ceiling_priority: int
    critical_sections_cyc: dict[str, int] = field(default_factory=dict)
    notes: str = ""


@dataclass(frozen=True)
class IrqSpec:
    """Interrupt interferer running above all application tasks.

    For standard sporadic/periodic ISRs, set burst_count=1 and burst_window_cyc=min_interarrival_cyc.
    For storm-guarded burst ISRs (e.g., SCI1 ERI storm guard: 32 errors per 20 ms mute window at
    10 us character spacing), set burst_count > 1 and burst_window_cyc > min_interarrival_cyc.
    """

    name: str
    nvic_priority: int
    wcet_cyc: int
    min_interarrival_cyc: int
    burst_count: int = 1
    burst_window_cyc: int = 0
    enabled: bool = True
    notes: str = ""


@dataclass(frozen=True)
class OverheadSpec:
    """Kernel scheduling, timer, and critical-section overheads (in cycles)."""

    alarm_isr_cyc: int = 0  # Release timer ISR per periodic job
    pendsv_cyc: int = 0  # Single context switch (2x charged per job: switch-in + switch-out)
    svc_crit_cyc: int = 0  # Longest PRIMASK critical section in SVC
    irq_entry_lat_cyc: int = 0  # Hardware timer compare-match to ISR entry latency
    extra_kernel_blocking_cyc: int = 0  # Optional conservative margin on B_kernel
    include_alarm_per_job: bool = True
    pendsv_switches_per_job: int = 2
    notes: str = ""

    @property
    def per_job_overhead_cyc(self) -> int:
        alarm = self.alarm_isr_cyc if self.include_alarm_per_job else 0
        return alarm + self.pendsv_switches_per_job * self.pendsv_cyc

    @property
    def kernel_blocking_cyc(self) -> int:
        """Worst-case non-preemptible kernel blocking delaying a task's release/dispatch."""
        base = max(self.svc_crit_cyc, self.pendsv_cyc)
        return base + self.irq_entry_lat_cyc + self.extra_kernel_blocking_cyc


@dataclass(frozen=True)
class SystemModel:
    """Complete fixed-priority real-time system model."""

    name: str
    description: str
    clock_hz: int
    tasks: tuple[TaskSpec, ...]
    interrupts: tuple[IrqSpec, ...] = ()
    mutexes: tuple[MutexSpec, ...] = ()
    overhead: OverheadSpec = field(default_factory=OverheadSpec)
    assumptions: tuple[str, ...] = ()
    evidence_sources: tuple[str, ...] = ()

    def cyc_to_us(self, cyc: float) -> float:
        return cyc * 1_000_000.0 / self.clock_hz

    def us_to_cyc(self, us: float) -> int:
        return int(round(us * self.clock_hz / 1_000_000.0))


def _parse_measured(raw: dict[str, Any] | None) -> MeasuredMetrics | None:
    if not raw:
        return None
    return MeasuredMetrics(
        source=str(raw.get("source", "")),
        jobs=int(raw.get("jobs", 0)),
        misses=int(raw.get("misses", 0)),
        exec_p50_us=raw.get("exec_p50_us"),
        exec_p95_us=raw.get("exec_p95_us"),
        exec_p99_us=raw.get("exec_p99_us"),
        exec_max_us=raw.get("exec_max_us"),
        exec_wcet_cyc=raw.get("exec_wcet_cyc"),
        resp_p50_us=raw.get("resp_p50_us"),
        resp_p99_us=raw.get("resp_p99_us"),
        resp_max_us=raw.get("resp_max_us"),
        start_p50_us=raw.get("start_p50_us"),
        start_p99_us=raw.get("start_p99_us"),
        start_max_us=raw.get("start_max_us"),
        stack_used_bytes=raw.get("stack_used_bytes"),
    )


def _to_cyc(raw: dict[str, Any], cyc_key: str, us_key: str, clock_hz: int, default: int = 0) -> int:
    if cyc_key in raw and raw[cyc_key] is not None:
        return int(raw[cyc_key])
    if us_key in raw and raw[us_key] is not None:
        return int(round(float(raw[us_key]) * clock_hz / 1_000_000.0))
    return default


def load_model(path: str | Path) -> SystemModel:
    """Load a SystemModel from a JSON task-set specification file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    clock_hz = int(data.get("clock_hz", 48_000_000))

    tasks = []
    for t in data["tasks"]:
        tasks.append(
            TaskSpec(
                name=str(t["name"]),
                priority=int(t["priority"]),
                period_cyc=_to_cyc(t, "period_cyc", "period_us", clock_hz, 0),
                deadline_cyc=_to_cyc(t, "deadline_cyc", "deadline_us", clock_hz, 0),
                wcet_cyc=_to_cyc(t, "wcet_cyc", "wcet_us", clock_hz, 0),
                jitter_cyc=_to_cyc(t, "jitter_cyc", "jitter_us", clock_hz, 0),
                task_id=t.get("task_id"),
                critical=bool(t.get("critical", False)),
                privileged=bool(t.get("privileged", False)),
                stack_budget_bytes=int(t.get("stack_budget_bytes", 1024)),
                wd_window_us=int(t.get("wd_window_us", 0)),
                wcet_basis=str(t.get("wcet_basis", "measured_hw_max")),
                measured=_parse_measured(t.get("measured")),
                notes=str(t.get("notes", "")),
            )
        )

    interrupts = []
    for irq in data.get("interrupts", []):
        interrupts.append(
            IrqSpec(
                name=str(irq["name"]),
                nvic_priority=int(irq.get("nvic_priority", 2)),
                wcet_cyc=_to_cyc(irq, "wcet_cyc", "wcet_us", clock_hz, 0),
                min_interarrival_cyc=_to_cyc(
                    irq, "min_interarrival_cyc", "min_interarrival_us", clock_hz, 1
                ),
                burst_count=int(irq.get("burst_count", 1)),
                burst_window_cyc=_to_cyc(
                    irq, "burst_window_cyc", "burst_window_us", clock_hz, 0
                ),
                enabled=bool(irq.get("enabled", True)),
                notes=str(irq.get("notes", "")),
            )
        )

    mutexes = []
    for m in data.get("mutexes", []):
        cs_cyc: dict[str, int] = {}
        for tname, val in m.get("critical_sections_cyc", {}).items():
            cs_cyc[str(tname)] = int(val)
        for tname, val in m.get("critical_sections_us", {}).items():
            cs_cyc[str(tname)] = int(round(float(val) * clock_hz / 1_000_000.0))
        mutexes.append(
            MutexSpec(
                name=str(m["name"]),
                protocol=str(m.get("protocol", "ceiling")),
                ceiling_priority=int(m["ceiling_priority"]),
                critical_sections_cyc=cs_cyc,
                notes=str(m.get("notes", "")),
            )
        )

    ovh_raw = data.get("overhead", {})
    overhead = OverheadSpec(
        alarm_isr_cyc=_to_cyc(ovh_raw, "alarm_isr_cyc", "alarm_isr_us", clock_hz, 0),
        pendsv_cyc=_to_cyc(ovh_raw, "pendsv_cyc", "pendsv_us", clock_hz, 0),
        svc_crit_cyc=_to_cyc(ovh_raw, "svc_crit_cyc", "svc_crit_us", clock_hz, 0),
        irq_entry_lat_cyc=_to_cyc(ovh_raw, "irq_entry_lat_cyc", "irq_entry_lat_us", clock_hz, 0),
        extra_kernel_blocking_cyc=_to_cyc(
            ovh_raw, "extra_kernel_blocking_cyc", "extra_kernel_blocking_us", clock_hz, 0
        ),
        include_alarm_per_job=bool(ovh_raw.get("include_alarm_per_job", True)),
        pendsv_switches_per_job=int(ovh_raw.get("pendsv_switches_per_job", 2)),
        notes=str(ovh_raw.get("notes", "")),
    )

    return SystemModel(
        name=str(data["name"]),
        description=str(data.get("description", "")),
        clock_hz=clock_hz,
        tasks=tuple(tasks),
        interrupts=tuple(interrupts),
        mutexes=tuple(mutexes),
        overhead=overhead,
        assumptions=tuple(str(a) for a in data.get("assumptions", [])),
        evidence_sources=tuple(str(s) for s in data.get("evidence_sources", [])),
    )


def apply_results_override(
    model: SystemModel,
    results_path: str | Path,
    *,
    use_soak_after: bool = False,
) -> SystemModel:
    """Overlay measured wcet_cyc and kernel overhead maxima from a committed results/*.json file."""
    data = json.loads(Path(results_path).read_text(encoding="utf-8"))
    if use_soak_after and "ra4_after" in data:
        status_tasks = data["ra4_after"]["tasks"]
        status_last = data["ra4_after"]["status"]
        tasks_summary: dict[str, Any] = {}
    else:
        status_tasks = data.get("status_tasks", [])
        status_last = data.get("status_last", {})
        tasks_summary = data.get("tasks", {})

    by_id = {int(st["id"]): st for st in status_tasks}
    updated_tasks = []
    for task in model.tasks:
        if task.task_id is None or task.task_id not in by_id:
            updated_tasks.append(task)
            continue
        st = by_id[task.task_id]
        wcet_cyc = int(st["wcet_cyc"]) if int(st.get("wcet_cyc", 0)) > 0 else task.wcet_cyc
        # Task summary may be keyed by task name or string task_id (e.g., "6" for Phase 2 link)
        ts = tasks_summary.get(task.name) or tasks_summary.get(str(task.task_id)) or {}
        measured = MeasuredMetrics(
            source=str(Path(results_path).name),
            jobs=int(st.get("jobs", 0)),
            misses=int(st.get("misses", 0)),
            exec_p50_us=ts.get("exec_us", {}).get("p50"),
            exec_p95_us=ts.get("exec_us", {}).get("p95"),
            exec_p99_us=ts.get("exec_us", {}).get("p99"),
            exec_max_us=wcet_cyc * 1_000_000.0 / model.clock_hz if wcet_cyc else None,
            exec_wcet_cyc=wcet_cyc if wcet_cyc else None,
            resp_p50_us=ts.get("response_us", {}).get("p50"),
            resp_p99_us=ts.get("response_us", {}).get("p99"),
            resp_max_us=int(st.get("max_resp_ticks", 0)) * 1_000_000.0 / model.clock_hz
            if int(st.get("max_resp_ticks", 0)) > 0
            else None,
            start_p50_us=ts.get("start_latency_us", {}).get("p50"),
            start_p99_us=ts.get("start_latency_us", {}).get("p99"),
            start_max_us=ts.get("start_latency_us", {}).get("max"),
            stack_used_bytes=int(st["stack_used"]) if "stack_used" in st else None,
        )
        updated_tasks.append(
            TaskSpec(
                name=task.name,
                priority=task.priority,
                period_cyc=task.period_cyc,
                deadline_cyc=task.deadline_cyc,
                wcet_cyc=wcet_cyc,
                jitter_cyc=task.jitter_cyc,
                task_id=task.task_id,
                critical=task.critical,
                privileged=task.privileged,
                stack_budget_bytes=task.stack_budget_bytes,
                wd_window_us=task.wd_window_us,
                wcet_basis=f"measured_hw_max:{Path(results_path).name}",
                measured=measured,
                notes=task.notes,
            )
        )

    ovh = model.overhead
    if status_last:
        hist_irq = data.get("histograms", {}).get("irq_latency_ticks", {})
        ovh = OverheadSpec(
            alarm_isr_cyc=int(status_last.get("max_alarm_cyc", ovh.alarm_isr_cyc)),
            pendsv_cyc=int(status_last.get("max_pendsv_cyc", ovh.pendsv_cyc)),
            svc_crit_cyc=int(status_last.get("max_crit_cyc", ovh.svc_crit_cyc)),
            irq_entry_lat_cyc=int(hist_irq.get("max", ovh.irq_entry_lat_cyc)),
            extra_kernel_blocking_cyc=ovh.extra_kernel_blocking_cyc,
            include_alarm_per_job=ovh.include_alarm_per_job,
            pendsv_switches_per_job=ovh.pendsv_switches_per_job,
            notes=f"Overlaid from {Path(results_path).name}",
        )

    return SystemModel(
        name=f"{model.name} ({Path(results_path).stem})",
        description=model.description,
        clock_hz=model.clock_hz,
        tasks=tuple(updated_tasks),
        interrupts=model.interrupts,
        mutexes=model.mutexes,
        overhead=ovh,
        assumptions=model.assumptions,
        evidence_sources=model.evidence_sources + (str(results_path),),
    )
