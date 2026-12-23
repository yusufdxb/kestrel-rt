# Kestrel-RT

A real-time kernel in C for the ARM Cortex-M4F, written from the reset vector up. It keeps a 1 ms control loop on time while the network chip on the same board floods it or crashes.

<a href="https://youtu.be/AfcJQIyyuUY"><img src="docs/figures/demo-still.jpg" alt="Terminal of a live run: the ESP32-S3 is crashed on purpose, 2,300 control jobs run in the meantime, none misses its deadline."></a>
<sub>Live run on the board: the network chip is crashed, control continues. <a href="https://youtu.be/AfcJQIyyuUY">25-second demo</a></sub>

| On the physical board | Control periods | Missed deadlines |
|---|---|---|
| Endurance run, 2.9 h | 10,429,500 | **0** |
| Network chip crashed 11 times, 2.8 h | 10,003,440 | **0** in critical tasks |

The controller never reset in either run. One Arduino UNO R4 WiFi (48 MHz), a synthetic control workload without a motor, times from the board's own counters.

## What I built

- **The kernel:** startup code, a tickless fixed-priority scheduler, context switching with the floating-point unit, bounded queues and a priority-ceiling mutex. No heap, no vendor RTOS.
- **Fault handling:** the memory protection unit traps a bad access, a crash record is saved, and a faulty noncritical task is parked while control goes on. All 17 injected faults ended as designed.
- **The link to the network chip:** DMA reception and a frame protocol. Of 15,000 malformed frames, none was accepted.
- **A fair comparison:** the same workload on Kestrel, FreeRTOS, Zephyr and a plain loop, on the same board ([latency tables](docs/RESULTS.md#timing-and-where-freertos-is-faster)).
- **A response-time analysis** of the task set, with its assumptions written down.

## How it works

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/figures/flow-dark.svg"><img src="docs/figures/flow-light.svg" alt="The ESP32-S3 feeds a DMA ring, one link task with a time budget checks the frames, and the scheduler always runs control, safety and sensor first. Their votes feed the watchdog."></picture>

Bytes from the network chip arrive without the processor's help and are read in one task. Every critical task preempts that task, and only the critical tasks feed the watchdog.

## Run it

Without a board, with a C compiler and make:

```bash
git clone https://github.com/yusufdxb/kestrel-rt.git && cd kestrel-rt
make host-test
```

This runs the kernel's host tests under sanitizers, with fuzzing of the frame protocol. With an UNO R4 WiFi on USB and the [Arm toolchain](docs/DEVELOPMENT.md):

```bash
make flash APP=benchmark
python3 host/experiment.py run --secs 30
```

## Evidence

[Results and failures found](docs/RESULTS.md) · [Limitations](docs/LIMITATIONS.md) · [Response-time analysis](docs/SCHEDULABILITY_ANALYSIS.md) · [Architecture](docs/ARCHITECTURE.md) · [All documents](docs/README.md)

MIT license. [Third-party notices](THIRD_PARTY_NOTICES.md)
