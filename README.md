# Kestrel-RT

A bare-metal real-time runtime in C for the ARM Cortex-M4F, written from the reset vector up. It runs on an Arduino UNO R4 WiFi (Renesas RA4M1, 48 MHz) and keeps its control loop on time while the network chip on the same board, an ESP32-S3, floods it or crashes.

**On the physical board: 10.4 million control periods with zero missed deadlines. In a second run of 10.0 million periods the ESP32-S3 was crashed 11 times, with zero missed critical deadlines and zero controller resets.**

<p align="center"><a href="https://youtu.be/AfcJQIyyuUY"><img src="https://img.youtube.com/vi/AfcJQIyyuUY/maxresdefault.jpg" width="700" alt="Kestrel-RT demo video: the ESP32-S3 is crashed on the physical board while the Cortex-M4F control loop keeps its deadlines"></a></p>
<p align="center"><sub>25 s demo on the physical board (<a href="docs/DEMO.md">script</a>)</sub></p>

Not proven: one board was tested, the control workload is synthetic (no motor was driven), all times come from the board's own counters, and there is no worst-case guarantee. Memory protection does not hold against a task that misuses system calls or shared kernel objects: such a task can corrupt kernel memory and starve or reset the controller ([details](docs/LIMITATIONS.md#memory-protection-gaps)).

## Runs on the physical board

| Run | Size | Result |
|---|---|---|
| First soak | 10,429,500 control periods, 2.9 h | 0 deadline misses, no reset |
| Second soak | 10,003,440 control periods, 11 forced ESP32-S3 crashes | 0 misses by critical tasks, 0 controller resets |
| Fault campaign, final firmware | 17 injected faults: memory, bus, usage, asserts, hangs | 17 of 17 cases pass |
| Malformed frames from the ESP32-S3 | 15,000 in 7 classes | 0 accepted |

Critical tasks are control, safety and sensor. Failures found on the way are in [docs/RESULTS.md](docs/RESULTS.md).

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

## Quick start

Without a board (needs only a C compiler and make; host tests of the kernel under sanitizers):

```bash
make host-test
```

With a UNO R4 WiFi on USB:

```bash
make APP=benchmark                      # build the benchmark image
make flash APP=benchmark                # flash through the board's own bootloader
python3 host/experiment.py run --secs 30   # per-task latency and CPU share -> results/run.json
scripts/demo.sh                         # 1 to 2 minute live demo on the board
```

The board steps also need the Arm GNU toolchain and Python 3 (packages in docs/DEVELOPMENT.md). Full build, soak, fault campaign and second-processor steps are in [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md); the demo is described in [docs/DEMO.md](docs/DEMO.md).

## How it works

![Split-criticality overview](docs/figures/split_overview.svg)

- A tickless fixed-priority preemptive scheduler with FPU-aware context switching, bounded queues and a priority-ceiling mutex. Nothing is allocated at run time.
- Six tasks: control (1 ms), safety (2 ms) and sensor (2 ms) are critical and must check in with the watchdog; health and logger run unprivileged behind the MPU.
- The ESP32-S3 handles Wi-Fi and telemetry. It reaches the controller only through a DMA ring and one task with a fixed time budget that validates every frame.

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and the [second-processor architecture](docs/PHASE2_ARCHITECTURE.md).

## Schedulability analysis: conditional, not a guarantee

This part is theory, not measurement. A response-time analysis of the task sets says that the deadlines hold **if** no job runs longer than 1.25 times the longest execution observed on one board, kernel overheads stay within 1.25 times theirs, and the interrupt costs, which are estimates, are right. No worst-case execution time is known, so it guarantees nothing. With the ESP32-S3 linked the margin is thin, and the result does not cover bursts of UART receive errors. Details: [docs/SCHEDULABILITY_ANALYSIS.md](docs/SCHEDULABILITY_ANALYSIS.md).

## Limitations

- One physical UNO R4 WiFi; no external instrument has checked the times yet ([protocol](docs/EXTERNAL_TIMING_VALIDATION.md)).
- Not certified (RTOS, MISRA, SIL) and not formally verified.
- The ESP32-S3 keeps physical RESET, boot-mode and debug control over the RA4M1, so the split is fault isolation, not a security boundary.
- The memory protection of the published images has known gaps, found in review after the board runs and not covered by the 17 fault cases ([details](docs/LIMITATIONS.md#memory-protection-gaps)). The kernel in this tree closes most of them, tested in software only ([hardening](docs/HARDENING.md)).
- A hung critical task is caught by a watchdog reset after about 0.35 s, and no safe output state is defined.
- Everything known to be weak is in [docs/LIMITATIONS.md](docs/LIMITATIONS.md).

## Documentation

- [docs/RESULTS.md](docs/RESULTS.md): headline figures, latency comparison, soak, fault and ESP32-S3 campaign results, failures found.
- [docs/SCHEDULABILITY_ANALYSIS.md](docs/SCHEDULABILITY_ANALYSIS.md): conditional response-time bounds, their assumptions, limits and checks.
- [docs/EMPTY_TIMER_INTERRUPT.md](docs/EMPTY_TIMER_INTERRUPT.md): a redundant kernel interrupt, and an experimental fix that has not run on hardware.
- [docs/EXTERNAL_TIMING_VALIDATION.md](docs/EXTERNAL_TIMING_VALIDATION.md): protocol and tools for measuring timing with a logic analyzer (not yet done).
- [docs/VALIDATION.md](docs/VALIDATION.md): evidence per component, design decisions, open questions.
- [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md): build, flash, reproduce, repository layout, license notes.
- [docs/SPEC.md](docs/SPEC.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/SCHEDULER.md](docs/SCHEDULER.md), [docs/CONTEXT_SWITCH.md](docs/CONTEXT_SWITCH.md), [docs/MEMORY.md](docs/MEMORY.md), [docs/FAULT_HANDLING.md](docs/FAULT_HANDLING.md), [docs/DRIVERS.md](docs/DRIVERS.md): design of each subsystem.
- [docs/TEST_PLAN.md](docs/TEST_PLAN.md), [docs/BENCHMARKS.md](docs/BENCHMARKS.md), [second-processor results](docs/PHASE2_RESULTS.md), [docs/DESIGN_DECISIONS.md](docs/DESIGN_DECISIONS.md), [docs/LIMITATIONS.md](docs/LIMITATIONS.md): test plan, measurements, second-processor results, rationale, limits.
- [docs/DEMO.md](docs/DEMO.md), [docs/SPLIT_ARCHITECTURE.md](docs/SPLIT_ARCHITECTURE.md) (early plan), [CHANGELOG.md](CHANGELOG.md).

MIT license, see [LICENSE](LICENSE). Third-party notices: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
