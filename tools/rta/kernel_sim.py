"""Random task sets for tests/kernel_sim.c, which runs the real scheduler on simulated hardware."""
from __future__ import annotations

import random
import subprocess
from pathlib import Path

from .core import Irq, Kernel, Mutex, System, Task

ROOT = Path(__file__).resolve().parents[2]
US = 48  # cycles per microsecond


def build(single_alarm: bool = False) -> Path:
    name = "build/kernel_sim" + ("_single_alarm" if single_alarm else "")
    subprocess.run(["make", "-s", "-C", str(ROOT / "tests"), name, "WERROR="], check=True,
                   stdout=subprocess.DEVNULL)
    return ROOT / "tests" / name


def random_irq(rng: random.Random, name: str) -> Irq:
    if rng.random() < 0.3:
        window = rng.randint(100, 5000) * US
        return Irq(name, rng.randint(50, 300), rng.randint(480, 2000), burst=rng.randint(2, 32),
                   window=window, window_jitter=rng.randint(0, window // 2))
    T = rng.randint(6000, 60000)
    return Irq(name, rng.randint(50, 900), T, J=rng.choice([0, rng.randint(0, T - 1)]))


def random_case(rng: random.Random, features: bool) -> dict:
    """features=False: independent tasks, D = T, no overhead, synchronous release (exact case).
    features=True: offsets, D < T, ceiling mutexes, self-suspension, interrupts, kernel costs."""
    n = rng.randint(2, 7)
    prios = rng.sample(range(1, 8), n)
    n_mutex = rng.randint(0, 2) if features else 0
    kernel = Kernel()
    if features:
        kernel = Kernel(alarm=rng.randint(200, 1500), pendsv=rng.randint(100, 1100),
                        svc=rng.randint(60, 600), latency=rng.choice([0, rng.randint(1, 800)]),
                        supervisor_T=5000 * US)
    target = rng.uniform(0.3, 0.98 if not features else 0.75)
    weights = [rng.random() + 0.05 for _ in range(n)]
    tasks, scripts, offsets = [], [], []
    holds = [dict() for _ in range(n_mutex)]
    # Harmonic-friendly periods keep the hyperperiod, and so the simulated time, short.
    base = [1000, 2000, 2500, 4000, 5000, 8000, 10000, 20000]
    ordered = sorted((rng.choice(base) for _ in range(n)))
    if rng.random() < 0.3:
        rng.shuffle(ordered)  # not only rate-monotonic assignments
    for i, prio in enumerate(sorted(prios, reverse=True)):
        T = ordered[i]
        budget = max(300, int(target * weights[i] / sum(weights) * T * US))
        D = rng.randrange(T // 2, T + 1, 10) if features and rng.random() < 0.4 else T
        script, C, n_susp, susp = [], 0, 0, 0
        chunks = rng.randint(1, 4) if features else 1
        for _ in range(chunks):
            run = max(1, budget // chunks)
            script.append(("R", run))
            C += run
            if features and n_mutex and rng.random() < 0.5:
                m = rng.randrange(n_mutex)
                hold = max(1, int(run * rng.uniform(0.05, 0.6)))
                script += [("L", m), ("R", hold), ("U", m)]
                C += hold + 2 * kernel.svc
                name = f"t{prio}"
                holds[m][name] = max(holds[m].get(name, 0), hold + 2 * kernel.svc)
            elif features and rng.random() < 0.15:
                us = rng.randrange(20, max(30, T // 10), 10)
                script.append(("S", us))
                n_susp, susp = n_susp + 1, susp + us * US
        tasks.append(Task(f"t{prio}", prio, T * US, D * US, C, n_susp=n_susp, susp=susp))
        scripts.append(script)
        offsets.append(rng.randrange(0, T, 10) if features and rng.random() < 0.6 else 0)
    mutexes = tuple(Mutex(f"m{k}", "ceiling", max([int(u[1:]) for u in h] or [7]), h)
                    for k, h in enumerate(holds))
    irqs = []
    if features:
        for k in range(rng.randint(0, 2)):
            irqs.append(random_irq(rng, f"q{k}"))
    return {"system": System(tuple(tasks), mutexes, tuple(irqs), kernel), "scripts": scripts,
            "offsets": offsets, "irq_offsets": [rng.randrange(q.T) for q in irqs],
            "preload": rng.choice([0, 0xFFFF0000, 0xFFF00000, rng.randrange(1 << 32)])}


def encode(case: dict, horizon_us: int) -> str:
    s = case["system"]
    k = s.kernel
    out = [f"{len(s.tasks)} {len(s.mutexes)} {len(s.irqs)} {k.alarm} {k.pendsv} {k.svc} "
           f"{horizon_us} {case['preload']} {case.get('read_step', 0)} {k.latency}"]
    # The kernel derives the ceiling from the users. An unused mutex still needs one.
    out += [f"1 {sum(1 << int(u[1:]) for u in m.cs) | 1 << m.ceiling}" for m in s.mutexes]
    out += [f"{q.C} {q.T} {off} {q.J} {q.burst} {q.window} {q.window_jitter}" for q, off in zip(s.irqs, case["irq_offsets"])]
    for t, script, off in zip(s.tasks, case["scripts"], case["offsets"]):
        out.append(f"{t.prio} {t.T // US} {t.D // US} {round(off * US)} {len(script)} "
                   + " ".join(f"{op} {arg}" for op, arg in script))
    return "\n".join(out)


def tight_case(rng: random.Random) -> dict:
    """Few short jobs with releases, system calls and switches crowded together, and many costs set
    to zero. The timer interrupt costs at least 96 cycles, because the kernel requests it up to 96
    cycles early and would otherwise repeat it. The bound is then nearly reached, so that each single term of it matters."""
    def some(lo, hi, p=0.5):
        return rng.randint(lo, hi) if rng.random() < p else 0
    k = Kernel(alarm=rng.choice([96, 96, 900]), pendsv=some(1000, 4000), svc=some(1000, 4000),
               latency=some(1000, 4000, 0.3), supervisor_T=5000 * US)
    n = rng.randint(1, 3)
    prios = sorted(rng.sample(range(1, 7), n), reverse=True)
    T = 10_000 * US
    tasks, scripts, offsets, hold = [], [], [], {}
    for i, prio in enumerate(prios):
        lowest = i == n - 1 and n > 1
        script, C, n_susp, T_task = [], 0, 0, T
        for _ in range(rng.randint(3, 10) if lowest else rng.randint(1, 3)):
            run = rng.randint(1, 1500)
            script.append(("R", run))
            C += run
            if lowest:  # nothing but system calls with short gaps
                run = rng.choice([1, rng.randint(1, 1500)])
                script += [("L", 0), ("R", run), ("U", 0)]
                C += run + 2 * k.svc
                hold[f"t{prio}"] = max(hold.get(f"t{prio}", 0), run + 2 * k.svc)
        if not lowest and rng.random() < 0.4:
            script.insert(1, ("S", rng.choice([1, 5, rng.randint(10, 60)])))
            n_susp = 1
        elif i == 0 and rng.random() < 0.3:
            # Late in one job and early in the next: executions of two jobs move together.
            script.insert(0, ("X", rng.randint(700, 990)))
            n_susp, T_task = 1, 1000 * US
        susp = sum(a for op, a in script if op in "SX") * US
        D = rng.choice([T, T - 48 * rng.randint(1, 5000)]) if T_task == T else T_task
        tasks.append(Task(f"t{prio}", prio, T_task, D, C, n_susp=n_susp, susp=susp))
        scripts.append(script)
        offsets.append((2000 * US + rng.randint(0, 30000)) / US)
    irqs = ()
    if rng.random() < 0.3:
        T = rng.randint(4000, 30000)
        irqs = (Irq("q0", rng.randint(500, 3000), T, J=rng.randint(T // 2, T - 1)),)
    elif rng.random() < 0.4:
        gap, burst = rng.randint(480, 1000), rng.randint(2, 6)
        window = burst * gap + rng.randint(1000, 20000)
        irqs = (Irq("q0", rng.randint(200, 450), gap, burst=burst, window=window,
                    window_jitter=rng.randint(0, window // 2)),)
    ceiling = max(prios) if rng.random() < 0.5 else min(prios)
    return {"system": System(tuple(tasks), (Mutex("m0", "ceiling", ceiling, hold),), irqs, k),
            "scripts": scripts, "offsets": offsets,
            "irq_offsets": [2000 * US + rng.randint(-20000, 30000) for _ in irqs],
            "preload": rng.randrange(1 << 32)}


def boundary_case(rng: random.Random) -> dict:
    """Releases, deadlines and wake-ups within +-400 cycles of a supervisor tick, while time passes
    inside the timer interrupt itself."""
    n = rng.randint(1, 5)
    tick, svc = 5000 * US, rng.randint(60, 600)
    tasks, scripts, offsets = [], [], []
    for prio in sorted(rng.sample(range(1, 8), n), reverse=True):
        T = rng.choice([5000, 10000])
        D = rng.choice([T, T, T - 5000 + 2500, 5000])
        near = rng.randint(-400, 400) + (0 if D % 5000 == 0 else tick // 2)
        run = rng.choice([rng.randint(100, 20000), D * US + rng.randint(-3000, 3000)])
        script = [("R", max(1, run))]
        if rng.random() < 0.4:
            script = [("S", rng.choice([1, 2, 3, 4999, 5000, 5001])), ("R", rng.randint(1, 3000))]
        tasks.append(Task(f"t{prio}", prio, T * US, D * US, sum(a for op, a in script if op == "R")))
        scripts.append(script)
        offsets.append((tick + near) / US)
    k = Kernel(alarm=rng.choice([0, 1, 40, 95, 96, 97, 400, 1500]), pendsv=rng.randint(0, 900),
               svc=svc, supervisor_T=tick)
    return {"system": System(tuple(tasks), kernel=k), "scripts": scripts, "offsets": offsets,
            "irq_offsets": [], "preload": rng.choice([0, 0xFFFF0000, rng.randrange(1 << 32)]),
            "read_step": rng.choice([1, 3, 10, 47, 96, 130])}


def run(cases: list[dict], horizon_us: int = 80_000, single_alarm: bool = False) -> list[dict]:
    """Per case: tasks (one dict each), alarms, empty (timer interrupts with nothing due), ticks."""
    text = "\n".join(encode(c, horizon_us) for c in cases) + "\n"
    p = subprocess.run([str(build(single_alarm))], input=text, capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(p.stderr)
    rows = (list(map(int, ln.split())) for ln in p.stdout.splitlines())
    keys = ("max_response", "misses", "overruns", "jobs", "grid")
    return [{"tasks": [dict(zip(keys, next(rows))) for _ in c["system"].tasks],
             **dict(zip(("alarms", "empty", "ticks"), next(rows)))} for c in cases]


def simulate(cases: list[dict], horizon_us: int = 80_000) -> list[list[dict]]:
    return [r["tasks"] for r in run(cases, horizon_us)]
