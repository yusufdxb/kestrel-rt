# Development

How to build, flash, reproduce and demo Kestrel-RT, and where things live in the repository.

## Architecture detail

![Phase 1 architecture](figures/architecture.svg)

Phase 1 is one processor: the untouched Arduino bootloader hands over to Kestrel's own startup at 0x4000,
which brings up clocks, the MPU, the fault handlers, the watchdog supervisor and the tracing, then starts
six tasks. Control (1 ms), safety (2 ms) and sensor (2 ms) are critical and watchdog-voted. Comms is a
privileged service, and health and logger run unprivileged. Details: [ARCHITECTURE](ARCHITECTURE.md),
[SCHEDULER](SCHEDULER.md), [CONTEXT_SWITCH](CONTEXT_SWITCH.md), [MEMORY](MEMORY.md),
[FAULT_HANDLING](FAULT_HANDLING.md), [DRIVERS](DRIVERS.md).

![Phase 2 split-criticality overview](figures/split_overview.svg)

Phase 2 adds the board's ESP32-S3 as an **untrusted** networking domain (Wi-Fi, telemetry, USB/debug
bridge). The RA4M1 talks to it only through a DMA ring and a budgeted priority-4 task that validates every
frame. The ESP32-S3 also owns the RA4M1's RESET line, its boot-mode pin and its SWD debug port (board design),
so Phase 2 demonstrates **fault isolation** on the UART link. Details: [PHASE2_ARCHITECTURE](PHASE2_ARCHITECTURE.md) (full diagram),
[PROTOCOL](PHASE2_PROTOCOL.md), [INTERCONNECT](PHASE2_INTERCONNECT.md),
[FAULT_MODEL](PHASE2_FAULT_MODEL.md), [RECOVERY](PHASE2_RECOVERY.md).

## Reproduce

Toolchain: Arm GNU 13.3.Rel1 (`make TOOLCHAIN=...` to relocate), Python 3 with pyserial, pyocd,
pyelftools, matplotlib. Board: UNO R4 WiFi on USB. The upload path goes through the board's own
Arduino bootloader and never writes it (the bootloader block is verified before and after).

Image identity: the Phase 1 numbers come from the benchmark image built at tag `phase1-go-2026-09-30`
(`git checkout phase1-go-2026-09-30 && make APP=benchmark`, kestrel.bin sha256 `3c120c66...8bcb`). At this
release the benchmark image also links the Phase 2 SCI1 driver and ICU table entries and is not
byte-identical (`c65c321b...fd77`); it was not re-measured. `make APP=phase2` at this release reproduces the
validated Phase 2 image exactly (`14c04cb3...58cb`).

```bash
# Phase 1
make APP=benchmark                                   # build/benchmark/kestrel.{elf,bin,map,lst}
make flash APP=benchmark                             # scripts/flash.sh: SWD-assisted bootloader entry + bossac
python3 host/experiment.py run --secs 30             # per-task latency, histograms, CPU share -> results/run.json
python3 host/soak.py soak --hours 2.9                # long soak
python3 host/fault_campaign.py                       # 17-case fault campaign (benchmark image)
make host-test                                       # host tests: ASan/UBSan/TSan, frame + protocol fuzzing
scripts/lint.sh                                      # cppcheck + clang-format gate
scripts/fetch_baselines.sh && make -f baselines/baseline.mk BASE=freertos   # FreeRTOS baseline

# Phase 2 (first: the recovery gate in docs/PHASE2_RECOVERY.md, a verified full backup of your ESP32-S3;
#  the flash/restore scripts are written for this board's backup file name)
scripts/fetch_esp_stock.sh                           # official bridge 0.5.2 image, hash-checked (restore path)
make APP=phase2 && make flash APP=phase2
KX_BRIDGE_REF=/path/to/uno-r4-wifi-usb-bridge esp/build.sh   # ESP32-S3 fork (esp/README.md)
python3 scripts/esp_rom_mode.py && scripts/flash_esp_fork.sh  # ESP ROM download mode, app partition only
scripts/esp_wifi.sh up                               # join the ESP SoftAP (Ethernet stays up)
scripts/phase2_campaign_final.sh                     # baselines, negative controls, fault cases
python3 host/phase2_soak.py soak_p2 --periods 10000000 --crash-every 900
scripts/restore_stock_esp_bridge.sh official         # back to the official Arduino bridge
```

## Quick demo (1 to 2 minutes)

```bash
scripts/demo.sh          # board check, build, flash only if different, timing capture, one contained MPU fault
scripts/demo.sh --esp    # also crashes the ESP32-S3 and shows the RA4M1 kept running (Phase 2 fork required)
scripts/demo_record.sh   # the --esp run for screen recording, with a transcript
```
Lines marked `[live]` come from the board during the run. The closing block quotes the recorded campaigns
from their result files. The demo is a walkthrough; the evidence is the recorded campaigns in [RESULTS](RESULTS.md) ([DEMO](DEMO.md)).

## Repository layout

- `startup/ kernel/ arch/ safety/ trace/ drivers/ board/ linker/`: the runtime
- `link/`: Phase 2 protocol codec, acceptance policy, link task
- `apps/`: benchmark workload, Phase 2 image, inversion demo, fault injector
- `baselines/`: superloop, FreeRTOS and Zephyr ports of the same workload
- `esp/`: ESP32-S3 fork: Kestrel files + an ed script against the upstream sketch
- `host/ scripts/ tests/`: measurement tools, build/flash/recovery scripts, host tests
- `results/`: per-run JSON summaries and hashes of the raw captures (raw data kept outside Git)
- `docs/`: specification, design, results, limitations

## License notes

Kestrel-RT is MIT-licensed ([LICENSE](../LICENSE)). The vendored CMSIS headers keep their Apache-2.0 license
([LICENSES/Apache-2.0.txt](../LICENSES/Apache-2.0.txt)). Arduino's upstream bridge sketch has no license, so
it is not redistributed: the ESP32-S3 fork is rebuilt from your own upstream checkout.
See [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md) and [docs/LICENSING.md](LICENSING.md).

## Quick start and the parts in brief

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

The board steps also need the Arm GNU toolchain and Python 3 (packages in docs/DEVELOPMENT.md). Full build, soak, fault campaign and second-processor steps are in [docs/DEVELOPMENT.md](DEVELOPMENT.md); the demo is described in [docs/DEMO.md](DEMO.md).

![Split-criticality overview](figures/split_overview.svg)

- A tickless fixed-priority preemptive scheduler with FPU-aware context switching, bounded queues and a priority-ceiling mutex. Nothing is allocated at run time.
- Six tasks: control (1 ms), safety (2 ms) and sensor (2 ms) are critical and must check in with the watchdog; health and logger run unprivileged behind the MPU.
- The ESP32-S3 handles Wi-Fi and telemetry. It reaches the controller only through a DMA ring and one task with a fixed time budget that validates every frame.

Details: [docs/ARCHITECTURE.md](ARCHITECTURE.md) and the [second-processor architecture](PHASE2_ARCHITECTURE.md).
