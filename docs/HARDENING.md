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
| Stack pointer not checked at a context switch | PendSV compares the PSP with the limits of the running task's stack before it stores anything. A task outside its stack is parked, or the controller reset if the task is critical (fault kind 13). With the FPU in use the limit accounts for the 72 bytes that are saved later. |
| Mailbox pointer and size in shared memory | The descriptor is `const`: tasks cannot change where or how much is copied. |
| Faults of a noncritical task that reset the controller | SP = 0 and `BKPT` (fault kind 14) are contained. A pending FPU register save of a stopped task is dropped, so it cannot cause a second fault. A system call whose frame could not be stacked, as in an ordinary stack overflow, is cancelled with the task; before, it ran on the scratch stack and reset the controller. Calls from a parked task are ignored. |
| Mutex of a faulted task never released | It is released but marked. Every `kestrel_mutex_lock()` returns `KE_ABANDONED` without the mutex, until a user takes it with `kestrel_mutex_recover()`, puts the data in order and calls `kestrel_mutex_repaired()`. The compiler warns if the result of a lock is ignored. |

**Stack headroom.** At a context switch a task needs 104 bytes above the canary for its saved registers, plus the
hardware frame: 32 bytes, or 104 if it uses the FPU. With guard and canary, 244 bytes of an FPU task's stack are not
available to the task itself. A task that comes closer to the limit is stopped as an overflow, even without FPU use.

Other caller-supplied values were reviewed. Event flags stay in shared memory: the kernel uses them only as a
number, at a checked address, and compares waiters by address. Sleep, wait and trace arguments are plain numbers.

Still open by design: all tasks share one `.app_shared` region, so a task can falsify another task's data, including
a mailbox sequence number, which stops control from voting and leads to a watchdog reset; a declared user can hold a
mutex for ever; the fault injector itself is reachable from shared memory in the test images.

## 2. Software tests

- `tests/test_hostile_task.c` drives the real system-call dispatcher and ADC interrupt with forged objects, edge
  addresses and 40,000 random calls under ASan and UBSan. `tests/hostile_on_old_kernel.sh` runs the same file against
  commit 906c49c, where all six attacks succeed.
- `tests/emulate_switch.py` runs the built image on an emulated Cortex-M4, with live FPU registers where it matters.
  On the release image an unprivileged task gains kernel privilege through the stack-pointer gap; on this one it is
  stopped before anything is written. It covers the fault cases above, the recovery of a dead task's mutex, S0 to S31
  across a switch, and the board cases 13 to 18 and 21. The emulator has no MPU and no interrupt controller; exception entry
  and lazy register saving are imitated, and there is no real timing.
- `make mutation-test` breaks each new check in the C code in turn; a test fails every time. The assembly check is
  covered by the emulator run.

## 3. Cost

Instructions executed, from `tests/emulate_switch.py --cost`, release against this branch:

| Path | Release | Here |
|---|---:|---:|
| Context switch (PendSV) | 124 | 135 |
| ADC interrupt handler, 2,000 per second | 92 | 36 |
| Ceiling mutex: lock / unlock call | 129 / 137 | 144 / 142 |
| Event flag set, nobody waiting | 90 | 100 |

**Estimate, not a measurement:** PendSV took 316 cycles (median) for 124 instructions on the board, about 2.5 cycles
each, so a context switch should grow by about 28 cycles or 0.6 us, and start latency by the same amount.

Flash (text + data) grows by 580 bytes in the kernel (benchmark image without new test cases), static RAM by 184 bytes.
The new fault-injection cases add 1,188 bytes to the benchmark image.

## 4. January board procedure

One session, one board, same USB port and cable. Images: release (R) and this branch (H). Record the sha256 of each
before flashing. Use new result names throughout (prefix `jan1_`): the scripts refuse to overwrite a recorded
campaign, and no recorded file may change.

