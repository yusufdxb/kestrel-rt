# Kestrel-RT

A zero-allocation bare-metal real-time runtime in C for ARM Cortex-M4F (Renesas RA4M1, 48 MHz), built from the reset vector up. It is extended into a split-criticality design that isolates the real-time domain from an untrusted ESP32-S3 network chip on the same board.

**10.4 million control periods, zero missed deadlines**

One soak at nominal load (10,429,500 control periods, 2.9 h). A second soak of 10,003,440 periods with 11 forced crashes of the untrusted ESP32-S3 network chip had 0 controller resets and 0 missed deadlines.

<p align="center"><a href="https://youtu.be/AfcJQIyyuUY"><img src="https://img.youtube.com/vi/AfcJQIyyuUY/maxresdefault.jpg" width="700" alt="Kestrel-RT demo video: the ESP32-S3 is crashed on the physical board while the Cortex-M4F control loop keeps its deadlines"></a></p>
<p align="center"><sub>25 s demo on the physical board (<a href="docs/DEMO.md">script</a>)</sub></p>

## What it does

- Runs a tickless fixed-priority preemptive scheduler with FPU-aware context switching, bounded IPC and a priority-ceiling mutex.
- Protects tasks with the MPU and a watchdog, and captures crashes and traces.
- Talks to the ESP32-S3 only through a bounded UART/DMA protocol that validates every frame, so control deadlines survived the tested floods and crashes.

## Results

| Measure | Value | Basis |
|---|---|---|
| First soak, control periods | 10,429,500 (2.9 h) | 0 deadline misses |
| Fault campaign | 17/17 | Fault cases, final firmware |
| Second soak, control periods | 10,003,440 | 11 forced ESP32-S3 crashes |
| Link cost at control p99 | +3.3 us | 44.54 to 47.88 us |
| Control start p50, Kestrel | 24.6 us | Same workload, same board |
| Control start p50, FreeRTOS 11.1.0 | 15.9 us | FreeRTOS is faster |

One physical board; FreeRTOS has the lower start latency. More in [docs/RESULTS.md](docs/RESULTS.md).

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

## Architecture

![Split-criticality overview](docs/figures/split_overview.svg)

The RA4M1 runs six tasks: control (1 ms), safety (2 ms) and sensor (2 ms) are critical and watchdog-voted; comms is a privileged service; health and logger run unprivileged. The ESP32-S3 handles Wi-Fi, telemetry and the USB/debug bridge, and reaches the RA4M1 only through a DMA ring and a budgeted link task. Details are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [second-processor architecture](docs/PHASE2_ARCHITECTURE.md).

## Validation

| Component | Evidence | Environment |
|---|---|---|
| Runtime | First soak, 17/17 fault cases | Physical board |
| Latency comparison | Kestrel, FreeRTOS, Zephyr, superloop | Same workload and board |
| Fault isolation | Second soak; separate 15,000 malformed-frame test | Physical board, ESP32-S3 fork |
| Link cost | +3.3 us at control p99 | Physical board |
| Schedulability | Conditional only: deadlines hold if execution times and kernel overheads stay within 1.25x their observed maxima and the assumed (unmeasured) interrupt costs are right. Phase 2 is not shown schedulable under UART receive-error bursts | Analysis and host simulation; no WCET, no guarantee |
| External timing | Capture tools and bench protocol only | Synthetic captures; not yet measured |
| Control workload | Synthetic task set | Physical board |

Per-component evidence is in [docs/VALIDATION.md](docs/VALIDATION.md), [docs/SCHEDULABILITY_ANALYSIS.md](docs/SCHEDULABILITY_ANALYSIS.md) and [docs/EXTERNAL_TIMING_VALIDATION.md](docs/EXTERNAL_TIMING_VALIDATION.md).

## Limitations

- Evaluated on one physical UNO R4 WiFi.
- No RTOS, MISRA or SIL certification claim, and not formally verified.
- The ESP32-S3 keeps physical RESET, boot-mode and SWD control over the RA4M1, so the split is fault isolation, not a security boundary.
- The control workload is a synthetic task set; no robot or motor was driven.
- The cause of the +3.3 us shift is not isolated. Everything known to be weak is in [docs/LIMITATIONS.md](docs/LIMITATIONS.md).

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
