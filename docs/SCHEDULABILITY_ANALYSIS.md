# Schedulability analysis

Response-time analysis of the three Kestrel-RT task sets, in `tools/rta/`. **The result is conditional.** It says
which deadlines hold if no job runs longer than 1.25 times the longest execution observed on one board, kernel
overheads stay within 1.25 times theirs, and interrupt costs, which are estimates, are right. No worst-case
execution time (WCET) is known for this system, so nothing here is a guarantee.

For Phase 2 the margin is thin: the verdict fails if kernel overheads grow another 1.05x or interrupt costs 1.18x,
and it does not extend to receive-error bursts on either UART.

```bash
python3 tools/rta/rta_analyze.py show phase2        # one task set; --margin, --enable-irq
python3 tools/rta/rta_analyze.py report             # regenerate reports/*.json and the tables below
python3 tools/rta/rta_analyze.py check              # do the models still match the firmware source?
python3 -m unittest discover -s tools/rta           # known answers, real scheduler, source match
```

## 1. Equation

For task i, with every quantity in CPU cycles:

    w = B_i + own_i + sum over higher priority j of ceil((w + J_j) / T_j) * (C_j + S_j + (n_j + 1)(2P + V))
          + A * (timer interrupts in w)  +  sum over device interrupts q of N_q(w) * C_q
    R_i = J_i + w

    own_i = C_i + S_i + (n_i + 1) P + n_i V
    B_i   = (n_i + 1) * (max(V, P) + L + longest critical section that can block i)

A: one timer interrupt. P: one context switch (PendSV). V: longest system call. L: largest interrupt latency.
S, n: length and number of self-suspensions per job. The smallest solution bounds the response if it is at most
D. This is a sufficient test: blocking, latency and overheads are taken at their maxima together.

How each term follows from the kernel source:

| Term | Kernel behaviour |
|---|---|
| Mutex blocking | `KMUTEX_CEILING` raises the holder to level `2 * ceiling + 1` at lock time. This is the immediate priority ceiling protocol, so a job is blocked by at most one critical section, before it starts. A job that sleeps can be blocked again each time it resumes. |
| `KMUTEX_PLAIN` | No inversion control. The analysis gives no bound to any task at or below the highest user. |
| Timer interrupts | One interrupt serves every release, and it outranks all tasks. Releases of **lower** priority tasks therefore delay higher ones, and are charged to every task. |
| D < T | The timer is armed for the deadline and not cancelled when the job ends early: two interrupts per period. |
| Supervisor | Runs in the timer interrupt every 5 ms and costs two interrupts, see section 2. |
| Release jitter | Zero. Releases stay on an ideal grid; a late interrupt does not move the next release. The delay itself is in B and A. The equation supports J > 0. |
| Equal priorities | Rejected by `kestrel_task_create()`. There is no round robin. |
| Deadlines | Only 0 < D <= T, as the kernel enforces. A release that finds the previous job active is skipped, not queued, so no job starts with a backlog and the first job of a busy period is the worst one. |
| Aperiodic tasks | Allowed only below every periodic task (the logger). |
| Overload | If demand at a priority level reaches 100 % the tool reports that and gives no number. |

## 2. Empty timer interrupt

Each supervisor tick causes a second, empty timer interrupt. The simulation in section 5 exposed it and the board
runs confirm it. The default kernel keeps it and the analysis charges it. Cause, cost and an experimental fix:
[EMPTY_TIMER_INTERRUPT.md](EMPTY_TIMER_INTERRUPT.md).

## 3. Inputs

| Input | Kind | Value used |
|---|---|---|
| Task execution C | measured high-water mark on one board | maximum over the listed result files x 1.25 |
| A, P, V, L | measured high-water marks | maximum x 1.25, plus an assumed cost for the code outside the instrumented interval |
| Busy-wait tasks (inversion demo) | constants in the source | as written |
| Device interrupt rates | derived from driver constants | see `interrupts()` in `tools/rta/model.py` |
| Device interrupt costs | **assumed, not measured** | instructions in the call chain x 3 cycles |

The result files do not record which image ran. What is known comes from boot counters and uptimes in the files, the
campaign account in [PHASE2_RESULTS.md](PHASE2_RESULTS.md) and the commit history:

- **Phase 1** uses every run at the benchmark's own work per job that was recorded after the last timing change of
  the kernel.
- **Phase 2** uses every run with a link task, from all three campaigns. The kernel and the other tasks have the same
  source in all of them. Only the link job changed: runs B1 to F8, on one boot, predate its receive limit, and N3 and
  N4 are control builds with a different link job. From those runs the link execution time is not used, everything
  else is. The largest interrupt latency (649 ticks) comes from N4.

Section 4 lists what is left out and the result of including it. The tests search all result files for maxima, in any
layout, and fail if one is neither used nor listed.

**The factor 1.25 is a convention, not a derived bound.** Nothing shows that the true worst case lies below it.
The growth limits in section 4 are more useful: they say how wrong an input may be before a deadline is at risk.

