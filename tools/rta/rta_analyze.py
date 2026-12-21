#!/usr/bin/env python3
"""Response-time analysis of the Kestrel-RT task sets (docs/SCHEDULABILITY_ANALYSIS.md).

    rta_analyze.py show phase1 [--margin 1.25] [--enable-irq NAME] [--fail-unschedulable]
    rta_analyze.py report [--check]   regenerate reports/*.json and the tables in the document
    rta_analyze.py check              compare the stored models with the firmware source
    rta_analyze.py sync               accept the current source and results into the models
                                      (only after reviewing that core.py still describes them)
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.rta import core, model  # noqa: E402

NAMES = ("phase1", "phase2", "inversion")
REPORTS = Path(__file__).resolve().parent / "reports"
DOC = model.ROOT / "docs/SCHEDULABILITY_ANALYSIS.md"
INTERRUPT_DOC = model.ROOT / "docs/EMPTY_TIMER_INTERRUPT.md"
US = 48.0


def us(cycles):
    return None if cycles is None else round(cycles / US, 1)


def verdict(ok: bool, margin: float, irqs: tuple) -> str:
    """The only wording this tool uses for a result."""
    given = (f"every job executes for at most {margin:g} x its observed maximum, kernel overheads stay "
             f"below {margin:g} x theirs, and interrupt costs and rates stay within the assumed ones")
    extra = f" (including: {', '.join(irqs)})" if irqs else ""
    head = "CONDITIONALLY SCHEDULABLE" if ok else "NOT SHOWN SCHEDULABLE"
    return f"{head}, assuming {given}{extra}. Not a guarantee: no WCET is known"


def analyze(m: dict, margin: float, enable: tuple) -> dict:
    results = core.analyze(model.build(m, margin=margin, enable=enable))
    observed = {t["name"]: t.get("exec_max_cyc") for t in m["derived"]["tasks"]}
    rows = [{"task": r.name, "priority": r.prio, "critical": r.critical, "D_us": us(r.D),
             "observed_max_exec_us": us(observed[r.name]), "C_us": us(r.C), "B_us": us(r.B),
             **{f"{k}_us": us(v) for k, v in r.terms.items()},
             "R_us": us(r.R), "within_deadline_if_inputs_hold": r.ok, "reason": r.reason} for r in results]
    crit = [r for r in results if r.critical]
    return {"margin": margin, "extra_interrupts": list(enable), "tasks": rows,
            "all_conditionally_ok": all(r.ok for r in results),
            "critical_conditionally_ok": all(r.ok for r in crit) if crit else None,
            "verdict": verdict(all(r.ok for r in results), margin, enable)}


def sensitivity(m: dict) -> dict:
    """How far each input can grow, the others staying at the modelled value."""
    margin = m["spec"]["margin"]
    base = model.build(m)
    unit = model.build(m, exec_margin=1.0)
    crit = any(t.critical for t in base.tasks)
    # Execution times taken from busy-wait constants are not measured and carry no margin.
    used = {t["name"]: margin if "exec_max_cyc" in t else 1.0 for t in m["derived"]["tasks"]}
    return {
        "unit": "factor on the observed maximum execution time; kernel overheads at the model margin",
        "all_tasks": core.largest_factor(lambda f: core.scale_tasks(unit, f)),
        "all_tasks_critical_deadlines_only":
            core.largest_factor(lambda f: core.scale_tasks(unit, f), True) if crit else None,
        "one_task_at_a_time": {t.name: core.largest_factor(
            lambda f, n=t.name: core.scale_tasks(base, f / used[n], n))
            for t in base.tasks if t.T},
        "assumed_interrupt_cost": core.largest_factor(lambda f: core.scale_irqs(base, f)),
        "kernel_overhead_on_top_of_margin": core.largest_factor(lambda f: core.scale_kernel(base, f)),
    }


def empty_interrupt_cost(m: dict) -> dict:
    """The same model with one timer interrupt per supervisor period (experimental build)."""
    base = model.build(m)
    single = replace(base, kernel=replace(base.kernel, supervisor_alarms=1))
    after = {r.name: r.R for r in core.analyze(single)}
    unit = model.build(m, exec_margin=1.0)
    unit = replace(unit, kernel=single.kernel)
    return {"charged_per_interrupt_us": us(base.kernel.alarm),
            "R_us_default_and_single": {r.name: [us(r.R), us(after[r.name])]
                                        for r in core.analyze(base)},
            "all_tasks_growth_limit_single": core.largest_factor(
                lambda f: core.scale_tasks(unit, f))}


def against_hardware(names=("phase1", "phase2")) -> dict:
    """Bound computed from each recorded run's own maxima (margin 1) against the largest response
    the kernel recorded in that run. A response above its bound would falsify the model."""
    models = {n: model.load(n) for n in names}
    rows, skipped = [], []
    for path in sorted((model.ROOT / "results").glob("**/*.json")):
        rel = str(path.relative_to(model.ROOT))
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not (data.get("status_tasks") or "ra4_after" in data):
            continue
        st, tasks, hist = model.status(rel)
        if data.get("system", "kestrel") != "kestrel" or "max_alarm_cyc" not in st:
            continue
        if data.get("storm_hz") or "storm_kestrel" in rel and not rel.endswith("_0.json"):
            skipped.append(rel)
            continue
        m = models["phase2" if 6 in tasks else "phase1"]
        ids = {t["id"]: t["name"] for t in m["derived"]["tasks"]}
        kernel = {"alarm": st["max_alarm_cyc"], "pendsv": st["max_pendsv_cyc"],
                  "svc": st["max_crit_cyc"],
                  "latency": (hist.get("irq_latency_ticks") or {}).get("max")
                  or m["derived"]["kernel_max_cyc"]["latency"]}
        system = model.build(m, margin=1.0, kernel_cyc=kernel, exec_cyc={
            ids[i]: t["wcet_cyc"] for i, t in tasks.items() if i in ids})
        for r in core.analyze(system):
            t = tasks[next(i for i, n in ids.items() if n == r.name)]
            rows.append({"file": rel, "task": r.name, "bound_us": us(r.R) if r.ok else None,
                         "max_response_us": us(t["max_resp_ticks"]), "misses": t["misses"]})
    checked = [r for r in rows if r["bound_us"] is not None]
    bad = [r for r in checked if r["max_response_us"] > r["bound_us"] or r["misses"]]
    per_task = {}
    for r in checked:
        x = round(r["max_response_us"] / r["bound_us"], 3)
        per_task[r["task"]] = max(per_task.get(r["task"], 0), x)
    return {"runs": len({r["file"] for r in rows}), "pairs_checked": len(checked),
            "pairs_without_bound": len(rows) - len(checked), "violations": bad,
            "highest_observed_over_bound": per_task, "storm_runs_not_compared": skipped}


def against_sweep() -> dict:
    """Overload sweep: per step, bound from that step's maxima against its responses and misses."""
    m = model.load("phase1")
    ids = {t["name"]: str(t["id"]) for t in m["derived"]["tasks"]}
    sweep = json.loads((model.ROOT / "results/sweep_kestrel.json").read_text(encoding="utf-8"))
    rows = []
    for step in sweep["steps"]:
        periodic = [t["name"] for t in m["derived"]["tasks"] if t["period_us"]]
        if not all(n in step["tasks"] for n in periodic):
            rows.append({"scale": step["scale"], "note": "tasks starved, no maxima recorded"})
            continue
        cyc = {n: round(step["tasks"][n]["exec_max_us"] * US) for n in periodic}
        res = core.analyze(model.build(m, margin=1.0, exec_cyc=cyc))
        row = {"scale": step["scale"], "tasks": {}}
        for r in res:
            row["tasks"][r.name] = {
                "bound_us": us(r.R) if r.ok else None,
                "max_response_us": round(step["tasks"][r.name]["resp_max_us"], 1),
                # job records store the response in 16 bits, 21845 us is the ceiling
                "saturated": step["tasks"][r.name]["resp_max_us"] >= 21844,
                "misses": step["kernel_misses"][ids[r.name]]}
        rows.append(row)
    flat = [t for r in rows for t in r.get("tasks", {}).values()]
    return {"steps": rows,
            "predicted_ok_but_missed": sum(t["bound_us"] is not None and t["misses"] > 0 for t in flat),
            "response_above_bound": sum(t["bound_us"] is not None and not t["saturated"]
                                        and t["max_response_us"] > t["bound_us"] for t in flat)}