| Step | Command and amount | Pass |
|---|---|---|
| 1. Faults, H | `python3 host/fault_campaign.py --out jan1_faults_1.json`, three times (17 old and 15 new cases) | 32 of 32 each time; 0 control misses in contained and refused cases. The ADC cases pass only if the sensor task receives four new samples within 20 ms. `breakpoint` also requires that the recorded HFSR is exactly 0x80000000 (DEBUGEVT): the containment relies on it, and emulators differ from the architecture manual here. |
| 2. Latency, R and H | `python3 host/experiment.py jan1_lat_R1 --secs 60`, five runs each, alternating, `benchmark` image | medians over the runs: start latency p50 and p99 of H at most 1.5 us above R. Every H run: maximum at most 2 us above the largest R maximum and at most 55 us; PendSV median at most 40 cycles above R; PendSV maximum at most 1,190 cycles; 0 misses; no reset |
| 3. Context switch, R and H | `ctxbench` image, `python3 host/ctxbench.py jan1_ctx_R1 --secs 30`, three runs each | signal-to-wake and block-to-resume, p50 and p99: H at most 1 us above R; maximum at most 2 us above R |
| 4. Mutex, H | `inversion` image, both protocols, 500 samples each | blocking under the ceiling protocol at most 1,000 us |
| 5. Zephyr at `-O2` | build with `ZEPHYR_ARGS=-DEXTRA_CONF_FILE=speed.conf scripts/zephyr_image.sh`, five 60 s runs, and five of the old build | reported; the build log must show `-O2` |
| 6. Phase 1 soak, H | `python3 host/soak.py jan1_soak --hours 2.9`, at least 10,000,000 control periods | 0 critical misses, 0 faults, no reset |
| 7. Phase 2 baselines, H | B0: stock bridge and link compiled out; B1: fork, idle mailbox (both as in [PHASE2_FAULT_MODEL.md](PHASE2_FAULT_MODEL.md)); `python3 host/phase2_run.py jan1_B0 --secs 60 --no-esp` and `jan1_B1 --secs 60`, twice each | gate G1, B1 against the new B0. The recorded B0 belongs to the old kernel and must not be used. PendSV maximum at most 1,190 cycles. |
| 8. Phase 2 campaign and soak, H | `PREFIX=jan1_ scripts/phase2_campaign_final.sh`, B2, the controls N2, N3 and N4 with their builds (PHASE2_FAULT_MODEL.md), then `python3 host/phase2_soak.py jan1_soak_p2 --periods 10000000 --crash-every 900` | the other frozen gates, G2 to G9; PendSV maximum at most 1,190 cycles in every run. The recorded maximum of 1,114 came from this image, in the flood case FF5. |
| 9. Schedulability, no board | replace `exec_results` in `tools/rta/tasksets/phase1.json` and `phase2.json` by the H runs, with the same coverage as now: for Phase 1 the nominal runs, the 5 s telemetry stall, B0 and N1; for Phase 2 B1, B2, N2 to N4, every campaign case and the soak (link time of N3 and N4 left out as now). Then `rta_analyze.py sync`, `report` | both task sets conditionally schedulable at margin 1.25 with the new maxima. Phase 2 starts with only 5 % to spare on kernel overheads. |

**Merge only if all nine steps pass.** The limits are fixed now, and the 1.25 margin must not be lowered.

**Expected margin, and the fallback.** The PendSV maximum should be about 1,143 cycles (1,114 recorded plus 11
instructions). With that and slightly longer system calls, about 3 % is
left on the kernel overheads. With all other maxima unchanged, step 9 passes up to a PendSV maximum of 1,232 cycles. One more interrupt landing inside the
longest switch could exceed that. The task that fails first is `health`, which is not critical; the critical tasks stay
inside their deadlines far beyond it. It still counts as a failure: the claim covers all tasks.

If only the PendSV limit or step 9 fails, there is one fallback, declared here in advance: the single-alarm build
(`-DKESTREL_EXP_SINGLE_ALARM=1`, [EMPTY_TIMER_INTERRUPT.md](EMPTY_TIMER_INTERRUPT.md)), for which step 9 passes up to 1,296
cycles; its PendSV limit is 1,250. It is a different image with its own hash, so it has to pass **all nine steps from the
beginning**, and it would become the default build. If it fails as well, or anything else fails, the branch does not
merge.

**Stop and flash R back** on any unexpected reset, kernel-mode fault, critical miss or accepted hostile call; keep the
data. If step 1 fails, do not start the soaks. After a pass, move the published numbers to the new image.
