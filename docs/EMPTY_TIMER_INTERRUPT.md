# Empty timer interrupt

After every 5 ms supervisor tick the kernel timer interrupt runs a second time and finds nothing to do. The
default firmware keeps this behaviour, because all published measurements were made with it. An experimental fix is
available as a build flag. **The fix has only run in the host simulator, never on hardware.**

## Cause

`k_alarm_isr()` in `kernel/scheduler/sched.c`:

1. `next = g_k.next_supervisor` starts the search for the next alarm. On a tick, that time is already due.
2. The task loop can only lower `next`.
3. After the supervisor has run, `if (g_k.next_supervisor < next)` compares the new, later time and changes nothing.
4. `program_alarm_from(next, now)` gets a time in the past and pends the interrupt again at once.

## Evidence

Recorded on the board: 51,601 timer interrupts for 43,001 control jobs of 1 ms (`results/cmp_kestrel_v2.json`), and
15,134,461 for 12,612,051 (`results/phase2/soak_p2.json`). Both ratios are 1.200: one extra interrupt per 5 jobs.
No deadline was missed and no event was lost because of it.

## Cost in the analysis

Response bounds in microseconds with the empty interrupt charged (default) and without it. The model charges
every interrupt at the largest cost seen, so the real saving per tick is smaller.

<!-- BEGIN COST -->
| Task | Phase 1 benchmark: default | single | Phase 2 with the ESP32-S3 link: default | single |
|---|---:|---:|---:|---:|
| control | 602.9 | 567.8 | 821.4 | 764.8 |
| safety | 716.5 | 681.3 | 978 | 939.5 |
| sensor | 868.4 | 833.2 | 1589.1 | 1532.5 |
| link | - | - | 2947.4 | 2899.1 |
| comms | 3385.6 | 3350.5 | 9496.2 | 8957.8 |
| health | 9740.7 | 9670.4 | 69699.7 | 59816.9 |
| growth limit, all tasks | 2.11x | 2.13x | 1.29x | 1.30x |
<!-- END COST -->

## Experimental fix

```bash
make APP=benchmark VARIANT=_single_alarm EXTRA_CFLAGS=-DKESTREL_EXP_SINGLE_ALARM=1
```

A supervisor time that is already due is no longer a candidate for the next alarm; the supervisor branch supplies
the new one. `scripts/compare_images.sh` checks in CI that the default images stay byte-identical to the release.

Simulation of the real `sched.c` and `timebase.c` in both builds (`SingleAlarmBuild` in `tools/rta/test_rta.py`):

- Independent task sets: exactly one interrupt fewer per tick, none empty, identical task results.
- 6,000 sets with releases, deadlines and wake-ups within 400 cycles of a tick, while the counter advances between
  register accesses inside the interrupt. The simulator stops if an event is left without an armed or pending
  interrupt, if a due event is not handled, or if a release disappears. None did.
- Three wrong versions of the fix are caught (`make mutation-test`).

The simulator does not cover the real interrupt controller, bus timing or the assembly code.

## January protocol: default against fix

One board, one session, `benchmark` and `phase2` images. Order: default, fix, default, fix, and so on.

| Step | Runs | Measured |
|---|---|---|
| A. Nominal | 5 per build and image, 120 s each (600,000 control jobs; every run crosses the 89.5 s counter wrap) | start latency p50, p99, max; interrupts per control job; timer interrupt and latency histograms; misses; watchdog feeds |
| B. Deadline alarm | 20 injections per build, `--inject 12:control:1` | misses and overruns counted per injection |
| C. Faults | the fault campaign once per build | outcome of each case |

The fix is **accepted for adoption** only if all of these hold:

- Interrupts per control job: 1.200 +- 0.001 for default, 1.000 +- 0.001 for the fix.
- Misses, overruns, watchdog warnings and unplanned resets are 0 in every run of step A.
- Watchdog feeds equal elapsed time / 5 ms, +- 2 per run. A lost tick would show here.
- Start latency p50, p99 and max of the fix are at most 0.5 us above the default, comparing medians of the 5 runs.
- Steps B and C give the same result for both builds.

**Rollback:** on any failure, or any difference that cannot be explained, stop, keep the data, flash the default
image, check its sha256 against the release, and repeat one step A run to confirm 1.200. The flag then stays
experimental or is removed. Limits may not be changed after seeing data.

Adoption would change the kernel behind the published numbers. To be measured again before they could be quoted for
the new kernel: Kestrel's control start latency (24.6 / 44.9 / 49.0 us), the timer interrupt figures (416 / 984 /
1,071 cycles) and the context-switch tail in [BENCHMARKS.md](BENCHMARKS.md), the storm and overload tables, all
Phase 2 baselines and fault cases including the +3.3 us link cost, and both soak runs. FreeRTOS, Zephyr and
superloop numbers are unaffected.
