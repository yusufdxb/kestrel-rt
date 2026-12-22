"""Task-set models: what comes from the firmware source, what from measurements, what is assumed.

Each tasksets/*.json has two parts:
  spec     written by hand: which app, which result files, assumed interrupt costs and their reason
  derived  written by `rta_analyze.py sync`: task table, constants, measured maxima, and hashes of
           the source files whose behaviour the analysis encodes
check() recomputes `derived` and reports every difference, so a source or result change that is not
followed by a review of the model fails the test suite.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

from .core import Irq, Kernel, ModelError, Mutex, System, Task

ROOT = Path(__file__).resolve().parents[2]
TASKSETS = Path(__file__).resolve().parent / "tasksets"

# Files whose behaviour the equations in core.py or the interrupt list encode.
REVIEWED = ["arch/armv7m/context_switch.S", "arch/armv7m/cpu.h", "kernel/ipc/flags.c",
            "kernel/ipc/mutex.c", "kernel/kernel_priv.h", "kernel/scheduler/sched.c",
            "kernel/syscall.c", "kernel/task/task.c", "kernel/time/timebase.c",
            "kernel/watchdog/supervisor.c", "drivers/adc/adc.c", "drivers/icu/icu.c",
            "drivers/timer/gpt.c", "drivers/uart/sci_uart.c", "trace/telemetry.c"]
REVIEWED_LINK = ["drivers/uart/sci1_link.c", "link/link_task.c"]


def strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", " ", text)


def read(path: str) -> str:
    return strip_comments((ROOT / path).read_text(encoding="utf-8"))


def fingerprint(path: str) -> str:
    """Hash of the code without comments and whitespace."""
    return hashlib.sha256("".join(read(path).split()).encode()).hexdigest()[:16]


def define(path: str, name: str) -> int:
    m = re.search(rf"^#define\s+{name}\s+\(?\s*(\d+)u?\b", read(path), flags=re.M)
    if not m:
        raise ModelError(f"{name} not found in {path}")
    return int(m.group(1))


def parse_tasks(app: str) -> list[dict]:
    """Every kestrel_task_cfg_t initializer in the app, in task id order."""
    text = read(app)
    consts = {"LINK_PERIOD_US": define("link/link_task.h", "LINK_PERIOD_US")}
    blocks = re.findall(r"kestrel_task_cfg_t\s+(\w+)(?:\[\w*\])?\s*=\s*\{(.*?)\};", text, flags=re.S)
    rows = []
    for _, body in blocks:
        inner = re.findall(r"\{([^{}]*)\}", body) or [body]
        for row in inner:
            f = [x.strip() for x in re.sub(r"\s+", " ", row).split(",") if x.strip()]
            if len(f) != 10:
                raise ModelError(f"{app}: task initializer has {len(f)} fields: {row}")

            def num(x):
                return consts[x] if x in consts else int(x.rstrip("u"))
            rows.append({"id": len(rows), "name": f[0].strip('"'), "priority": num(f[5]),
                         "period_us": num(f[3]), "deadline_us": num(f[4]),
                         "critical": "KTASK_CRITICAL" in f[6]})
    if not rows or len(rows) != len(re.findall(r'\{\s*"\w+"\s*,', text)):
        raise ModelError(f"{app}: task table not understood")
    return rows


def parse_mutexes(app: str) -> list[dict]:
    """kestrel_mutex_create() calls. The kernel computes the ceiling as the highest user priority."""
    text = read(app)
    calls = re.findall(r"=\s*kestrel_mutex_create\(KMUTEX_(\w+),\s*([^;]*?)\);", text)
    sets = {n: [int(p) for p in re.findall(r"KMUTEX_USER\((\d+)u\)", v)]
            for n, v in re.findall(r"const uint32_t (\w+) = ([^;]*KMUTEX_USER[^;]*);", text)}
    names = {t["priority"]: t["name"] for t in parse_tasks(app)}
    lockers = {n.upper() for n, body in re.findall(
        r"static void (\w+)_task\(void \*\w+\)\s*\{(.*?)\n\}", text, flags=re.S)
        if "kestrel_mutex_lock(" in body}
    out = []
    for protocol, users in calls:
        prios = sets.get(users.strip()) or [int(p) for p in re.findall(r"KMUTEX_USER\((\d+)u\)", users)]
        if not prios or {names.get(p) for p in prios} != lockers:
            raise ModelError(f"{app}: declared mutex users {prios} are not the tasks that lock")
        out.append({"protocol": protocol.lower(), "ceiling": max(prios),
                    "users": sorted(names[p] for p in prios)})
    if len(out) != text.count("kestrel_mutex_create("):
        raise ModelError(f"{app}: mutex creation not understood")
    return out


def parse_bodies(app: str) -> dict:
    """Busy-wait and sleep times of tasks written with spin_ticks() (the inversion demo)."""
    out = {}
    text = read(app)
    for name, body in re.findall(r"static void (\w+)_task\(void \*\w+\)\s*\{(.*?)\n\}", text, flags=re.S):
        spins = [int(x) for x in re.findall(r"spin_ticks\((\d+)u \* 48u\)", body)]
        sleeps = [int(x) for x in re.findall(r"kestrel_sleep_us\((\d+)u\)", body)]
        if spins or sleeps:
            out[name.upper()] = {"spin_us": spins, "sleep_us": sleeps,
                                 "svcs": len(re.findall(r"kestrel_(?:mutex|trace)\w*\(", body))}
    return out


def routed_lines() -> dict:
    """NVIC line -> priority macro for every interrupt the firmware can route."""
    out = {}
    for path in sorted(ROOT.glob("drivers/*/*.c")) + sorted(ROOT.glob("kernel/*/*.c")):
        for line, prio in re.findall(r"icu_route(?:_mode)?\(\s*(IRQ_LINE_\w+)[^;]*?(KPRIO_\w+)",
                                     strip_comments(path.read_text(encoding="utf-8"))):
            out[line] = prio
    return out


def status(path: str) -> tuple[dict, dict, dict]:
    d = json.loads((ROOT / path).read_text(encoding="utf-8"))
    if "ra4_after" in d:
        return d["ra4_after"]["status"], {t["id"]: t for t in d["ra4_after"]["tasks"]}, {}
    if d.get("kernel_tasks_after"):  # results/phase2: the same runs, read again a few seconds later
        return d["kernel_status_after"], {t["id"]: t for t in d["kernel_tasks_after"]}, {}
    return (d.get("status_last") or {}, {t["id"]: t for t in d.get("status_tasks") or []},
            d.get("histograms") or {})


MAXIMA_KEY = re.compile(r"wcet|exec.*max|max.*cyc")


def has_maxima(o) -> bool:
    if isinstance(o, dict):
        return any(MAXIMA_KEY.search(k) or has_maxima(v) for k, v in o.items())
    return isinstance(o, list) and any(map(has_maxima, o))


def maxima(path: str) -> tuple[dict, dict]:
    """Longest execution per task id and kernel maxima, from any layout used in results/."""
    st, tasks, hist = status(path)
    if tasks:
        return ({i: t["wcet_cyc"] for i, t in tasks.items()},
                {"alarm": st.get("max_alarm_cyc", 0), "pendsv": st.get("max_pendsv_cyc", 0),
                 "svc": st.get("max_crit_cyc", 0),
                 "latency": (hist.get("irq_latency_ticks") or {}).get("max") or 0})
    out = {}
    for step in json.loads((ROOT / path).read_text(encoding="utf-8")).get("steps", []):
        for name, t in step.get("tasks", {}).items():
            c = t.get("wcet_cycles_lifetime_max") or round((t.get("exec_max_us") or 0) * 48)
            i = HOST_TASK_IDS[name]
            out[i] = max(out.get(i, 0), c)
    if not out:
        raise ModelError(f"{path}: carries maxima in an unknown layout")
    return out, {}


# Numbering used by the host tools and the kernel for the benchmark tasks (host/experiment.py).
HOST_TASK_IDS = {"control": 0, "safety": 1, "sensor": 2, "comms": 3, "health": 4, "logger": 5}


def recorded_runs(phase2: bool) -> list[str]:
    """Every committed file with Kestrel maxima, of images with or without the link task. Files are
    recognised by their keys, whatever their layout; an unknown layout is an error, not a skip."""
    out = []
    for p in sorted((ROOT / "results").glob("**/*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        rel = str(p.relative_to(ROOT))
        system = d.get("system", "") if isinstance(d, dict) else ""
        if re.search(r"freertos|zephyr|superloop", f"{system} {p.name}") or not has_maxima(d):
            continue
        if (6 in maxima(rel)[0]) == phase2:
            out.append(rel)
    return out


def group_runs(spec: dict, group: str) -> list[str]:
    pattern = next(g["pattern"] for g in spec["excluded_runs"] if g["group"] == group)
    return [r for phase2 in (False, True) for r in recorded_runs(phase2) if re.fullmatch(pattern, r)]


def with_group(model: dict, group: str) -> dict:
    """The same model with an excluded group of runs, or its excluded task, added to the inputs."""
    spec = dict(model["spec"])
    spec["exec_results"] = sorted({*spec["exec_results"], *group_runs(spec, group)})
    spec["excluded_runs"] = [g for g in spec["excluded_runs"] if g["group"] != group]
    return {"spec": spec, "derived": derive(spec)}


def derive(spec: dict) -> dict:
    app = spec["app"]
    tasks = parse_tasks(app)
    bodies = parse_bodies(app)
    exec_max = {}
    names = {t["id"]: t["name"] for t in tasks}
    for f in spec["exec_results"]:
        for tid, c in maxima(f)[0].items():
            unused = any(g.get("only_task") == names.get(tid) and re.fullmatch(g["pattern"], f)
                         for g in spec["excluded_runs"] if "only_task" in g)
            if not unused and c > exec_max.get(tid, (0, ""))[0]:
                exec_max[tid] = (c, f)
    alias = spec.get("exec_result_ids", {})
    for t in tasks:
        if t["name"] in bodies:
            t.update(bodies[t["name"]], exec_basis="busy-wait constants in the source")
        elif t["period_us"]:
            tid = alias.get(t["name"], t["id"])
            if tid not in exec_max:
                raise ModelError(f"{app}: no recorded execution time for task {t['name']}")
            c, f = exec_max[tid]
            t.update(exec_max_cyc=c, exec_basis=f)
    kernel = {"alarm": 0, "pendsv": 0, "svc": 0, "latency": 0}
    source = {}
    for f in spec["exec_results"] + spec["kernel_results"]:
        seen = maxima(f)[1]
        for k, v in seen.items():
            if v > kernel[k]:
                kernel[k], source[k] = v, f
    link = "link" in {t["name"] for t in tasks}
    return {
        "tasks": tasks, "mutexes": parse_mutexes(app),
        "kernel_max_cyc": kernel, "kernel_max_source": source,
        "constants": {
            "supervisor_period_us": define("kernel/kernel_priv.h", "KSUPERVISOR_PERIOD_US"),
            "adc_sample_hz": define("drivers/adc/adc.h", "ADC_SAMPLE_HZ"),
            "link_baud": define("drivers/uart/sci1_link.h", "LINK_BAUD"),
            "link_err_storm": define("drivers/uart/sci1_link.h", "LINK_ERR_STORM"),
            "link_period_us": define("link/link_task.h", "LINK_PERIOD_US"),
            "frame_overhead_bytes": define("trace/frame.h", "KFRAME_OVERHEAD"),
            "host_baud": int(re.search(r"uart_init\((\d+)u", read("trace/telemetry.c")).group(1)),
        },
        "interrupt_lines": routed_lines(),
        "reviewed_source": {p: fingerprint(p) for p in
                            sorted([app, *REVIEWED, *(REVIEWED_LINK if link else [])])},
    }


def load(name: str) -> dict:
    return json.loads((TASKSETS / f"{name}.json").read_text(encoding="utf-8"))


def check(model: dict) -> list[str]:
    """Differences between the stored model and the current source and results."""
    fresh = json.loads(json.dumps(derive(model["spec"])))
    old = model.get("derived", {})
    diffs = [f"{k}: stored {json.dumps(old.get(k))} != current {json.dumps(v)}"
             for k, v in fresh.items() if old.get(k) != v]
    if model["spec"]["excluded_runs"]:
        used = set(model["spec"]["exec_results"])
        for run in recorded_runs("link" in {t["name"] for t in fresh["tasks"]}):
            excluded = any(re.fullmatch(g["pattern"], run) for g in model["spec"]["excluded_runs"]
                           if "only_task" not in g)
            if excluded == (run in used):
                diffs.append(f"{run}: must be either an input or in excluded_runs with a reason")
    covered = set(model["spec"]["not_used"])
    for q in model["spec"]["interrupts"]:
        covered.update(q["lines"])
    lines = set(fresh["interrupt_lines"])
    if covered != lines:
        diffs.append(f"interrupt lines not covered or unknown: {sorted(covered ^ lines)}")
    return diffs


def interrupts(model: dict, enable: tuple = ()) -> tuple:
    """Arrival models. Rates follow from driver constants, costs are the assumed ones in spec."""
    c = model["derived"]["constants"]
    clk = model["spec"]["clock_hz"]
    link_T = c["link_period_us"] * clk // 1_000_000
    host_char = clk * 10 // c["host_baud"]
    # telemetry_send() publishes whole frames, the smallest with 8 payload bytes, so each DMA chunk
    # carries at least one frame. J adds one chunk for the split at the ring wrap.
    chunk = host_char * (c["frame_overhead_bytes"] + 8)
    link_char = clk * 10 // c["link_baud"]
    arrivals = {
        "adc_trigger": {"T": clk // c["adc_sample_hz"]},
        "adc_scan_end": {"T": clk // c["adc_sample_hz"], "J": clk // 10_000},
        "host_tx_chunk": {"T": chunk, "J": chunk},
        "host_rx_error": {"T": host_char},
        "link_tx_chunk": {"T": link_T, "J": link_T},
        # The error counter is cleared by every link_task job, and reception is only muted at
        # link_err_storm errors, so each side of a job can see a full burst.
        "link_rx_error": {"T": link_char, "burst": c["link_err_storm"], "window": link_T,
                          "window_jitter": link_T},
        "timebase_overflow": {"T": 1 << 32},
    }
    out = []
    names = {q["name"] for q in model["spec"]["interrupts"]}
    if set(enable) - names:
        raise ModelError(f"unknown interrupt {sorted(set(enable) - names)}, known: {sorted(names)}")
    for q in model["spec"]["interrupts"]:
        if q["name"] in arrivals and (q["enabled"] or q["name"] in enable):
            out.append(Irq(q["name"], q["cost_cyc"], **arrivals[q["name"]]))
    return tuple(out)


def build(model: dict, *, margin: float | None = None, exec_margin: float | None = None,
          enable: tuple = (), exec_cyc: dict | None = None, kernel_cyc: dict | None = None) -> System:
    """margin multiplies every measured number; exec_margin replaces it for task execution times."""
    spec, der = model["spec"], model["derived"]
    m = spec["margin"] if margin is None else margin
    em = m if exec_margin is None else exec_margin
    us = spec["clock_hz"] // 1_000_000
    km = kernel_cyc or der["kernel_max_cyc"]
    un = spec["unmeasured_cyc"]
    kernel = Kernel(alarm=math.ceil(m * km["alarm"]) + un["timer_isr"],
                    pendsv=math.ceil(m * km["pendsv"]) + un["pendsv"],
                    svc=math.ceil(m * km["svc"]) + un["svc"], latency=math.ceil(m * km["latency"]),
                    supervisor_T=der["constants"]["supervisor_period_us"] * us)
    tasks, bodies = [], {}
    for t in der["tasks"]:
        C = 0
        sleeps = t.get("sleep_us", [])
        if "spin_us" in t:
            C = sum(t["spin_us"]) * us + t["svcs"] * kernel.svc + spec["body_overhead_us"] * us
            bodies[t["name"]] = C
        elif t["period_us"]:
            C = math.ceil(em * (exec_cyc or {}).get(t["name"], t["exec_max_cyc"]))
        tasks.append(Task(t["name"], t["priority"], t["period_us"] * us, t["deadline_us"] * us, C,
                          n_susp=len(sleeps), susp=sum(sleeps) * us, critical=t["critical"]))
    mutexes = []
    for x in der["mutexes"]:
        if x["protocol"] != spec["mutex_protocol"]:
            continue  # the demo creates one mutex per protocol and uses one at a time
        # The whole job is an upper limit for the time the mutex is held.
        cs = {u: bodies[u] for u in x["users"]}
        mutexes.append(Mutex(x["protocol"], x["protocol"], x["ceiling"], cs))
    return System(tuple(tasks), tuple(mutexes), interrupts(model, enable), kernel)
