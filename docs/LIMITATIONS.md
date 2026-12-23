# Limitations

## Scope (by design)
- Not a general-purpose RTOS: at most 8 tasks, static task set, unique priorities, no dynamic creation,
  no heap, no filesystem, no shell, no networking on the RA4M1, no POSIX.
- No certification claim (hard real-time or functional safety). MISRA principles are applied selectively;
  no MISRA compliance claim.
- Single core; the IPC primitives rely on it (the priority-ceiling mutex in particular).

## Memory protection gaps
Found by source review after the board runs. They are in every published image, and the 17 fault cases do not cover
them: those test direct access to protected memory, not misuse of kernel services. None has been exercised on the
board. An unprivileged task, whether hostile or with a wild write into `.app_shared`, can:

1. **Corrupt kernel memory through a mutex.** `kmutex_t` lies in task-writable memory and the kernel trusts its
   fields (`kernel/ipc/mutex.c`). A ceiling of 20 is accepted and writes a pointer to `level_owner[41]`, an array of
   32. A forged owner makes unlock take the lock depth from 0 to 255 and restore a level read from outside the
   array.
2. **Outrank every task.** A mutex with the valid ceiling 7 raises even the lowest task above control. If it never
   unlocks, all other tasks starve and the watchdog resets the controller.
3. **Pass an address outside its memory.** The range check in `k_user_ptr_ok()` (`kernel/syscall.c`) wraps, so
   0xFFFFFFFC with size 4 is accepted for event flags and mutexes. The kernel then accesses that address. The
   expected result is a bus fault in the kernel and a reset.
4. **Redirect writes made by an interrupt.** The control block of the ADC queue, including its storage pointer,
   mask and element size, lies in `.app_shared` (`drivers/adc/adc.c`). The ADC interrupt writes through it 2,000 times
   per second with kernel privilege, so changing it lets a task write to kernel memory.
5. **Gain kernel privilege with the help of a second task.** The context switch does not check the task's stack
   pointer. If a task moves it into `.app_shared`, its saved context, including the privilege bit, is stored where
   another task can change it. Demonstrated on the release image in an emulator.
6. **Make a critical task overwrite its own stack.** The mailbox control blocks, with a data pointer and a size, lie in
   `.app_shared` (`kernel/ipc/mailbox.h`). A larger size makes control or safety copy past the end of a local variable;
   the kernel is not reached, but the critical task crashes and the controller resets.
7. **Reset the controller where only the task should be stopped.** Four faults of a noncritical task are not contained:
   a system call made with too little stack left, which includes an ordinary stack overflow at that point (the call
   stays pending and then runs without a valid frame); a stack pointer of 0 (the fault handler's own range check
   wraps); a stack pointer just above the stack with the FPU in use; and a `BKPT` instruction. The recorded overflow
   case, which overflows in ordinary code, is contained.
8. **Block mutexes by faulting.** A task that faults while it holds a ceiling mutex never releases it, and every mutex
   with the same ceiling is refused from then on. Only the priority-inversion demo uses mutexes.
9. **Falsify another task's data.** All tasks share one writable region. For example, a damaged mailbox sequence
   number keeps control from voting, and the watchdog resets the controller.

What still holds: direct reads and writes of kernel memory by a task are blocked by the MPU (17 of 17 fault cases).

**Effect on the ESP32-S3 results: none found.** Data from the ESP32-S3 cannot trigger any of these. The Phase 2 image
contains no call to the mutex or event-flag services: its `svc` instructions are job end, health vote, time, trace,
assert and task exit. The link task parses frames into kernel memory, and an accepted frame can only cause a reply, set a
telemetry option, or set one of three range-checked numbers. This argument is from the source and the disassembly,
and it assumes that the link task itself, which is privileged, has no memory error; the malformed-frame and fuzz
tests found none.

## Reaction to a hung task
- A critical task that stops is noticed after its vote window (10 ms for control, 20 ms for safety and sensor), and
  the watchdog resets the controller about 350 ms after its last feed. That is some 350 lost periods of the 1 ms loop.
  With the bootloader delay, operation resumed after about 1.0 s in the fault campaign.
- No safe output state is defined. The firmware drives no actuator, and what a connected one would do during a hang,
  the reset and the restart has not been designed or tested.

## Measured weaknesses
- **Release-to-start latency is higher than FreeRTOS** on this hardware (control p50 24.6 us vs 15.9 us, p99
  44.9 vs 18.7 us). The kernel timer ISR does per-job accounting and 64-bit tickless timekeeping; the
  context-switch path is ~2.7 us slower per signal-to-wake than FreeRTOS notifications.
- **Tail latency from the kernel timer ISR**: it runs above every device interrupt by design; when it lands
  inside a context switch it adds up to ~26 us (0.1% of ctxbench samples).
- **Kernel footprint** (12.3 KB flash, 6.0 KB RAM) is larger than the FreeRTOS kernel in the comparison
  configuration (2.8 KB / 0.9 KB), because it includes fault capture, crash log, MPU policy, supervisor and
  instrumentation.
