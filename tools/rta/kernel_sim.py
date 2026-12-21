"""Random task sets for tests/kernel_sim.c, which runs the real scheduler on simulated hardware."""
from __future__ import annotations

import random
import subprocess
from pathlib import Path

from .core import Irq, Kernel, Mutex, System, Task

ROOT = Path(__file__).resolve().parents[2]
US = 48  # cycles per microsecond


def build() -> Path:
    subprocess.run(["make", "-s", "-C", str(ROOT / "tests"), "build/kernel_sim", "WERROR="], check=True,
                   stdout=subprocess.DEVNULL)
    return ROOT / "tests/build/kernel_sim"


def random_case(rng: random.Random, features: bool) -> dict:
    """features=False: independent tasks, D = T, no overhead, synchronous release (exact case).
    features=True: offsets, D < T, ceiling mutexes, self-suspension, interrupts, kernel costs."""
    n = rng.randint(2, 7)
    prios = rng.sample(range(1, 8), n)
    n_mutex = rng.randint(0, 2) if features else 0
    kernel = Kernel()
    if features:
        kernel = Kernel(alarm=rng.randint(200, 1500), pendsv=rng.randint(100, 1100),
                        svc=rng.randint(60, 600), supervisor_T=5000 * US)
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
            irqs.append(Irq(f"q{k}", rng.randint(50, 900), rng.randint(6000, 60000)))
    return {"system": System(tuple(tasks), mutexes, tuple(irqs), kernel), "scripts": scripts,
            "offsets": offsets, "irq_offsets": [rng.randrange(q.T) for q in irqs],
            "preload": rng.choice([0, 0xFFFF0000, 0xFFF00000, rng.randrange(1 << 32)])}


def encode(case: dict, horizon_us: int) -> str:
    s = case["system"]
    k = s.kernel
    out = [f"{len(s.tasks)} {len(s.mutexes)} {len(s.irqs)} {k.alarm} {k.pendsv} {k.svc} "
           f"{horizon_us} {case['preload']}"]
    out += [f"1 {m.ceiling}" for m in s.mutexes]
    out += [f"{q.C} {q.T} {off}" for q, off in zip(s.irqs, case["irq_offsets"])]
    for t, script, off in zip(s.tasks, case["scripts"], case["offsets"]):
        out.append(f"{t.prio} {t.T // US} {t.D // US} {off} {len(script)} "
                   + " ".join(f"{op} {arg}" for op, arg in script))
    return "\n".join(out)


def simulate(cases: list[dict], horizon_us: int = 80_000) -> list[list[dict]]:
    text = "\n".join(encode(c, horizon_us) for c in cases) + "\n"
    p = subprocess.run([str(build())], input=text, capture_output=True, text=True, check=True)
    rows = iter(p.stdout.splitlines())
    keys = ("max_response", "misses", "overruns", "jobs", "grid")
    return [[dict(zip(keys, map(int, next(rows).split()))) for _ in c["system"].tasks]
            for c in cases]
