# Hardening against hostile tasks

**Status: tested in software only. This kernel has not run on a board.** All published measurements belong to the
release image (`phase2` sha256 `14c04cb3...58cb`), which does not contain these changes. This branch is to be merged
only after the board procedure in section 4 passes.

## 1. What changed

| Gap ([LIMITATIONS](LIMITATIONS.md#memory-protection-gaps)) | Change |
|---|---|
| Mutex fields trusted; any ceiling accepted | Mutex state is in kernel memory (`g_k.mtx`). Tasks pass an id. Mutexes are created before the scheduler starts, with their users declared; the kernel computes the ceiling from the users and refuses everyone else. Release is in reverse order only, at most 4 deep. |
| Address check wraps | `size <= end - a`, no sum of caller values; misaligned addresses are refused. |
| ADC queue control block in shared memory | The interrupt keeps its index in kernel memory and writes only to a fixed array. The consumer does at most 16 steps whatever the shared indices say. |
| Stack pointer not checked at a context switch | PendSV compares the PSP with the limits of the running task's stack before it stores anything. A task outside its stack is parked, or the controller reset if the task is critical (fault kind 13). |

Other caller-supplied values were reviewed. Event flags stay in shared memory: the kernel uses them only as a
number, at a checked address, and compares waiters by address. Sleep, wait and trace arguments are plain numbers.

Still open by design: all tasks share one `.app_shared` region, so a task can falsify another task's data; a declared
user can hold a mutex for ever; the fault injector itself is reachable from shared memory in the test images.

## 2. Software tests

- `tests/test_hostile_task.c` drives the real system-call dispatcher and ADC interrupt with forged objects, edge
  addresses and 40,000 random calls under ASan and UBSan. `tests/hostile_on_old_kernel.sh` runs the same file against
  commit 906c49c, where all six attacks succeed.
- `tests/emulate_switch.py` runs the built image on an emulated Cortex-M4. On the release image an unprivileged task
  gains kernel privilege through the stack-pointer gap; on this one it is stopped before anything is written.
  The new fault-campaign cases also run there. The emulator has no MPU, no interrupt controller and no real
  timing, and the floating-point path was not exercised.
- `make mutation-test` breaks each new check in the C code in turn; a test fails every time. The assembly check is
  covered by the emulator run.

## 3. Cost

Instructions executed, from `tests/emulate_switch.py --cost`, release against this branch:

| Path | Release | Here |
|---|---:|---:|
| Context switch (PendSV) | 124 | 133 |
| ADC interrupt handler, 2,000 per second | 92 | 36 |
| Ceiling mutex: lock / unlock call | 129 / 137 | 131 / 138 |
| Event flag set, nobody waiting | 90 | 96 |

**Estimate, not a measurement:** PendSV took 316 cycles (median) for 124 instructions on the board, about 2.5 cycles
each, so a context switch should grow by about 23 cycles or 0.5 us, and start latency by the same amount.

Flash (text + data) grows by 208 bytes in the kernel (benchmark image without new test cases), static RAM by 152 bytes.
The three new fault-injection cases add 864 bytes to the benchmark image.

## 4. January board procedure

One session, one board, same USB port and cable. Images: release (R) and this branch (H), `benchmark` and `phase2`.
Record the sha256 of each before flashing. The campaign script overwrites `results/fault_campaign.json`: copy the
result aside and restore the recorded file.

| Step | Command and amount | Pass |
|---|---|---|
| 1. Faults, H | `python3 host/fault_campaign.py`, three times (17 old and 8 new cases) | 25 of 25 each time; 0 control misses in contained and refused cases |
| 2. Latency, R and H | `python3 host/experiment.py NAME --secs 60`, five runs each, alternating | medians of start latency p50 and p99: H at most 1.5 us above R; 0 misses; no reset |
| 3. Context switch, R and H | `ctxbench` image, `host/ctxbench.py`, three runs each | reported, no limit |
| 4. Mutex, H | `inversion` image, both protocols, 500 samples each | blocking under the ceiling protocol at most 1,000 us |
| 5. Zephyr at `-O2` | build with `ZEPHYR_ARGS=-DEXTRA_CONF_FILE=speed.conf scripts/zephyr_image.sh`, five 60 s runs, and five of the old build | reported; the build log must show `-O2` |
| 6. Phase 1 soak, H | `python3 host/soak.py NAME --hours 2.9`, at least 10,000,000 control periods | 0 critical misses, 0 faults, no reset |
| 7. Phase 2 campaign and soak, H | `scripts/phase2_campaign_final.sh`, then `host/phase2_soak.py` with 10,000,000 periods and forced ESP32-S3 crashes | the frozen gates of [PHASE2_FAULT_MODEL.md](PHASE2_FAULT_MODEL.md) |

The limits are fixed now. **Stop and flash R back** on any unexpected reset, kernel-mode fault, critical miss or an
accepted hostile call; keep the data. If step 1 fails, do not start the soaks.

After a pass: merge, move the published numbers to the new image, and re-derive the inputs of the schedulability
analysis, which still use maxima measured on the release image. If only steps 6 or 7 are missing, the branch stays
open.