A defensible bound would need: static analysis of the binary (path and loop bounds) with a timing model of the
RA4M1 flash wait state and flash cache; a measured or modelled cost for every interrupt handler; cache reload
cost after preemption and after interrupts; and input data that forces the longest path in each task.

Execution times recorded by the kernel already include interrupts that hit the job, so those are partly counted
twice. That errs on the safe side.

## 4. Results

Times in microseconds. "C growth limit" is the factor on the observed maximum of that task alone at which some
deadline can first be missed, everything else staying at the modelled value.

<!-- BEGIN TABLES -->
### Phase 1 benchmark

CONDITIONALLY SCHEDULABLE, assuming every job executes for at most 1.25 x its observed maximum, kernel overheads stay below 1.25 x theirs, and interrupt costs and rates stay within the assumed ones. Not a guarantee: no WCET is known.

How much an input may grow before the verdict fails, the others staying as modelled:

| Kernel overhead, beyond its margin | Assumed interrupt costs | All execution times, from observed maximum | Same, critical deadlines only |
|---:|---:|---:|---:|
| 2.28x | 4.19x | 2.11x | 2.77x |

| Task | Prio | D | observed max C | C used | B | bound R | R/D | R, no margin | C growth limit |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| control | 7 | 1000 | 181.3 | 226.6 | 23.7 | 602.9 | 60% | 510.6 | 2.88x |
| safety | 6 | 2000 | 49 | 61.2 | 23.7 | 716.5 | 36% | 602.1 | 13.35x |
| sensor | 5 | 2000 | 65.1 | 81.4 | 23.7 | 868.4 | 43% | 709.9 | 10.34x |
| comms | 3 | 10000 | 819.2 | 1024.1 | 23.7 | 3385.6 | 34% | 1918.1 | 4.86x |
| health | 2 | 100000 | 2333.9 | 2917.4 | 23.7 | 9740.7 | 10% | 6766.4 | 13.94x |

Recorded data left out of the inputs, and what including it would change:

| Files | What and why | Not shown if included, margin 1.25 | margin 1 |
|---|---|---|---|
| older kernels (6) | recorded before the release fast path (commit 8bc09c8): longest timer interrupt 1,657 to 1,911 cycles, against 1,071 at the same load since | none | none |
| interrupt storms (4) | up to 300,000 generated interrupts per second, whose time is counted in the job that they hit | control, safety, sensor, comms, health | sensor, comms, health |
| overload sweep (10) | work per job multiplied by 2 to 8 on purpose, up to and past the point where tasks miss. sweep_kestrel.json also repeats sweep_kestrel_x1.json | control, safety, sensor, comms, health | control, safety, sensor, comms, health |

### Phase 2 with the ESP32-S3 link

CONDITIONALLY SCHEDULABLE, assuming every job executes for at most 1.25 x its observed maximum, kernel overheads stay below 1.25 x theirs, and interrupt costs and rates stay within the assumed ones. Not a guarantee: no WCET is known.

**Not shown schedulable** (tasks without a bound inside their deadline) under:

- continuous receive errors on the host UART (`host_rx_error`): control, sensor, link, comms, health
- receive-error bursts on the ESP32-S3 link (`link_rx_error`): control, safety, sensor, link, comms, health

How much an input may grow before the verdict fails, the others staying as modelled:

| Kernel overhead, beyond its margin | Assumed interrupt costs | All execution times, from observed maximum | Same, critical deadlines only |
|---:|---:|---:|---:|
| 1.05x | 1.18x | 1.28x | 1.88x |

| Task | Prio | D | observed max C | C used | B | bound R | R/D | R, no margin | C growth limit |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| control | 7 | 1000 | 237.4 | 296.7 | 47.2 | 821.4 | 82% | 678.9 | 1.31x |
| safety | 6 | 2000 | 58.6 | 73.2 | 47.2 | 980.1 | 49% | 816.9 | 1.73x |
| sensor | 5 | 2000 | 62 | 77.5 | 47.2 | 1599.5 | 80% | 950 | 1.71x |
| link | 4 | 5000 | 327.9 | 409.9 | 47.2 | 2968.2 | 59% | 1725.4 | 1.47x |
| comms | 3 | 10000 | 1102 | 1377.5 | 47.2 | 9552.7 | 96% | 4728 | 1.38x |
| health | 2 | 100000 | 2849.4 | 3561.7 | 47.2 | 79573.1 | 80% | 17438.8 | 1.75x |

Recorded data left out of the inputs, and what including it would change:

| Files | What and why | Not shown if included, margin 1.25 | margin 1 |
|---|---|---|---|
| runs before the receive limit (28) | link execution time only. B1 to F8 share one boot (counter 27), so one image, and F5 in it shows the unlimited receive loop (24,345 cycles). F12 and smoke precede the change by campaign order. The change (commit 7bbe99c) touched only the link job | comms, health | none |
| N3 and N4 control builds (4) | link execution time only. These builds replace the link job's work: N3 discards frames, N4 burns a fixed 300 us | health | none |

### Priority-inversion demo, ceiling protocol

CONDITIONALLY SCHEDULABLE, assuming every job executes for at most 1.25 x its observed maximum, kernel overheads stay below 1.25 x theirs, and interrupt costs and rates stay within the assumed ones. Not a guarantee: no WCET is known.