- **Overload recovery**: when the CPU is overloaded the lower-priority command/telemetry task starves, so the
  host cannot reduce the load remotely; critical tasks keep voting, so the watchdog does not reset either.
- Unexplained: at 300 kHz interrupt storm, 1.3% of kernel-timer entries exceeded 5.3 us (max 12.8 us) although
  the storm has a lower priority.

## Platform constraints (UNO R4 WiFi)
- The host link goes through the ESP32-S3 USB bridge. Observed on this board: its CDC data path stalls when the
  host stops reading and sometimes around RA4 resets (especially SWD-driven ones); repeated hub-port cycles
  left it unable to enumerate (physical replug needed, twice). The RA4M1 kept running in every case.
- Automatic bootloader entry through the bridge is unreliable on this board; uploads use an SWD-assisted
  double-tap entry. Flash is never written over SWD.
- Warm resets pass through the Arduino bootloader's 500 ms double-tap wait, which dominates recovery time.
- RSTSR0.PORF is not reliably set when Kestrel runs after a power-up; cold boot is inferred from lost VBATT
  backup-register contents.
- Writing the crash record to the VBATT backup registers costs about 9 us per byte (1.1 ms per record).
- Code runs from flash at one wait state (48 MHz); straight-line kernel code executes at a CPI of about 3.

## Measurement limits
- Start latency is task-observed (first instruction of the job); Kestrel's execution time includes its own
  job-end system call; exact definitions per system in docs/BENCHMARKS.md.
- **Zephyr was probably built for size, the other systems with `-O2`.** `baselines/zephyr/prj.conf` sets no
  optimization level and Zephyr's default optimizes for size. Its latency, execution time and footprint are
  therefore not comparable with the rest.
- Zephyr is measured in its own SysTick cycle domain with a one-time tick-edge calibration (few-cycle error).
- On-target histograms report bin upper edges; values above a histogram's range are reported as maxima only.
- The benchmark image keeps experiment hooks reachable from the host link (MPU off, flash-cache off, storm,
  fault injection); a production image would compile them out.

## Not implemented
CAN (controller present, no transceiver on the board; loopback driver not written), native USB, low-power modes,
DTC.

## Phase 2 (ESP32-S3 split architecture)
- **Fault isolation, not security.** The ESP32-S3 holds hardware authority over the RA4M1 by board design:
  RESET (GPIO4), MD (GPIO9) and SWD through CMSIS-DAP. A malicious ESP firmware can reset, halt or reprogram
  the RA4; nothing in software can prevent that. The defended boundary is the UART mailbox only.
- The RA4's host path (commands, telemetry, uploads) still runs through the ESP's USB bridge. ESP reboots
  interrupt it (job records lost in transit, counters on the RA4 intact); once, after an ESP task-watchdog
  reboot, the bridge's CDC data path stayed silent while enumerated.
- The ESP task watchdog (2 s, panic) is inherited configuration plus the mailbox task's subscription; the
  Wi-Fi/network stack itself is not individually supervised beyond the core idle-task check.
- A fixed +3.3 us shift of the control start-latency p99 appears whenever the link task exists (B0/N1 44.54
  -> B1 47.88 us), independent of traffic; the cause is assumed, not isolated (timer-ISR coincidence).
- The RA4 accepts at most 400 ESP frames/s by policy and drops excess at the DMA ring; the ESP gets no
  back-pressure signal other than the acknowledged sequence in HEARTBEAT.
- The SoftAP password is a local secret (esp/secrets.env), WPA2-PSK; UDP control is unauthenticated on that
  network (fault-injection commands are a test feature and would be compiled out in a product).
- One board, one ESP firmware base (Arduino bridge 0.5.2 / arduino-esp32 2.0.9); Wi-Fi throughput numbers
  are from a single SoftAP client at an unmeasured distance.

## Summary, formerly on the front page

Not proven: one board was tested, the control workload is synthetic (no motor was driven), all times come from the board's own counters, and there is no worst-case guarantee. Memory protection does not hold against a task that misuses system calls or shared kernel objects: such a task can corrupt kernel memory and starve or reset the controller ([details](LIMITATIONS.md#memory-protection-gaps)).

- One physical UNO R4 WiFi; no external instrument has checked the times yet ([protocol](EXTERNAL_TIMING_VALIDATION.md)).
- Not certified (RTOS, MISRA, SIL) and not formally verified.
- The ESP32-S3 keeps physical RESET, boot-mode and debug control over the RA4M1, so the split is fault isolation, not a security boundary.
- The memory protection has known gaps, found in review after the board runs and not covered by the 17 fault cases ([details](LIMITATIONS.md#memory-protection-gaps)).
- A hung critical task is caught by a watchdog reset after about 0.35 s, and no safe output state is defined.
- Everything known to be weak is in [docs/LIMITATIONS.md](LIMITATIONS.md).
