"""Response-time analysis for the scheduler Kestrel-RT implements. All times are integer cycles.

For task i, with w measured from the start of its level-i busy period (hp = higher priority):

    w = B_i + C_i + own overhead
        + sum over j in hp(i)      of ceil((w + J_j) / T_j) * (C_j + S_j + O_j)
        + sum over every task j    of timer interrupts caused by j in w
        + supervisor timer interrupts and device interrupts in w
    R_i = J_i + w

What is specific to this kernel:
  - Timer interrupts outrank every task, so releases of LOWER priority tasks delay higher ones.
    They are charged to every task, not only to the releasing task.
  - A task with D < T causes two timer interrupts per period: the kernel arms the deadline and does
    not cancel it when the job ends early.
  - The supervisor runs inside the timer interrupt on its own period, and each run is followed by
    one empty timer interrupt: k_alarm_isr() computes the next alarm from the old, already expired
    supervisor time, so the alarm is pended again at once. Every recorded run shows it (1.2 timer
    interrupts per 1 ms control job, i.e. one extra per 5 ms). supervisor_alarms counts both; it is
    1 for the experimental KESTREL_EXP_SINGLE_ALARM build.
  - KMUTEX_CEILING is immediate priority ceiling: blocking is one critical section. A job that
    suspends itself n times can be blocked once per resumption, so n + 1 times.
  - Self-suspension is treated as execution (suspension-oblivious analysis, which is safe).
  - KMUTEX_PLAIN has no inversion control: no task at or below its highest user gets a bound.
  - Only 0 < D <= T is accepted: kestrel_task_create() rejects anything else, and the kernel skips
    a release that finds the previous job active, so no backlog ever builds up. Hence only the first
    job of the busy period matters.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

MAX_ITER = 1_000_000


class ModelError(ValueError):
    """The task set is not one this kernel would run, or this analysis does not cover it."""


@dataclass(frozen=True)
class Task:
    name: str
    prio: int  # higher value runs first
    T: int  # 0: aperiodic (allowed only below every periodic task)
    D: int
    C: int  # execution, including the task's own system calls except the job-end one
    J: int = 0
    n_susp: int = 0
    susp: int = 0  # total self-suspension per job
    critical: bool = False


@dataclass(frozen=True)
class Mutex:
    name: str
    protocol: str  # "ceiling" or "plain"
    ceiling: int
    cs: dict = field(default_factory=dict)  # task name -> longest hold, lock call to unlock return


@dataclass(frozen=True)
class Irq:
    """Sporadic source. With burst > 0 at most `burst` arrivals fall between two consecutive resets
    of a counter that is reset every `window` cycles with release jitter `window_jitter`."""

    name: str
    C: int
    T: int
    J: int = 0
    burst: int = 0
    window: int = 0
    window_jitter: int = 0

    def arrivals(self, w: int) -> int:
        n = ceil_div(w + self.J, self.T)
        if self.burst:
            n = min(n, self.burst * (ceil_div(w + self.window_jitter, self.window) + 1))
        return n

    def utilization(self) -> float:
        u = self.C / self.T
        return min(u, self.burst * self.C / self.window) if self.burst else u


@dataclass(frozen=True)
class Kernel:
    alarm: int = 0  # one timer interrupt, entry to exit
    pendsv: int = 0  # one context switch, entry to exit
    svc: int = 0  # longest system call, entry to exit (interrupts masked)
    latency: int = 0  # extra delay before a pending timer interrupt is taken
    supervisor_T: int = 0
    supervisor_alarms: int = 2  # timer interrupts per supervisor period


@dataclass(frozen=True)
class System:
    tasks: tuple
    mutexes: tuple = ()
    irqs: tuple = ()
    kernel: Kernel = Kernel()


@dataclass(frozen=True)
class Result:
    name: str
    prio: int
    critical: bool
    D: int
    C: int
    B: int
    R: int | None  # None: no bound. A value above D is the first-job fixed point, not a bound
    ok: bool
    reason: str
    terms: dict


def ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def validate(s: System) -> None:
    names = [t.name for t in s.tasks]
    if len(set(names)) != len(names):
        raise ModelError("duplicate task name")
    if len({t.prio for t in s.tasks}) != len(s.tasks):
        raise ModelError("equal priorities: the kernel requires unique ones (no round robin)")
    periodic = [t for t in s.tasks if t.T]
    for t in periodic:
        if not 0 < t.D <= t.T:
            raise ModelError(f"{t.name}: needs 0 < D <= T, got D={t.D} T={t.T}")
        if min(t.C, t.J, t.susp, t.n_susp) < 0 or bool(t.susp) != bool(t.n_susp):
            raise ModelError(f"{t.name}: bad execution, jitter or suspension")
    for a in s.tasks:
        if not a.T and any(a.prio > t.prio for t in periodic):
            raise ModelError(f"{a.name}: aperiodic above a periodic task, interference unbounded")
    prio = {t.name: t.prio for t in s.tasks}
    for m in s.mutexes:
        if m.protocol not in ("ceiling", "plain"):
            raise ModelError(f"{m.name}: unknown protocol {m.protocol}")
        for user in m.cs:
            if user not in prio:
                raise ModelError(f"{m.name}: unknown user {user}")
            if m.protocol == "ceiling" and prio[user] > m.ceiling:
                raise ModelError(f"{m.name}: {user} outranks the ceiling (kernel returns KE_PERM)")
    for q in s.irqs:
        if q.T <= 0 or q.C < 0 or (q.burst and q.window <= 0):
            raise ModelError(f"{q.name}: bad interrupt parameters")


def mutex_blocking(s: System, t: Task) -> int | None:
    """Longest critical section of a lower-priority task that can delay t; None if unbounded."""
    prio = {u.name: u.prio for u in s.tasks}
    worst = 0
    for m in s.mutexes:
        lower = [cs for user, cs in m.cs.items() if prio[user] < t.prio]
        if m.protocol == "plain":
            # A user can wait for the holder while others run. That delays it without limit and also
            # shifts its interference on everything below it.
            if len(m.cs) > 1 and t.prio <= max(prio[user] for user in m.cs):
                return None
        elif m.ceiling >= t.prio:
            worst = max([worst, *lower])
    return worst


def response(s: System, t: Task) -> Result:
    k = s.kernel
    periodic = [u for u in s.tasks if u.T]
    hp = [u for u in periodic if u.prio > t.prio]
    resumes = t.n_susp + 1

    def result(r, ok, reason, b=0, terms=None):
        return Result(t.name, t.prio, t.critical, t.D, t.C, b, r, ok, reason, terms or {})

    mb = mutex_blocking(s, t)
    if mb is None:
        return result(None, False, "no bound: plain mutex allows unbounded priority inversion")
    blocking = resumes * (max(k.svc, k.pendsv) + k.latency + mb)
    # Own switch-in per resumption and the sleep calls. The job-end call comes after completion.
    own = t.C + t.susp + resumes * k.pendsv + t.n_susp * k.svc
    cost = {u.name: u.C + u.susp + (u.n_susp + 1) * (2 * k.pendsv + k.svc) for u in hp}

    def demand(w: int) -> dict:
        timer = 0
        for u in periodic:
            timer += (2 if u.D < u.T else 1) * ceil_div(w + u.J, u.T)
            # The wake-up instant drifts within the job, by at most the deadline.
            timer += u.n_susp * ceil_div(w + u.D, u.T) if u.n_susp else 0
        if k.supervisor_T:
            timer += k.supervisor_alarms * ceil_div(w, k.supervisor_T)
        return {
            "tasks": sum(ceil_div(w + u.J, u.T) * cost[u.name] for u in hp),
            "timer": timer * k.alarm,
            "irq": sum(q.arrivals(w) * q.C for q in s.irqs),
        }

    load = sum(cost[u.name] / u.T for u in hp) + own / t.T + sum(q.utilization() for q in s.irqs)
    load += sum(((2 if u.D < u.T else 1) + u.n_susp) * k.alarm / u.T for u in periodic)
    load += k.supervisor_alarms * k.alarm / k.supervisor_T if k.supervisor_T else 0.0
    w = max(1, blocking + own)
    for _ in range(MAX_ITER):
        d = demand(w)
        nxt = max(1, blocking + own + sum(d.values()))
        if nxt == w:
            r = w + t.J
            ok = r <= t.D
            why = "within deadline if the inputs hold" if ok else "bound exceeds deadline"
            return result(r, ok, why, blocking, {"own": own, **d})
        w = nxt
        if w + t.J > t.D and load >= 1.0:
            return result(None, False, f"overutilized at this priority (load {load:.2f})", blocking)
    return result(None, False, "did not converge", blocking)


def analyze(s: System) -> list[Result]:
    validate(s)
    return [response(s, t) for t in sorted(s.tasks, key=lambda u: -u.prio) if t.T]


def schedulable(s: System, critical_only: bool = False) -> bool:
    return all(r.ok for r in analyze(s) if r.critical or not critical_only)


def scale_tasks(s: System, factor: float, only: str | None = None) -> System:
    """Scale execution times. Critical sections are part of execution and scale with it."""
    def hit(name):
        return only is None or name == only
    tasks = tuple(replace(t, C=math.ceil(t.C * factor)) if hit(t.name) else t for t in s.tasks)
    mutexes = tuple(replace(m, cs={u: math.ceil(c * factor) if hit(u) else c
                                   for u, c in m.cs.items()}) for m in s.mutexes)
    return replace(s, tasks=tasks, mutexes=mutexes)


def scale_irqs(s: System, factor: float) -> System:
    return replace(s, irqs=tuple(replace(q, C=math.ceil(q.C * factor)) for q in s.irqs))


def scale_kernel(s: System, factor: float) -> System:
    k = s.kernel
    return replace(s, kernel=replace(k, alarm=math.ceil(k.alarm * factor),
                                     pendsv=math.ceil(k.pendsv * factor),
                                     svc=math.ceil(k.svc * factor),
                                     latency=math.ceil(k.latency * factor)))


def largest_factor(transform, critical_only: bool = False, limit: int = 100_000) -> float:
    """Largest factor, in steps of 0.001, for which transform(factor) stays schedulable. Demand is
    monotone in every cost, so bisection is valid. Returns limit/1000 if nothing fails."""
    def ok(milli):
        return schedulable(transform(milli / 1000.0), critical_only)
    if not ok(0):
        return 0.0
    if ok(limit):
        return limit / 1000.0
    lo, hi = 0, limit
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if ok(mid) else (lo, mid)
    return lo / 1000.0