**Not shown schedulable** (tasks without a bound inside their deadline) under:

- continuous receive errors on the host UART (`host_rx_error`): comms

How much an input may grow before the verdict fails, the others staying as modelled:

| Kernel overhead, beyond its margin | Assumed interrupt costs | All execution times, from observed maximum | Same, critical deadlines only |
|---:|---:|---:|---:|
| 2.83x | 3.50x | 1.21x | - |

| Task | Prio | D | observed max C | C used | B | bound R | R/D | R, no margin | C growth limit |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| H | 7 | 20000 | - | 71.7 | 2119.4 | 2963 | 15% | 2868.4 | 18.22x |
| M | 5 | 20000 | - | 5005 | 2119.4 | 8714.6 | 44% | 8571.2 | 1.25x |
| comms | 3 | 10000 | 788.6 | 985.7 | 1059.7 | 8711 | 87% | 8367.7 | 2.81x |
| L | 2 | 20000 | - | 1036.1 | 23.6 | 8763.2 | 44% | 8410.1 | 2.19x |
<!-- END TABLES -->

A task that is not shown to meet its deadline is not shown to miss it either. The recorded break-line fault run
(`results/p2_FF12.json`) had no misses. The bound for that case is large because the storm guard counts errors
per 5 ms link job, so two bursts of 32 can meet around one service instant, and because the cost of the error
handler is an estimate. The host UART has no storm guard at all.

`LINK_BUDGET_TICKS` (300 us) in `link/link_task.h` is not used by any code. Only the receive part is limited, to
200 us, so the 300 us in the Phase 2 documents describes the design, not an enforced limit.

## 5. Checks

**Worked examples** with hand-checked answers, including jitter, blocking and full utilization.

**Against the real scheduler.** `tests/kernel_sim.c` compiles `sched.c`, `mutex.c`, `task.c`, `timebase.c` and
`supervisor.c` for the PC and runs them on a simulated counter, interrupt controller and task bodies. It is only
partly independent of the analysis: the scheduling decisions are the kernel's, but the costs of interrupts,
switches and system calls are the same numbers the bound uses, and the system-call dispatcher and context
switch are imitated. It tests the equation, not the inputs. Each test run (seed 20261221) checks:

- 4,000 independent task sets without overhead: the largest response equals the bound when all higher-priority
  tasks are schedulable.
- 29,000 sets with offsets, D < T, ceiling mutexes, sleeps, kernel costs, interrupt latency, interrupt jitter and
  error bursts: no response above its bound.
- 20 terms of the equation removed one at a time: each removal lets a response exceed the bound.

Three details are not reached this way and rest on derivation alone: the time of the sleep call itself, the drift of
wake-up alarms, and the jitter of the error counter reset.

**Against recorded runs.** Bounds computed from each run's own maxima, without margin, compared with the largest
response the kernel recorded in that run:

<!-- BEGIN HARDWARE -->
Runs compared: 58 (300 task and run pairs with a bound, 28 without). Responses above the bound: 0.
Largest observed response divided by its bound: control 0.67, safety 0.62, sensor 0.56, comms 0.70, health 0.66, link 0.49.

Overload sweep: tasks the model put within their deadline that missed: 0; responses above the bound: 0.

| Work scale | within deadline by the model | missed on the board |
|---:|---|---|
| 1 | all | none |
| 2 | all | none |
| 3 | all | none |
| 4 | control, safety | none |
| 4.5 | none | none |
| 5 | none | none |
| 5.25 | none | comms, health |
| 5.5 | tasks starved, no maxima recorded | |
| 5.75 | tasks starved, no maxima recorded | |
| 6 | tasks starved, no maxima recorded | |
| 6.5 | tasks starved, no maxima recorded | |
<!-- END HARDWARE -->

The test is conservative around the limit: at scales 4 to 5 it does not vouch for tasks that did meet their
deadlines. Runs with the interrupt storm generator are left out, since its cost is not in the model.

**Against the source.** `check` re-reads task tables, constants, mutexes, interrupt routing and result files, and
compares a hash of each source file the equation depends on. A change fails the tests until someone reviews the
model and runs `sync`.

## 6. Not covered

One board. No WCET. Interrupt costs unmeasured. Masked sections in drivers and telemetry are covered only through
the largest interrupt latency observed. Host commands that run diagnostics with interrupts masked (0x30, 0x31)
and fault injection are outside the model. `host/sched_analysis.py`, used for the published sweep, charges timer
interrupts only to the task released and is superseded by this tool for analysis.

## Conditional, not a guarantee (summary)

This part is theory, not measurement. A response-time analysis of the task sets says that the deadlines hold **if** no job runs longer than 1.25 times the longest execution observed on one board, kernel overheads stay within 1.25 times theirs, and the interrupt costs, which are estimates, are right. No worst-case execution time is known, so it guarantees nothing. With the ESP32-S3 linked the margin is thin, and the result does not cover bursts of UART receive errors. Details: [docs/SCHEDULABILITY_ANALYSIS.md](SCHEDULABILITY_ANALYSIS.md).