def not_shown(run: dict) -> str:
    return ", ".join(t["task"] for t in run["tasks"] if not t["within_deadline_if_inputs_hold"]) or "none"


def exceptions(m: dict, margin: float) -> list[str]:
    """Error conditions under which the verdict does not hold. Always printed with it."""
    out = []
    for q in m["spec"]["interrupts"]:
        if not q["enabled"] and q["cost_cyc"]:
            r = analyze(m, margin, (q["name"],))
            if not r["all_conditionally_ok"]:
                out.append(f"{q['label']} (`{q['name']}`): {not_shown(r)}")
    return out


def make_report(name: str) -> dict:
    m = model.load(name)
    out = {"model": name, "title": m["spec"]["title"], "generated_by": "tools/rta/rta_analyze.py report",
           "input_kind": "measured high-water marks x margin, plus assumed interrupt costs",
           "proven_wcet": False,
           "nominal": analyze(m, m["spec"]["margin"], ()),
           "observed_maxima_no_margin": analyze(m, 1.0, ()),
           "sensitivity": sensitivity(m), "empty_timer_interrupt": empty_interrupt_cost(m), "with_error_interrupts": {}}
    out["not_shown_schedulable_under"] = exceptions(m, m["spec"]["margin"])
    out["excluded_runs"] = [{
        **g, "runs": len(model.group_runs(m["spec"], g["group"])),
        "not_shown_if_included": not_shown(analyze(model.with_group(m, g["group"]),
                                                   m["spec"]["margin"], ())),
        "not_shown_if_included_no_margin": not_shown(analyze(model.with_group(m, g["group"]), 1.0, ()))}
        for g in m["spec"]["excluded_runs"]]
    for q in m["spec"]["interrupts"]:
        if not q["enabled"] and q["cost_cyc"]:
            out["with_error_interrupts"][q["name"]] = {
                "margin": analyze(m, m["spec"]["margin"], (q["name"],)),
                "no_margin": analyze(m, 1.0, (q["name"],))}
    return out


