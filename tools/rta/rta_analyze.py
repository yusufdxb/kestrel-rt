#!/usr/bin/env python3
"""Fixed-Priority Response-Time Analysis (RTA) & Schedulability Analyzer for Kestrel-RT.

Implements exact iterative Response-Time Analysis (Joseph & Pandya 1986; Audsley et al. 1993)
for single-core fixed-priority preemptive scheduling with:
  - constrained deadlines (0 < D_i <= T_i) and optional release jitter J_i,
  - Immediate Priority Ceiling Protocol (IPCP, Kestrel-RT KMUTEX_CEILING) blocking B_i,
  - non-preemptible kernel critical-section / PendSV / IRQ-entry blocking B_kernel,
  - per-job kernel scheduling & tickless release overhead inflation,
  - sporadic/periodic ISR interference and burst-bounded storm-guarded ISR interference,
  - Audsley's Optimal Priority Assignment (OPA) feasibility verification,
  - WCET sensitivity sweeps and exact critical breakdown utilization factor alpha*,
  - comparison of predicted analytical RTA bounds against committed hardware measurements.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.rta.models import (
        IrqSpec,
        MutexSpec,
        OverheadSpec,
        SystemModel,
        TaskSpec,
        apply_results_override,
        load_model,
    )
else:
    from .models import (
        IrqSpec,
        MutexSpec,
        OverheadSpec,
        SystemModel,
        TaskSpec,
        apply_results_override,
        load_model,
    )


def liu_layland_bound(n: int) -> float:
    """Liu & Layland (1973) sufficient utilization bound for n RM-scheduled tasks (D = T)."""
    if n <= 0:
        return 1.0
    return n * (2.0 ** (1.0 / n) - 1.0)


def hyperbolic_product(utilizations: Sequence[float]) -> float:
    """Bini et al. (2003) hyperbolic bound product: prod(U_i + 1) <= 2 is sufficient for RM."""
    prod = 1.0
    for u in utilizations:
        prod *= u + 1.0
    return prod


def irq_arrivals_in_window(irq: IrqSpec, window_cyc: int) -> int:
    """Worst-case number of arrivals of `irq` within a busy window of length `window_cyc` cycles."""
    if not irq.enabled or irq.wcet_cyc <= 0 or window_cyc <= 0:
        return 0
    if irq.min_interarrival_cyc <= 0:
        raise ValueError(f"IRQ {irq.name} has non-positive min_interarrival_cyc")
    if irq.burst_count <= 1 or irq.burst_window_cyc <= irq.min_interarrival_cyc:
        return math.ceil(window_cyc / irq.min_interarrival_cyc)
    # Burst-bounded storm-guarded IRQ (e.g., LINK_ERR_STORM=32 per LINK_MUTE_MS=20 ms):
    # Strictly monotonic in window_cyc and exact for worst-case burst starting at t = 0.
    full_windows = (window_cyc - 1) // irq.burst_window_cyc
    rem = ((window_cyc - 1) % irq.burst_window_cyc) + 1
    in_rem = min(irq.burst_count, math.ceil(rem / irq.min_interarrival_cyc))
    return full_windows * irq.burst_count + in_rem


def irq_utilization(irq: IrqSpec) -> float:
    """Long-run average CPU utilization of an enabled ISR."""
    if not irq.enabled or irq.wcet_cyc <= 0:
        return 0.0
    if irq.burst_count > 1 and irq.burst_window_cyc > irq.min_interarrival_cyc:
        return (irq.burst_count * irq.wcet_cyc) / irq.burst_window_cyc
    return irq.wcet_cyc / irq.min_interarrival_cyc


def compute_ipcp_blocking(
    task: TaskSpec,
    all_tasks: Sequence[TaskSpec],
    mutexes: Sequence[MutexSpec],
    wcet_scale: float = 1.0,
) -> tuple[int, str]:
    """Compute per-task mutex blocking B_mutex_i in cycles.

    Under Immediate Priority Ceiling Protocol (KMUTEX_CEILING):
      B_i = max { CS_{k, m} | prio(k) < prio(i) and ceiling(m) >= prio(i) }
    Under KMUTEX_PLAIN (no inversion protection):
      A task can be blocked by any lower-priority holder plus all intermediate-priority tasks
      preempting the holder; we flag plain-mutex unbounded inversion explicitly.
    """
    prio_by_name = {t.name: t.priority for t in all_tasks}
    max_block = 0
    blocker_desc = "none"

    for m in mutexes:
        if m.protocol == "ceiling":
            if m.ceiling_priority < task.priority:
                continue
            for holder_name, cs_cyc in m.critical_sections_cyc.items():
                holder_prio = prio_by_name.get(holder_name)
                if holder_prio is not None and holder_prio < task.priority:
                    scaled = int(math.ceil(cs_cyc * wcet_scale))
                    if scaled > max_block:
                        max_block = scaled
                        blocker_desc = f"{m.name} held by {holder_name} (IPCP ceiling={m.ceiling_priority})"
        elif m.protocol == "plain":
            # Plain mutex: only tasks that actually lock `m` block directly, plus any intermediate
            # tasks with prio between holder and waiter can invert priority during the hold.
            if task.name not in m.critical_sections_cyc:
                continue
            for holder_name, cs_cyc in m.critical_sections_cyc.items():
                holder_prio = prio_by_name.get(holder_name)
                if holder_prio is not None and holder_prio < task.priority:
                    inter_cyc = sum(
                        int(math.ceil(t.wcet_cyc * wcet_scale))
                        for t in all_tasks
                        if holder_prio < t.priority < task.priority and t.is_periodic
                    )
                    total = int(math.ceil(cs_cyc * wcet_scale)) + inter_cyc
                    if total > max_block:
                        max_block = total
                        blocker_desc = (
                            f"{m.name} PLAIN held by {holder_name} + intermediate priority inversion"
                        )
        else:
            raise ValueError(f"Unknown mutex protocol: {m.protocol}")

    return max_block, blocker_desc


@dataclass(frozen=True)
class TaskRtaResult:
    """Exact RTA result for a single periodic task."""

    name: str
    priority: int
    critical: bool
    period_us: float
    deadline_us: float
    wcet_raw_cyc: int
    wcet_raw_us: float
    wcet_eff_cyc: int
    wcet_eff_us: float
    blocking_kernel_cyc: int
    blocking_mutex_cyc: int
    blocking_total_cyc: int
    blocking_total_us: float
    blocking_source: str
    hp_interference_cyc: int
    hp_interference_us: float
    irq_interference_cyc: int
    irq_interference_us: float
    response_cyc: int | None
    response_us: float | None
    slack_us: float | None
    headroom_pct: float | None
    schedulable: bool
    converged: bool
    iterations: int
    measured_exec_p50_us: float | None = None
    measured_exec_p99_us: float | None = None
    measured_exec_max_us: float | None = None
    measured_resp_p50_us: float | None = None
    measured_resp_p99_us: float | None = None
    measured_resp_max_us: float | None = None
    bound_vs_measured_ratio: float | None = None


@dataclass(frozen=True)
class RtaReport:
    """Complete fixed-priority schedulability analysis report."""

    model_name: str
    clock_hz: int
    wcet_scale: float
    utilization_tasks: float
    utilization_overhead: float
    utilization_irqs: float
    utilization_total: float
    liu_layland_bound: float
    liu_layland_pass: bool
    hyperbolic_product: float
    hyperbolic_pass: bool
    all_schedulable: bool
    critical_schedulable: bool
    per_job_overhead_cyc: int
    per_job_overhead_us: float
    kernel_blocking_cyc: int
    kernel_blocking_us: float
    tasks: tuple[TaskRtaResult, ...]
    aperiodic_tasks: tuple[str, ...]
    assumptions: tuple[str, ...]
    evidence_sources: tuple[str, ...]


def solve_task_rta(
    task: TaskSpec,
    periodic_tasks: Sequence[TaskSpec],
    all_tasks: Sequence[TaskSpec],
    interrupts: Sequence[IrqSpec],
    mutexes: Sequence[MutexSpec],
    overhead: OverheadSpec,
    clock_hz: int,
    *,
    wcet_scale: float = 1.0,
    max_iter: int = 2000,
    cap_deadline_mult: int = 20,
) -> TaskRtaResult:
    """Run exact iterative Joseph & Pandya / Audsley RTA for one periodic task."""
    if not task.is_periodic:
        raise ValueError(f"Task {task.name} is aperiodic; RTA requires T > 0 and D > 0")

    c_raw = int(math.ceil(task.wcet_cyc * wcet_scale))
    c_eff = c_raw + overhead.per_job_overhead_cyc
    b_kernel = overhead.kernel_blocking_cyc
    b_mutex, b_src = compute_ipcp_blocking(task, all_tasks, mutexes, wcet_scale=wcet_scale)
    b_total = b_kernel + b_mutex

    hp_tasks = [u for u in periodic_tasks if u.priority > task.priority]
    cap = max(task.deadline_cyc * cap_deadline_mult, c_eff + b_total + 1)

    r = c_eff + b_total
    converged = False
    hp_int = 0
    irq_int = 0
    iters = 0

    for iters in range(1, max_iter + 1):
        hp_int = 0
        for u in hp_tasks:
            u_c_eff = int(math.ceil(u.wcet_cyc * wcet_scale)) + overhead.per_job_overhead_cyc
            hp_int += math.ceil((r + u.jitter_cyc) / u.period_cyc) * u_c_eff

        irq_int = sum(irq_arrivals_in_window(irq, r) * irq.wcet_cyc for irq in interrupts)
        nxt = c_eff + b_total + hp_int + irq_int
        if nxt == r:
            converged = True
            break
        r = nxt
        if r > cap:
            converged = False
            break

    # Include own release jitter J_i in worst-case end-to-end response time R_i = w_i + J_i.
    response_cyc: int | None = (r + task.jitter_cyc) if converged else None
    schedulable = response_cyc is not None and response_cyc <= task.deadline_cyc

    to_us = 1_000_000.0 / clock_hz
    deadline_us = task.deadline_cyc * to_us
    response_us = None if response_cyc is None else response_cyc * to_us
    slack_us = None if response_us is None else (deadline_us - response_us)
    headroom_pct = None if slack_us is None else (100.0 * slack_us / deadline_us)

    m = task.measured
    ratio = None
    if response_us is not None and m is not None and m.resp_max_us and m.resp_max_us > 0:
        ratio = response_us / m.resp_max_us

    return TaskRtaResult(
        name=task.name,
        priority=task.priority,
        critical=task.critical,
        period_us=task.period_cyc * to_us,
        deadline_us=deadline_us,
        wcet_raw_cyc=c_raw,
        wcet_raw_us=c_raw * to_us,
        wcet_eff_cyc=c_eff,
        wcet_eff_us=c_eff * to_us,
        blocking_kernel_cyc=b_kernel,
        blocking_mutex_cyc=b_mutex,
        blocking_total_cyc=b_total,
        blocking_total_us=b_total * to_us,
        blocking_source=b_src if b_mutex > 0 else "kernel_crit_and_pendsv",
        hp_interference_cyc=hp_int if converged else 0,
        hp_interference_us=(hp_int * to_us) if converged else 0.0,
        irq_interference_cyc=irq_int if converged else 0,
        irq_interference_us=(irq_int * to_us) if converged else 0.0,
        response_cyc=response_cyc,
        response_us=response_us,
        slack_us=slack_us,
        headroom_pct=headroom_pct,
        schedulable=schedulable,
        converged=converged,
        iterations=iters,
        measured_exec_p50_us=m.exec_p50_us if m else None,
        measured_exec_p99_us=m.exec_p99_us if m else None,
        measured_exec_max_us=m.exec_max_us if m else None,
        measured_resp_p50_us=m.resp_p50_us if m else None,
        measured_resp_p99_us=m.resp_p99_us if m else None,
        measured_resp_max_us=m.resp_max_us if m else None,
        bound_vs_measured_ratio=ratio,
    )


def analyze_system(model: SystemModel, *, wcet_scale: float = 1.0) -> RtaReport:
    """Perform complete fixed-priority RTA and utilization bound analysis on a SystemModel."""
    periodic = sorted(
        [t for t in model.tasks if t.is_periodic], key=lambda t: t.priority, reverse=True
    )
    aperiodic = tuple(t.name for t in model.tasks if not t.is_periodic)

    # Validate unique priorities among periodic tasks (Kestrel-RT scheduler invariant).
    prios = [t.priority for t in periodic]
    if len(prios) != len(set(prios)):
        raise ValueError("Duplicate priorities detected among periodic tasks")

    results = tuple(
        solve_task_rta(
            t,
            periodic,
            model.tasks,
            model.interrupts,
            model.mutexes,
            model.overhead,
            model.clock_hz,
            wcet_scale=wcet_scale,
        )
        for t in periodic
    )

    u_tasks = sum(math.ceil(t.wcet_cyc * wcet_scale) / t.period_cyc for t in periodic)
    u_ovh = sum(model.overhead.per_job_overhead_cyc / t.period_cyc for t in periodic)
    u_irqs = sum(irq_utilization(irq) for irq in model.interrupts)
    u_total = u_tasks + u_ovh + u_irqs

    per_task_u_eff = [
        (math.ceil(t.wcet_cyc * wcet_scale) + model.overhead.per_job_overhead_cyc) / t.period_cyc
        for t in periodic
    ]
    n = len(periodic)
    ll = liu_layland_bound(n)
    hyp = hyperbolic_product(per_task_u_eff)

    all_ok = all(r.schedulable for r in results)
    crit_tasks = [r for r in results if r.critical]
    crit_ok = all(r.schedulable for r in crit_tasks) if crit_tasks else all_ok

    to_us = 1_000_000.0 / model.clock_hz
    return RtaReport(
        model_name=model.name,
        clock_hz=model.clock_hz,
        wcet_scale=wcet_scale,
        utilization_tasks=u_tasks,
        utilization_overhead=u_ovh,
        utilization_irqs=u_irqs,
        utilization_total=u_total,
        liu_layland_bound=ll,
        liu_layland_pass=u_total <= ll,
        hyperbolic_product=hyp,
        hyperbolic_pass=(hyp <= 2.0) and (u_irqs == 0.0 or u_total <= 1.0),
        all_schedulable=all_ok,
        critical_schedulable=crit_ok,
        per_job_overhead_cyc=model.overhead.per_job_overhead_cyc,
        per_job_overhead_us=model.overhead.per_job_overhead_cyc * to_us,
        kernel_blocking_cyc=model.overhead.kernel_blocking_cyc,
        kernel_blocking_us=model.overhead.kernel_blocking_cyc * to_us,
        tasks=results,
        aperiodic_tasks=aperiodic,
        assumptions=model.assumptions,
        evidence_sources=model.evidence_sources,
    )


def audsley_opa(model: SystemModel, *, wcet_scale: float = 1.0) -> tuple[bool, list[str]]:
    """Audsley's Optimal Priority Assignment (OPA) algorithm (1991, 2001).

    Returns (feasible, priority_order_highest_to_lowest).
    Note: Exact when blocking is independent of priority ordering (true when mutexes are empty
    or ceilings are fixed). For systems with shared mutexes, verifies feasibility under the
    declared ceilings.
    """
    # Test longest-deadline tasks at the lowest priority first so OPA naturally recovers
    # Deadline-Monotonic / Rate-Monotonic ordering whenever it is feasible.
    unassigned = sorted(
        [t for t in model.tasks if t.is_periodic],
        key=lambda t: (t.deadline_cyc, t.period_cyc, -t.priority),
        reverse=True,
    )
    if not unassigned:
        return True, []

    assigned_low_to_high: list[TaskSpec] = []
    available_prios = sorted([t.priority for t in unassigned])

    for level_idx, lowest_prio in enumerate(available_prios):
        found: TaskSpec | None = None
        for cand in unassigned:
            # Candidate gets `lowest_prio`; all remaining unassigned tasks outrank it.
            trial_tasks = []
            next_hi = lowest_prio + 1
            for other in unassigned:
                if other.name == cand.name:
                    trial_tasks.append(replace(other, priority=lowest_prio))
                else:
                    trial_tasks.append(replace(other, priority=next_hi))
                    next_hi += 1
            # Already-assigned lower-priority tasks sit below lowest_prio
            for idx_lo, lo_t in enumerate(assigned_low_to_high):
                trial_tasks.append(replace(lo_t, priority=available_prios[idx_lo]))

            cand_trial = replace(cand, priority=lowest_prio)
            res = solve_task_rta(
                cand_trial,
                trial_tasks,
                trial_tasks,
                model.interrupts,
                model.mutexes,
                model.overhead,
                model.clock_hz,
                wcet_scale=wcet_scale,
            )
            if res.schedulable:
                found = cand
                break
        if found is None:
            return False, []
        assigned_low_to_high.append(found)
        unassigned = [t for t in unassigned if t.name != found.name]

    highest_to_lowest = [t.name for t in reversed(assigned_low_to_high)]
    return True, highest_to_lowest


def compute_breakdown_factor(
    model: SystemModel,
    *,
    critical_only: bool = False,
    precision: float = 1e-3,
    max_scale: float = 20.0,
) -> float:
    """Exact binary search for critical scaling factor alpha*: largest uniform WCET multiplier
    at which all periodic tasks (or only critical tasks if critical_only=True) remain schedulable.
    """

    def is_ok(scale: float) -> bool:
        rep = analyze_system(model, wcet_scale=scale)
        return rep.critical_schedulable if critical_only else rep.all_schedulable

    if not is_ok(0.0):
        return 0.0

    lo = 0.0
    hi = 1.0
    while is_ok(hi) and hi < max_scale:
        lo = hi
        hi *= 2.0

    if hi >= max_scale and is_ok(max_scale):
        return max_scale

    while (hi - lo) > precision:
        mid = 0.5 * (lo + hi)
        if is_ok(mid):
            lo = mid
        else:
            hi = mid
    return round(lo, 4)


def sensitivity_sweep(
    model: SystemModel,
    scales: Sequence[float] = (1.0, 1.25, 1.5, 2.0),
) -> dict[str, Any]:
    """Run WCET scaling sweep + compute exact breakdown utilization factors."""
    alpha_all = compute_breakdown_factor(model, critical_only=False)
    alpha_crit = compute_breakdown_factor(model, critical_only=True)
    points = []
    for s in scales:
        rep = analyze_system(model, wcet_scale=s)
        points.append(
            {
                "wcet_scale": s,
                "utilization_total": round(rep.utilization_total, 4),
                "all_schedulable": rep.all_schedulable,
                "critical_schedulable": rep.critical_schedulable,
                "failing_tasks": [t.name for t in rep.tasks if not t.schedulable],
                "max_deadline_utilization_pct": round(
                    max(
                        (100.0 * t.response_us / t.deadline_us)
                        for t in rep.tasks
                        if t.response_us is not None
                    ),
                    2,
                )
                if any(t.response_us is not None for t in rep.tasks)
                else None,
                "tasks": {
                    t.name: {
                        "R_us": None if t.response_us is None else round(t.response_us, 2),
                        "D_us": round(t.deadline_us, 2),
                        "slack_us": None if t.slack_us is None else round(t.slack_us, 2),
                        "schedulable": t.schedulable,
                    }
                    for t in rep.tasks
                },
            }
        )
    return {
        "breakdown_factor_all_periodic": alpha_all,
        "breakdown_factor_critical_only": alpha_crit,
        "breakdown_utilization_all": round(
            analyze_system(model, wcet_scale=alpha_all).utilization_total, 4
        )
        if alpha_all > 0
        else 0.0,
        "breakdown_utilization_critical": round(
            analyze_system(model, wcet_scale=alpha_crit).utilization_total, 4
        )
        if alpha_crit > 0
        else 0.0,
        "points": points,
    }


def storm_sweep(
    model: SystemModel,
    rates_hz: Sequence[int] = (0, 50_000, 100_000, 200_000, 300_000, 400_000, 500_000),
    storm_isr_cyc: int = 80,
) -> list[dict[str, Any]]:
    """Evaluate schedulability under an injected GPT1 interrupt storm (KPRIO_STORM = 3)."""
    rows = []
    for hz in rates_hz:
        irqs = list(model.interrupts)
        if hz > 0:
            irqs.append(
                IrqSpec(
                    name=f"gpt1_storm_{hz}hz",
                    nvic_priority=3,
                    wcet_cyc=storm_isr_cyc,
                    min_interarrival_cyc=max(1, model.clock_hz // hz),
                    notes="Fault-campaign GPT1 interrupt storm (drivers/timer/gpt.c)",
                )
            )
        m_storm = replace(model, interrupts=tuple(irqs))
        rep = analyze_system(m_storm)
        ctl = next((t for t in rep.tasks if t.name == "control"), None)
        rows.append(
            {
                "storm_hz": hz,
                "storm_irq_util": round((storm_isr_cyc * hz) / model.clock_hz, 4),
                "utilization_total": round(rep.utilization_total, 4),
                "all_schedulable": rep.all_schedulable,
                "critical_schedulable": rep.critical_schedulable,
                "control_R_us": None if (ctl is None or ctl.response_us is None) else round(ctl.response_us, 2),
                "failing_tasks": [t.name for t in rep.tasks if not t.schedulable],
            }
        )
    return rows


def verify_hardware_sweep(
    base_model: SystemModel, sweep_json_path: str | Path
) -> dict[str, Any]:
    """Compare exact RTA predictions across all load points in results/sweep_kestrel.json."""
    sweep = json.loads(Path(sweep_json_path).read_text(encoding="utf-8"))
    rows = []
    false_safe = 0
    for step in sweep.get("steps", []):
        scale = float(step["scale"])
        step_tasks = step.get("tasks", {})
        kernel_misses = step.get("kernel_misses", {})
        updated = []
        for t in base_model.tasks:
            if not t.is_periodic:
                updated.append(t)
                continue
            st = step_tasks.get(t.name)
            if st and st.get("exec_max_us") is not None:
                c_cyc = int(round(float(st["exec_max_us"]) * base_model.clock_hz / 1_000_000.0))
                updated.append(replace(t, wcet_cyc=c_cyc))
            else:
                # Task starved on hardware at high load: scale baseline WCET proportionally
                updated.append(replace(t, wcet_cyc=int(math.ceil(t.wcet_cyc * scale))))
        m_step = replace(base_model, tasks=tuple(updated))
        rep = analyze_system(m_step)
        step_cmp = {}
        for tr in rep.tasks:
            st = step_tasks.get(tr.name, {})
            tid = next((x.task_id for x in base_model.tasks if x.name == tr.name), None)
            hw_misses = int(kernel_misses.get(str(tid), st.get("misses", 0))) if tid is not None else 0
            hw_ok = hw_misses == 0 and tr.name in step_tasks
            if tr.schedulable and not hw_ok:
                false_safe += 1
            step_cmp[tr.name] = {
                "R_pred_us": None if tr.response_us is None else round(tr.response_us, 2),
                "resp_hw_max_us": st.get("resp_max_us"),
                "rta_ok": tr.schedulable,
                "hw_misses": hw_misses,
                "hw_ok": hw_ok,
            }
        rows.append(
            {
                "scale": scale,
                "utilization_total": round(rep.utilization_total, 4),
                "tasks": step_cmp,
            }
        )
    return {
        "sweep_file": str(sweep_json_path),
        "steps_checked": len(rows),
        "false_safe_predictions": false_safe,
        "steps": rows,
    }


def format_markdown(
    report: RtaReport,
    sens: dict[str, Any] | None = None,
    opa_result: tuple[bool, list[str]] | None = None,
) -> str:
    """Format a human-readable Markdown report."""
    lines = [
        f"## RTA Report: {report.model_name} (scale={report.wcet_scale:.2f}x)",
        "",
        f"- Clock: `{report.clock_hz / 1e6:.1f} MHz` | Per-job overhead: `{report.per_job_overhead_cyc} cyc` (`{report.per_job_overhead_us:.2f} us`) | Kernel blocking: `{report.kernel_blocking_cyc} cyc` (`{report.kernel_blocking_us:.2f} us`)",
        f"- Utilization: tasks=`{report.utilization_tasks:.4f}`, overhead=`{report.utilization_overhead:.4f}`, IRQs=`{report.utilization_irqs:.4f}`, **total=`{report.utilization_total:.4f}`**",
        f"- Sufficient bounds: Liu-Layland `{report.liu_layland_bound:.4f}` ({'PASS' if report.liu_layland_pass else 'exceeded - sufficient only'}), Hyperbolic `{report.hyperbolic_product:.4f}` ({'PASS' if report.hyperbolic_pass else 'exceeded - sufficient only'})",
        f"- Exact RTA verdict: all periodic={'**SCHEDULABLE**' if report.all_schedulable else '**UNSCHEDULABLE**'}, critical tasks={'**SCHEDULABLE**' if report.critical_schedulable else '**UNSCHEDULABLE**'}",
    ]
    if opa_result is not None:
        ok, order = opa_result
        lines.append(
            f"- Audsley OPA: {'FEASIBLE' if ok else 'INFEASIBLE'} (order: {' > '.join(order) if ok else 'none'})"
        )
    if sens is not None:
        lines.append(
            f"- Breakdown factor alpha*: all periodic=`{sens['breakdown_factor_all_periodic']:.3f}x` (U=`{sens['breakdown_utilization_all']:.3f}`), critical-only=`{sens['breakdown_factor_critical_only']:.3f}x` (U=`{sens['breakdown_utilization_critical']:.3f}`)"
        )
    lines.append("")
    lines.append(
        "| Task | Prio | T=D (us) | C_raw (us) | B_i (us) | I_hp (us) | I_irq (us) | R_i (us) | HW max (us) | Slack (us) | Margin (%) | Verdict |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for t in report.tasks:
        r_s = "DIVERGED" if t.response_us is None else f"{t.response_us:.2f}"
        hw_s = "-" if t.measured_resp_max_us is None else f"{t.measured_resp_max_us:.2f}"
        sl_s = "-" if t.slack_us is None else f"{t.slack_us:.2f}"
        mg_s = "-" if t.headroom_pct is None else f"{t.headroom_pct:.1f}%"
        vd = "PASS" if t.schedulable else "FAIL"
        lines.append(
            f"| {t.name} | {t.priority} | {t.deadline_us:.0f} | {t.wcet_raw_us:.2f} | "
            f"{t.blocking_total_us:.2f} | {t.hp_interference_us:.2f} | {t.irq_interference_us:.2f} | "
            f"{r_s} | {hw_s} | {sl_s} | {mg_s} | {vd} |"
        )
    if sens is not None:
        lines.append("")
        lines.append("### WCET Sensitivity Sweep")
        lines.append("| Scale | U_total | All Schedulable | Critical Schedulable | Failing Tasks |")
        lines.append("|---:|---:|---|---|---|")
        for p in sens["points"]:
            fail_s = ", ".join(p["failing_tasks"]) if p["failing_tasks"] else "none"
            lines.append(
                f"| {p['wcet_scale']:.2f}x | {p['utilization_total']:.4f} | "
                f"{'PASS' if p['all_schedulable'] else 'FAIL'} | "
                f"{'PASS' if p['critical_schedulable'] else 'FAIL'} | {fail_s} |"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Kestrel-RT Fixed-Priority RTA & Schedulability Analyzer")
    ap.add_argument("--model", required=True, help="Path to task-set model JSON")
    ap.add_argument("--results", default=None, help="Optional committed results/*.json to overlay")
    ap.add_argument("--soak-after", action="store_true", help="Read ra4_after section from soak JSON")
    ap.add_argument("--scale", type=float, default=1.0, help="Uniform WCET multiplier (default 1.0)")
    ap.add_argument(
        "--enable-irq",
        action="append",
        default=[],
        help="Enable an optional IRQ by name (e.g., sci1_eri_storm_guarded)",
    )
    ap.add_argument("--sensitivity", action="store_true", help="Run 1.0x/1.25x/1.5x/2.0x sweep + alpha*")
    ap.add_argument("--storm", action="store_true", help="Run 0..500 kHz interrupt storm sweep")
    ap.add_argument("--verify-sweep", default=None, help="Path to results/sweep_kestrel.json")
    ap.add_argument("--markdown", action="store_true", help="Print Markdown summary table")
    ap.add_argument("--json-out", default=None, help="Write full JSON report to path")
    ap.add_argument(
        "--fail-unschedulable",
        action="store_true",
        help="Exit non-zero if any periodic task is unschedulable",
    )
    args = ap.parse_args(argv)

    model = load_model(args.model)
    if args.results:
        model = apply_results_override(model, args.results, use_soak_after=args.soak_after)
    if args.enable_irq:
        to_enable = set(args.enable_irq)
        irqs = tuple(
            replace(irq, enabled=True) if irq.name in to_enable else irq for irq in model.interrupts
        )
        model = replace(model, interrupts=irqs)

    report = analyze_system(model, wcet_scale=args.scale)
    opa = audsley_opa(model, wcet_scale=args.scale)
    sens = sensitivity_sweep(model) if args.sensitivity else None
    storm = storm_sweep(model) if args.storm else None
    hw_sweep = verify_hardware_sweep(model, args.verify_sweep) if args.verify_sweep else None

    payload: dict[str, Any] = {
        "report": asdict(report),
        "audsley_opa": {"feasible": opa[0], "priority_order_high_to_low": opa[1]},
    }
    if sens is not None:
        payload["sensitivity"] = sens
    if storm is not None:
        payload["storm_sweep"] = storm
    if hw_sweep is not None:
        payload["hardware_sweep_verification"] = hw_sweep

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if args.markdown:
        print(format_markdown(report, sens=sens, opa_result=opa))
    else:
        print(json.dumps(payload, indent=2))

    if args.fail_unschedulable and not report.all_schedulable:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
