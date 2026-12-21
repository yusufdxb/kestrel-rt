# Schedulability analysis

Response-time analysis of the three Kestrel-RT task sets, in `tools/rta/`. The result is conditional: it says
which deadlines hold **if** no job runs longer than 1.25 times the longest execution observed on one board, and
if the assumed interrupt costs hold. No worst-case execution time (WCET) is known for this system, so nothing
here is a guarantee.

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

## 2. Finding: an empty timer interrupt every 5 ms

`k_alarm_isr()` starts its search for the next alarm from the old supervisor time. When the supervisor is due,
that time has already passed, the new alarm is set in the past, and the interrupt runs a second time with
nothing to do. The simulation in section 5 exposed it as a response above the bound. The recorded runs confirm
it: 1.2 timer interrupts per 1 ms control job (`alarms` / control `jobs` in `results/cmp_kestrel_v2.json` and
`results/phase2/soak_p2.json`), that is one extra per 5 ms. It costs time but breaks nothing. The analysis
charges it. The kernel is unchanged, because a fix would invalidate the published timing measurements.

## 3. Inputs

| Input | Kind | Value used |
|---|---|---|
| Task execution C | measured high-water mark on one board | maximum over the listed result files x 1.25 |
| A, P, V, L | measured high-water marks | maximum x 1.25, plus an assumed cost for the code outside the instrumented interval |
| Busy-wait tasks (inversion demo) | constants in the source | as written |
| Device interrupt rates | derived from driver constants | see `interrupts()` in `tools/rta/model.py` |
| Device interrupt costs | **assumed, not measured** | instructions in the call chain x 3 cycles |

The files behind each maximum are listed in `tools/rta/tasksets/*.json`. For Phase 2 they are the runs of the
final images.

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

SCHEDULABLE ASSUMING every job executes for at most 1.25 x its observed maximum, kernel overheads stay below 1.25 x theirs, and interrupt costs and rates stay within the assumed ones.

| Task | Prio | D | observed max C | C used | B | bound R | R/D | R, no margin | C growth limit |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| control | 7 | 1000 | 181.3 | 226.6 | 23.6 | 602.7 | 60% | 510.4 | 2.91x |
| safety | 6 | 2000 | 49 | 61.2 | 23.6 | 716.1 | 36% | 601.8 | 13.52x |
| sensor | 5 | 2000 | 65.1 | 81.4 | 23.6 | 867.8 | 43% | 709.4 | 10.47x |
| comms | 3 | 10000 | 788.6 | 985.7 | 23.6 | 3345.4 | 33% | 1876.9 | 5.06x |
| health | 2 | 100000 | 2333.8 | 2917.3 | 23.6 | 9697.8 | 10% | 6732.9 | 14.12x |

All tasks together can grow to 2.13x their observed maxima before a deadline can be missed (2.77x counting critical tasks only). Assumed interrupt costs can grow 4.19x; kernel overheads 2.28x beyond the margin.

With `host_rx_error` at its maximum rate, tasks not shown to meet their deadline: none (with margin); none (without).

### Phase 2 with the ESP32-S3 link

SCHEDULABLE ASSUMING every job executes for at most 1.25 x its observed maximum, kernel overheads stay below 1.25 x theirs, and interrupt costs and rates stay within the assumed ones.

| Task | Prio | D | observed max C | C used | B | bound R | R/D | R, no margin | C growth limit |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| control | 7 | 1000 | 237.4 | 296.7 | 47.2 | 821.4 | 82% | 678.9 | 1.33x |
| safety | 6 | 2000 | 56.9 | 71.1 | 47.2 | 978 | 49% | 815.2 | 1.94x |
| sensor | 5 | 2000 | 55.4 | 69.2 | 47.2 | 1589.1 | 79% | 941.7 | 1.96x |
| link | 4 | 5000 | 327.9 | 409.9 | 47.2 | 2947.4 | 59% | 1717.1 | 1.55x |
| comms | 3 | 10000 | 1102 | 1377.5 | 47.2 | 9496.2 | 95% | 4703.1 | 1.43x |
| health | 2 | 100000 | 2819.5 | 3524.4 | 47.2 | 69699.7 | 70% | 16970.9 | 1.95x |

