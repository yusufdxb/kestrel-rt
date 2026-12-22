# Validation

Evidence for each component and the environment it was observed in. Numbers are in [RESULTS](RESULTS.md); limits are in [LIMITATIONS](LIMITATIONS.md).

## Evidence per component

- Phase 1 runtime: Evidence 10,429,500 control periods (2.9 h), 0 deadline misses, 0 overruns, 0 faults, no reset; 17/17 fault-campaign cases pass on the final firmware; Environment one UNO R4 WiFi (RA4M1), physical board
- Phase 1 latency comparison: Evidence control start p50 / p99: Kestrel 24.6 / 44.9 us, FreeRTOS 11.1.0 15.9 / 18.7 us, Zephyr 4.2.0 32.7 / 44.6 us, superloop 32.0 / 54.7 us; Environment same six-task workload and drivers on the same board
- Phase 2 fault isolation: Evidence 10,003,440 control periods with 11 forced ESP32-S3 crashes: 0 RA4 resets, 0 critical misses, 0 desyncs; 15,000 malformed frames, 0 accepted; 32/32 stale frames rejected; Environment UNO R4 WiFi (RA4M1 + ESP32-S3 fork), physical board
- Phase 2 cost: Evidence fixed +3.3 us at control start-latency p99 (44.54 -> 47.88 us); Environment UNO R4 WiFi, physical board
- Control workload: Evidence synthetic, timing-representative task set; Environment UNO R4 WiFi, physical board

## Design decisions

Each choice is tied to a measured failure mode in [docs/DESIGN_DECISIONS.md](DESIGN_DECISIONS.md):
static allocation, fixed priorities with skip-release overruns, PendSV switching, bounded IPC, the
priority-ceiling mutex, DMA for all UART traffic, watchdog voting, MPU stack/kernel protection,
drop-over-block telemetry, binary tracing and the Phase 2 communications budget.

## Open questions

v1.0 is complete; these are open questions, not scheduled work:

- Reproduce the campaigns on a second board.
- Isolate the cause of the +3.3 us Phase 2 p99 shift.
- Evaluate the runtime on another Cortex-M target.

## Limitations

The full list is in [LIMITATIONS](LIMITATIONS.md).

- Evaluated on one physical UNO R4 WiFi.
- The runtime makes no RTOS, MISRA or SIL certification claim (MISRA-inspired rules are listed in the architecture notes) and is not formally verified.
- Phase 2 isolates faults on the UART link. The ESP32-S3 keeps physical RESET, boot-mode and SWD control over the RA4M1, so it is not a security boundary.
- FreeRTOS had lower control-start latency and a smaller kernel.
- Memory protection does not hold against misuse of system calls or shared kernel objects.
- The Zephyr baseline was not built with the same optimization as the others.
- The control workload is a synthetic task set; no robot or motor was driven.
- The cause of the +3.3 us Phase 2 p99 shift is not isolated, and the command path starves under overload. Everything known to be weak or unexplained is in [docs/LIMITATIONS.md](LIMITATIONS.md).
