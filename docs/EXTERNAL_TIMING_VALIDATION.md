# External Timing Capture and Validation (Logic Analyzer / Oscilloscope)

> **Verification Status — Ready for January Hardware Capture**: The tooling, parsers, reconciliation engine, and test suite in [`tools/timing_validation/`](../tools/timing_validation/) are implemented and verified end-to-end against **deterministic synthetic traces**. **No external logic-analyzer or oscilloscope hardware captures have been recorded on the physical UNO R4 WiFi yet.** Physical hardware capture and reconciliation against on-target DWT/GPT320 logs are scheduled for January bench testing.

## 1. Purpose

All existing Phase 1 and Phase 2 timing numbers in `results/` come from Kestrel-RT's own internal 48 MHz GPT320/DWT counters (`docs/BENCHMARKS.md`). External GPIO capture with an independent quartz-referenced logic analyzer or oscilloscope provides orthogonal verification of:
- True wall-clock control period and period jitter (detecting any internal timer misconfiguration or HOCO frequency error),
- Independent release-to-start latency and active execution pulse width,
- Independent hardware deadline-miss observation,
- Cross-correlation and clock-drift reconciliation against Kestrel-RT's binary `KR` telemetry stream (`job_record_t`).

## 2. Supported External Capture Formats

[`tools/timing_validation/parsers.py`](../tools/timing_validation/parsers.py) normalizes three common bench capture formats into edge lists (auto-detected via `--format auto`):

1. **Saleae Logic 2 CSV** (`--format saleae`): Digital CSV (`Time [s], Channel 0, ...` or named columns), handling both transition-only and uniformly sampled exports.
2. **sigrok / PulseView CSV** (`--format sigrok`): Handles `;` and `#` metadata comment lines (including `; Samplerate: 24 MHz`), optional explicit time columns, or headerless uniform sample streams with `--sample-rate-hz`.
3. **Rigol Oscilloscope CSV** (`--format rigol`): Supports both Rigol 2-row metadata exports (`X,CH1,CH2,Start,Increment` / `Sequence,Volt,Volt,...`) and `Time(s),CH1(V)` exports, applying a configurable Schmitt trigger (`--threshold-v`, `--hysteresis-v`) with linear sub-sample threshold interpolation.

## 3. GPIO Probe Wiring and Instrumentation Plan (January Bench Capture)

### Electrical Caution (5 V I/O Rail)
The Renesas RA4M1 on the Arduino UNO R4 WiFi operates at **5 V logic** (unlike 3.3 V Cortex-M boards). Before connecting a logic analyzer:
- Confirm the analyzer inputs are **5 V-tolerant** (e.g., Saleae Logic Pro 8/16, or buffered FX2LP/sigrok probes rated to 5 V) OR insert a 5 V-to-3.3 V level shifter / resistive divider, OR use 10x oscilloscope probes (`--threshold-v 2.5 --hysteresis-v 0.3` for 5 V CMOS levels).
- Connect a short ground lead from the UNO R4 WiFi `GND` header directly to the analyzer/scope ground to prevent ringing on fast GPIO edges.

### Pins Reserved by Kestrel-RT (DO NOT PROBE AS OUTPUTS)
- `P014` (A0): ADC0 channel 9 input (`drivers/adc/adc.c`).
- `P109`, `P110`: SCI9 host telemetry UART to ESP32-S3 USB bridge (`drivers/uart/sci_uart.c`).
- `P501`, `P502`: SCI1 Phase 2 interprocessor link to ESP32-S3 (`drivers/uart/sci1_link.c`).
- `P408`: `GPIO_USB_MUX` — **forbidden** (`drivers/gpio/gpio.c` rejects configuration; toggling disconnects USB bridge and SWD).

### Recommended Probe Channels and Instrumentation Points
Verify exact Arduino header-to-RA4M1 port mappings against the Arduino UNO R4 WiFi (`ABX00087`) schematic before wiring. Use four free RA4M1 digital pins (e.g., on `PORT1`/`PORT3`) toggled via single-write atomic `PCNTR3` (`gpio_write()` in `drivers/gpio/gpio.c`, zero read-modify-write overhead):

| Channel Name | Signal Semantics | Kernel Instrumentation Point (Instrumentation Build Only) |
|---|---|---|
| `control_pin` | HIGH while `control` job executes, LOW otherwise | Set HIGH in `kestrel_sched_switch()` when dispatching task 0 (`control`); set LOW in `k_job_end_locked()` when task 0 completes (keeps `control` unprivileged without altering MPU policy). |
| `release_pin` | Short HIGH pulse at `control` release | Pulse HIGH/LOW inside `k_alarm_isr()` when task 0 is released (`kernel/scheduler/sched.c`). Enables direct release-to-start latency measurement; if omitted, the tool estimates relative start jitter from an OLS nominal period grid. |
| `isr_pin` | HIGH during `k_alarm_isr()` body | Set HIGH at `k_alarm_isr()` entry, LOW before exit. |
| `miss_pin` | HIGH pulse on any deadline miss | Pulse HIGH/LOW where `TE_DEADLINE_MISS` is emitted (`kernel/scheduler/sched.c`). |