def table(rep: dict) -> str:
    f = lambda v: "-" if v is None else f"{v:g}"  # noqa: E731
    s = rep["sensitivity"]
    lines = [f"### {rep['title']}", "", rep["nominal"]["verdict"] + ".", ""]
    if rep["not_shown_schedulable_under"]:
        lines += ["**Not shown schedulable** (tasks without a bound inside their deadline) under:", "",
                  *(f"- {x}" for x in rep["not_shown_schedulable_under"]), ""]
    lines += ["How much an input may grow before the verdict fails, the others staying as modelled:", "",
              "| Kernel overhead, beyond its margin | Assumed interrupt costs | All execution times, from "
              "observed maximum | Same, critical deadlines only |", "|---:|---:|---:|---:|",
              f"| {s['kernel_overhead_on_top_of_margin']:.2f}x | {s['assumed_interrupt_cost']:.2f}x | "
              f"{s['all_tasks']:.2f}x | " + (f"{s['all_tasks_critical_deadlines_only']:.2f}x |"
                                           if s["all_tasks_critical_deadlines_only"] else "- |"), "",
              "| Task | Prio | D | observed max C | C used | B | bound R | R/D | R, no margin | C growth limit |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    plain = {t["task"]: t for t in rep["observed_maxima_no_margin"]["tasks"]}
    for t in rep["nominal"]["tasks"]:
        ratio = "-" if t["R_us"] is None else f"{100 * t['R_us'] / t['D_us']:.0f}%"
        lines.append(f"| {t['task']} | {t['priority']} | {f(t['D_us'])} | {f(t['observed_max_exec_us'])} | "
                     f"{f(t['C_us'])} | {f(t['B_us'])} | {f(t['R_us'])} | {ratio} | "
                     f"{f(plain[t['task']]['R_us'])} | {s['one_task_at_a_time'][t['task']]:.2f}x |")
    if rep["excluded_runs"]:
        lines += ["", "Recorded runs left out of the inputs, and what including them would change:", "",
                  "| Runs | Why left out | Not shown if included, margin 1.25 | margin 1 |", "|---|---|---|---|"]
        lines += [f"| {g['group']} ({g['runs']}) | {g['reason']} | {g['not_shown_if_included']} | "
                  f"{g['not_shown_if_included_no_margin']} |" for g in rep["excluded_runs"]]
    return "\n".join(lines)


def interrupt_table(reps: dict) -> str:
    rows = ["| Task | " + " | ".join(f"{reps[n]['title']}: default | single" for n in ("phase1", "phase2"))
            + " |", "|---|---:|---:|---:|---:|"]
    cost = {n: reps[n]["empty_timer_interrupt"] for n in ("phase1", "phase2")}
    for t in cost["phase2"]["R_us_default_and_single"]:
        cells = [f"{v:g}" for n in cost
                 for v in cost[n]["R_us_default_and_single"].get(t, [None, None]) if v is not None]
        rows.append(f"| {t} | " + " | ".join(cells if len(cells) == 4 else ["-", "-", *cells]) + " |")
    grow = [f"{x:.2f}x" for n in cost for x in (reps[n]["sensitivity"]["all_tasks"],
                                              cost[n]["all_tasks_growth_limit_single"])]
    return "\n".join([*rows, "| growth limit, all tasks | " + " | ".join(grow) + " |"])


def hardware_text(h: dict) -> str:
    runs, sweep = h["runs"], h["sweep"]
    ratio = ", ".join(f"{k} {v:.2f}" for k, v in runs["highest_observed_over_bound"].items())
    lines = [f"Runs compared: {runs['runs']} ({runs['pairs_checked']} task and run pairs with a bound, "
             f"{runs['pairs_without_bound']} without). Responses above the bound: {len(runs['violations'])}.",
             f"Largest observed response divided by its bound: {ratio}.", "",
             f"Overload sweep: tasks the model put within their deadline that missed: "
             f"{sweep['predicted_ok_but_missed']}; responses above the bound: "
             f"{sweep['response_above_bound']}.", "",
             "| Work scale | within deadline by the model | missed on the board |", "|---:|---|---|"]
    for r in sweep["steps"]:
        if "tasks" not in r:
            lines.append(f"| {r['scale']:g} | {r['note']} | |")
            continue
        ok = [n for n, t in r["tasks"].items() if t["bound_us"] is not None]
        miss = [n for n, t in r["tasks"].items() if t["misses"]]
        lines.append(f"| {r['scale']:g} | {'all' if len(ok) == len(r['tasks']) else ', '.join(ok) or 'none'} "
                     f"| {', '.join(miss) or 'none'} |")
    return "\n".join(lines)


def outputs() -> dict:
    reps = {n: make_report(n) for n in NAMES}
    hw = {"runs": against_hardware(), "sweep": against_sweep()}
    files = {REPORTS / f"{n}.json": json.dumps(r, indent=1) + "\n" for n, r in reps.items()}
    files[REPORTS / "hardware_comparison.json"] = json.dumps(hw, indent=1) + "\n"
    blocks = {"TABLES": "\n\n".join(table(r) for r in reps.values()), "HARDWARE": hardware_text(hw)}
    files[DOC] = fill(DOC, blocks)
    files[INTERRUPT_DOC] = fill(INTERRUPT_DOC, {"COST": interrupt_table(reps)})
    return files


def fill(path: Path, blocks: dict) -> str:
    doc = path.read_text(encoding="utf-8")
    for key, text in blocks.items():
        a, b = f"<!-- BEGIN {key} -->", f"<!-- END {key} -->"
        doc = doc[:doc.index(a) + len(a)] + "\n" + text + "\n" + doc[doc.index(b):]
    return doc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("show")
    p.add_argument("model", choices=NAMES)
    p.add_argument("--margin", type=float)
    p.add_argument("--enable-irq", action="append", default=[])
    p.add_argument("--fail-unschedulable", action="store_true")
    p = sub.add_parser("report")
    p.add_argument("--check", action="store_true", help="fail if the committed files are out of date")
    sub.add_parser("check")
    sub.add_parser("sync")
    a = ap.parse_args(argv)
    if a.cmd == "show":
        m = model.load(a.model)
        r = analyze(m, a.margin or m["spec"]["margin"], tuple(a.enable_irq))
        r["not_shown_schedulable_under"] = exceptions(m, r["margin"])
        print(json.dumps(r, indent=1))
        print(r["verdict"])
        for x in r["not_shown_schedulable_under"]:
            print("NOT SHOWN SCHEDULABLE under " + x.replace("`", ""))
        return 1 if a.fail_unschedulable and not r["all_conditionally_ok"] else 0
    if a.cmd == "report":
        stale = []
        for path, text in outputs().items():
            if a.check:
                if not path.exists() or path.read_text(encoding="utf-8") != text:
                    stale.append(str(path.relative_to(model.ROOT)))
            else:
                path.parent.mkdir(exist_ok=True)
                path.write_text(text, encoding="utf-8")
        print("out of date: " + ", ".join(stale) if stale else "reports up to date")
        return 1 if stale else 0
    bad = 0
    for n in NAMES:
        m = model.load(n)
        if a.cmd == "sync":
            m["derived"] = model.derive(m["spec"])
            (model.TASKSETS / f"{n}.json").write_text(json.dumps(m, indent=1) + "\n", encoding="utf-8")
        for d in model.check(m):
            print(f"{n}: {d}")
            bad = 1
    print("models match the source" if not bad else "models do NOT match the source")
    return bad


if __name__ == "__main__":
    raise SystemExit(main())
