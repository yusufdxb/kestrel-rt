# Results

Measured results for Kestrel-RT on the physical UNO R4 WiFi board (RA4M1 + ESP32-S3). Summary figures are in the [README](../README.md); the sources are [BENCHMARKS](BENCHMARKS.md) and [PHASE2_RESULTS](PHASE2_RESULTS.md).

## Headline figures

Everything below was measured on physical hardware. The evaluation platform is an Arduino UNO R4 WiFi
board (RA4M1 + ESP32-S3); no Arduino core, FSP or vendor RTOS runs in the runtime. The code is about 4,500
non-blank lines of C plus 125 of assembly for the runtime, and about 750 for the Phase 2 link.

- Phase 1 soak: **10,429,500** control periods (2.9 h), **0** deadline misses, 0 overruns, 0 faults, no reset
- Phase 1 fault campaign: **17/17** cases pass on the final firmware (MPU, bus, usage faults, asserts, hangs). Misuse of system calls is not covered, and has [known gaps](LIMITATIONS.md#memory-protection-gaps)
- Phase 2 soak: **10,003,440** control periods with **11 forced ESP32-S3 crashes**: **0** RA4 resets, **0** critical misses, **0** protocol desyncs
- Phase 2 cost: a fixed **+3.3 us** at control start-latency p99 (44.54 -> 47.88 us), whatever the ESP does
- Against FreeRTOS 11.1.0: **FreeRTOS is faster**: control start p50 15.9 us vs Kestrel 24.6 us (details below)

**Written for this project, from the reset vector up:** startup code and linker script, clock and flash setup,
the tickless fixed-priority scheduler and task model, PendSV context switching (FPU-aware), bounded IPC (SPSC
queues, seqlock mailboxes, event flags), the priority-ceiling mutex, MPU isolation, the watchdog supervisor,
fault capture and the crash log, binary tracing, register-level DMA drivers, the fault injector, the Phase 2
RA4M1/ESP32-S3 mailbox protocol and link task, and the ESP32-S3 fault-containment changes (sessions, resync,
task watchdog, RESET-glitch fix). Third-party code in the runtime: the CMSIS register headers only.

## Start latency, same workload on the same board

Control-task start latency (us), p50 / p99:

- p50 / p99: Kestrel 24.6 / 44.9; FreeRTOS 11.1.0 **15.9 / 18.7**; Zephyr 4.2.0 32.7 / 44.6; Superloop 32.0 / 54.7
- Zephyr was built without an optimization setting (its default is size), the others with `-O2`: its numbers do not support a ranking
- at 7x overload: Kestrel control at half rate, other tasks 0 misses; FreeRTOS 11.1.0 with the default `vTaskDelayUntil` pattern: control misses every job, other tasks starve (skipping with `xTaskDelayUntil` not tested); Zephyr 4.2.0 not measured; Superloop every task misses

FreeRTOS is faster on this path. Kestrel was built for ownership, analyzability and defined fault and overload
behavior, not to win the latency benchmark.

## Limits stated up front

**Limits, up front:** one board tested; not certified (RTOS, MISRA, SIL) and not formally verified; Phase 2 is fault isolation, not a security boundary; no motor was driven; the cause of the +3.3 us Phase 2 cost is not isolated.

Scope, evidence and limitations: [VALIDATION](VALIDATION.md), [LIMITATIONS](LIMITATIONS.md).


## Phase 1 results

Same six-task workload, same drivers and the same measurement method on four systems (30 s, control task, start
latency = ideal release to the task's first instruction). Source: [BENCHMARKS](BENCHMARKS.md).

![Start latency CDF](figures/start_latency_cdf.svg)

- Superloop: p50 (us) 32.0; p99 (us) 54.7; max (us) 62.1; Relevant observation non-preemptive; loses control deadlines from 5.5x load
- FreeRTOS 11.1.0: p50 (us) **15.9**; p99 (us) **18.7**; max (us) **22.3**; Relevant observation **lowest and tightest latency**, smallest kernel; at 7x overload, with the default `vTaskDelayUntil` pattern, control misses every job and all other tasks starve
- Zephyr 4.2.0: p50 (us) 32.7; p99 (us) 44.6; max (us) 54.7; Relevant observation not comparable: probably built for size, the others with `-O2`
- Kestrel: p50 (us) 24.6; p99 (us) 44.9; max (us) 49.0; Relevant observation per-job deadline accounting, MPU, crash capture; at 7x overload control degrades to half rate, other tasks keep deadlines

FreeRTOS's tick handler does very little. Kestrel's kernel timer ISR does per-job deadline and latency
bookkeeping and 64-bit tickless timekeeping (p50 8.7 us). That is the likeliest cause of the difference, but no
experiment isolates it. Retargeting the MPU costs only about 0.3 us per switch pair.

- Footprint (linker map): kernel **12,291 B flash / 5,967 B RAM**; complete benchmark image **23,046 B flash / 20,569 B RAM** (FreeRTOS kernel 2,832 / 897)
- Context switch, signal-to-wake p50: Kestrel 13.0 us (unprivileged, MPU on) vs FreeRTOS 10.3 us (notifications, no MPU); MPU costs ~0.3 us per switch pair
- Kernel internals (DWT cycles, p50 / max): PendSV 316 / 654, timer ISR 416 / 1,071
- Soak: 10,429,500 control jobs: p50 24.5, p99 45.0, p99.99 46.5, max 50.5 us; p50/p99 identical in both full hours
- Interrupt storm, priority above all tasks: 0 misses up to **300 kHz** (control p99 54.6 us); same for FreeRTOS
- Telemetry stall, 5 s on-target: 0 critical misses, p99 unchanged, 10,380 records dropped and counted = host's gap count
- Host stops reading, 16.9 s: 0 misses on every task
- Priority inversion: high-priority blocking 5,173 us with a plain mutex, **909 us** with the priority-ceiling mutex
- Fault campaign: contained faults in unprivileged tasks: task parked, **0 control misses**; critical-task faults and hangs: record + reset, recovery 0.76 s (fault) / 1.00 s (watchdog)
- Watchdog policy: noncritical hangs only set a degraded flag; critical hangs reset through the WDT

## Phase 2 results

Gates and kill criteria were frozen before the campaign ([FAULT_MODEL](PHASE2_FAULT_MODEL.md)).
Source: [PHASE2_RESULTS](PHASE2_RESULTS.md).

- Nothing (idle mailbox) vs link compiled out: control p99 47.88 vs 44.54 us: **fixed +3.3 us**; link task 0.83% CPU
- Wi-Fi UDP flood, **5.9 Mbit/s** delivered: 0 misses, p99 47.88 us, no link outage
- Both ESP cores saturated; heap held near 5.7 KB: 0 misses, p99 47.88 us
- **15,000 malformed frames**, 7 classes: **0 accepted**, 0 RA4 faults, 0 resets
- **83,711 valid frames** in 15 s (UART limit): 6,335 accepted, 8,526 rate-limited, 1.21 MB dropped at the ring, all counted; worst link job 314 us (limit 400)
- TX line held low 15 s: 19,200 receive errors bounded by the storm guard, link resumed
- Panic, watchdog hang, 5-reboot loop: 0 RA4 resets, 0 misses, a new session after every ESP boot (outages 0.3 to 2.3 s)
- **32 stale frames replayed** after an ESP reboot: **32/32 rejected**; a pre-reboot config request not re-applied
- **Soak: 10,003,440 control periods, 11 forced crashes**: **0 RA4 resets, 0 critical misses, 0 desyncs**; 11 outages, 4.34 s total

Recovery was physically verified: the ESP32-S3 was put into ROM download mode, restored to the official
Arduino bridge (verified), and reflashed with the fork. The official bridge was seen to reset the RA4M1 at
its own boot (twice). The fork never did.


## What went wrong

The failures found on hardware, each written as failure, root cause, fix and
regression test. Examples:
- Host commands were lost in fault runs 2 and 3: UART overruns while the timer ISR ran. Fixed with DMA reception.
- A contained fault caused a control deadline miss: the handler wrote the crash record in place. The write
  was moved out of the handler.
- **About 1.17 million receive-error interrupts** hit the RA4 while the ESP32-S3 sat in download mode. Fixed
  with the storm guard.
- **The G6 gate failed** in the first campaign: the link job took 507 us against the 400 us limit.
- The link **desynchronized permanently** after 15 s of ESP silence.
- One run was lost to a power loss, and two soak attempts ended early.

## Runs on the physical board

| Run | Size | Result |
|---|---|---|
| First soak | 10,429,500 control periods, 2.9 h | 0 deadline misses, no reset |
| Second soak | 10,003,440 control periods, 11 forced ESP32-S3 crashes | 0 misses by critical tasks, 0 controller resets |
| Fault campaign, final firmware | 17 injected faults: memory, bus, usage, asserts, hangs | 17 of 17 cases pass |
| Malformed frames from the ESP32-S3 | 15,000 in 7 classes | 0 accepted |

Critical tasks are control, safety and sensor. Failures found on the way are in [docs/RESULTS.md](RESULTS.md).

## Timing, and where FreeRTOS is faster

Delay from the ideal release of the 1 ms control task to its first instruction, same workload and board, 30 s runs:

| System | p50 (us) | p99 (us) | max (us) |
|---|---|---|---|
| FreeRTOS 11.1.0 | **15.9** | **18.7** | **22.3** |
| Kestrel-RT | 24.6 | 44.9 | 49.0 |
| Zephyr 4.2.0 | 32.7 | 44.6 | 54.7 |
| Superloop, no RTOS | 32.0 | 54.7 | 62.1 |

FreeRTOS starts tasks faster and more evenly, and its kernel is smaller (2,832 against 12,291 bytes of flash). Where Kestrel's extra 8.7 us at p50 goes has not been isolated. Memory protection is not the reason: it costs about 0.3 us per pair of context switches. The likeliest cause is the bookkeeping in Kestrel's timer interrupt. The Zephyr build set no optimization level, and Zephyr's default optimizes for size, while the other three used `-O2`, so its row does not support a ranking.

Under 7x overload, FreeRTOS with its default periodic pattern (`vTaskDelayUntil`, which releases late jobs back to back) missed every control job and starved the other tasks. Kestrel skips late releases, so control ran at half rate and the others kept their deadlines. A FreeRTOS application can also skip releases by using `xTaskDelayUntil`; that was not tested.

Linking the ESP32-S3 adds a fixed 3.3 us to Kestrel's p99 (44.54 to 47.88 us). The cause is not isolated.