> **MPU note**: Unprivileged tasks (`control`, `safety`, `sensor`, `health`, `logger`) cannot write `R_PORTn->PCNTR3` directly because Kestrel-RT's MPU (`safety/mpu/mpu.c`) isolates peripheral registers to privileged mode. Placing the single-instruction `PCNTR3` writes in privileged kernel hooks (`kestrel_sched_switch`, `k_job_end_locked`, `k_alarm_isr`) preserves full MPU isolation during external timing validation.

## 4. Metrics and Reconciliation Tolerance Gates

[`tools/timing_validation/metrics.py`](../tools/timing_validation/metrics.py) and [`tools/timing_validation/reconcile.py`](../tools/timing_validation/reconcile.py) compute:
- **External period & jitter**: min, p50, p95, p99, p99.9, max, std, peak-to-peak jitter, cycle-to-cycle jitter, and OLS clock drift in **ppm** vs nominal period.
- **Release-to-start latency & active pulse width**: exact when `release_pin` is captured (`release_source = "hardware_pin"`), or grid-relative when only `task_pin` is captured (`release_source = "estimated_nominal_grid"`).
- **Anomaly detection**: dropped edges / skipped periods (`dt > 1.5 * T_nom`), runt glitches (`< 50 ns`), stuck pins, unclosed trailing pulses, and deadline-miss pulses.
- **Cross-correlation & reconciliation against internal `KR` logs**: aligns arbitrary capture start offsets via lag search on execution-time profiles, removes fixed GPIO-to-syscall systematic offset (`C_ext - C_int`), and evaluates 7 explicit pass/fail gates:

| Gate | Default Limit | Rationale |
|---|---:|---|
| `clock_drift_ppm` | $\le 15,000\text{ ppm}$ ($\pm 1.5\%$) | Covers RA4M1 internal HOCO factory tolerance ($\sim\pm 1.0\%$) plus temperature margin; tighten (e.g. `--max-drift-ppm 500`) if verifying an external crystal. |
| `exec_residual_p99_us` | $\le 5.0\text{ us}$ | 99th-percentile per-job agreement after systematic GPIO/syscall offset removal. |
| `exec_residual_max_us` | $\le 15.0\text{ us}$ | Maximum single-job residual discrepancy. |
| `systematic_offset_us` | $\le 25.0\text{ us}$ | Bounds expected difference between GPIO fall and `SVC_WAIT_PERIOD` DWT stamp (~10–12 us). |
| `period_jitter_p2p_us` | $\le 60.0\text{ us}$ | Consistent with observed Phase 1/2 start-latency spread (~30 us p2p). |
| `missed_deadlines` | $0$ | Zero tolerance on both external probe and internal `JR_FLAG_MISS`. |
| `dropped_edges` | $0$ | Ensures clean capture integrity with zero missing pulses. |

## 5. Bench Capture Procedure (January)

1. Build and flash the instrumentation-enabled firmware variant (keeping baseline Phase 1/2 binaries untouched).
2. Connect logic analyzer channels (`control_pin`, `release_pin`, `isr_pin`, `miss_pin`, `GND`) at $\ge 24\text{ MS/s}$ (41.7 ns resolution, matching Kestrel-RT's 20.8 ns tick domain within 2x).
3. Start internal binary capture over USB telemetry:
   ```bash
   python3 host/kestrel_link.py record results/raw/jan_bench_internal.bin --secs 30
   ```
4. Simultaneously capture 10–30 s on the logic analyzer and export CSV (Saleae Logic 2 or PulseView).
5. Run reconciliation with strict gate enforcement:
   ```bash
   python3 tools/timing_validation/validate_timing.py reconcile \
     path/to/capture_saleae.csv \
     results/raw/jan_bench_internal.bin \
     --task-id 0 \
     --task-channel control_pin \
     --release-channel release_pin \
     --isr-channel isr_pin \
     --miss-channel miss_pin \
     --period-us 1000 --deadline-us 1000 \
     --fail-on-gate \
     --json-out results/external_timing_reconcile.json
   ```

## 6. Synthetic End-to-End Verification (Available Today)

```bash
# Run full unit & end-to-end test suite (Saleae, sigrok, Rigol, skew/drop/miss/lag gates)
python3 -m unittest discover -s tools/timing_validation -v

# Generate a deterministic synthetic capture bundle + reconcile it
python3 tools/timing_validation/validate_timing.py generate-synthetic /tmp/kestrel_synth --jobs 100 --drift-ppm 250
python3 tools/timing_validation/validate_timing.py reconcile \
  /tmp/kestrel_synth/capture_saleae.csv \
  /tmp/kestrel_synth/internal_kestrel_jobs.bin \
  --release-channel release_pin --isr-channel isr_pin --miss-channel miss_pin --fail-on-gate
```