All tasks together can grow to 1.29x their observed maxima before a deadline can be missed (1.90x counting critical tasks only). Assumed interrupt costs can grow 1.25x; kernel overheads 1.07x beyond the margin.

With `host_rx_error` at its maximum rate, tasks not shown to meet their deadline: control, sensor, link, comms, health (with margin); comms, health (without).

With `link_rx_error` at its maximum rate, tasks not shown to meet their deadline: control, safety, sensor, link, comms, health (with margin); control, sensor (without).

### Priority-inversion demo, ceiling protocol

SCHEDULABLE ASSUMING every job executes for at most 1.25 x its observed maximum, kernel overheads stay below 1.25 x theirs, and interrupt costs and rates stay within the assumed ones.

| Task | Prio | D | observed max C | C used | B | bound R | R/D | R, no margin | C growth limit |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| H | 7 | 20000 | - | 71.7 | 2119.4 | 2963 | 15% | 2868.4 | 18.22x |
| M | 5 | 20000 | - | 5005 | 2119.4 | 8714.6 | 44% | 8571.2 | 1.25x |
| comms | 3 | 10000 | 788.6 | 985.7 | 1059.7 | 8711 | 87% | 8367.7 | 2.81x |
| L | 2 | 20000 | - | 1036.1 | 23.6 | 8763.2 | 44% | 8410.1 | 2.19x |

All tasks together can grow to 1.21x their observed maxima before a deadline can be missed. Assumed interrupt costs can grow 3.50x; kernel overheads 2.83x beyond the margin.

With `host_rx_error` at its maximum rate, tasks not shown to meet their deadline: comms (with margin); comms (without).
<!-- END TABLES -->

A task that is not shown to meet its deadline is not shown to miss it either. The recorded break-line fault run
(`results/p2_FF12.json`) had no misses. The bound for that case is large because the storm guard counts errors
per 5 ms link job, so two bursts of 32 can meet around one service instant, and because the cost of the error
handler is an estimate. The host UART has no storm guard at all.

`LINK_BUDGET_TICKS` (300 us) in `link/link_task.h` is not used by any code. Only the receive part is limited, to
200 us, so the 300 us in the Phase 2 documents describes the design, not an enforced limit.

## 5. Checks

**Known answers.** Published examples (Burns and Wellings; Lehoczky, Sha and Ding; Audsley) and hand-worked cases
with jitter and blocking.

**Against the real scheduler.** `tests/kernel_sim.c` compiles `sched.c`, `mutex.c`, `task.c`, `timebase.c` and
`supervisor.c` for the PC and runs them on a simulated counter, interrupt controller and task bodies. Time is
simulated: this checks the logic, not the speed, of the kernel. The system-call dispatcher and the context
switch are ARM code and are imitated. On each run of the test suite (seed 20261221):

- 4,000 random independent task sets without overhead: the largest response equals the bound whenever the
  higher-priority tasks are schedulable.
- 4,000 random sets with release offsets, D < T, ceiling mutexes, self-suspension, device interrupts, kernel
  costs and counter wraps: no response above its bound.
- Leaving out the mutex, interrupt, deadline-alarm or second supervisor term makes responses exceed the bound,
  so the comparison can detect a missing term.

**Against recorded runs.** Bounds computed from each run's own maxima, without margin, compared with the largest
response the kernel recorded in that run:

<!-- BEGIN HARDWARE -->
Runs compared: 58 (300 task and run pairs with a bound, 28 without). Responses above the bound: 0.
Largest observed response divided by its bound: control 0.67, safety 0.62, sensor 0.56, comms 0.70, health 0.66, link 0.49.

Overload sweep: tasks predicted to meet their deadline that missed: 0; responses above the bound: 0.

| Work scale | predicted to meet deadline | missed on the board |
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
