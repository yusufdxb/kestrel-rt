# Fixed-Priority Response-Time Analysis and Schedulability

Exact fixed-priority Response-Time Analysis (RTA) and schedulability verification for Kestrel-RT on the Renesas RA4M1 (ARM Cortex-M4F, 48 MHz), implemented in [`tools/rta/rta_analyze.py`](../tools/rta/rta_analyze.py) with source-derived task-set models in [`tools/rta/tasksets/`](../tools/rta/tasksets/) and automated regression tests in [`tools/rta/test_rta.py`](../tools/rta/test_rta.py).

## 1. Analytical Model

Kestrel-RT schedules up to 8 static application tasks with unique fixed priorities `1..7` (`idle = 0`) on a single Cortex-M4F core with synchronous first release at `t0` (critical instant) and constrained deadlines $0 < D_i \le T_i$ (`docs/SCHEDULER.md`).

For each periodic task $\tau_i$, the worst-case response time $R_i = J_i + w_i$ is solved by exact Joseph & Pandya / Audsley fixed-point iteration:

$$w_i^{(k+1)} = C_i^{\text{eff}} + B_i + \sum_{j \in hp(i)} \left\lceil \frac{w_i^{(k)} + J_j}{T_j} \right\rceil C_j^{\text{eff}} + \sum_{q \in \text{IRQ}} N_q\!\left(w_i^{(k)}\right) C_q$$

starting from $w_i^{(0)} = C_i^{\text{eff}} + B_i$, until $w_i^{(k+1)} = w_i^{(k)}$ (converged) or the bound exceeds the divergence cap. A task is schedulable iff it converges and $R_i \le D_i$.

### Term Definitions (Traced to Source)

1. **Effective job execution time ($C_i^{\text{eff}} = \lceil \alpha C_i \rceil + O_{\text{job}}$)**:
   - $C_i$: Task execution time in CPU cycles (`wcet_cyc`), scaled by uniform sensitivity multiplier $\alpha$ (nominal $\alpha = 1.0$).
   - $O_{\text{job}} = C_{\text{alarm\_isr}} + 2 \cdot C_{\text{pendsv}}$: Tickless release timer ISR (`k_alarm_isr`, `kernel/scheduler/sched.c`) plus two PendSV context switches (`arch/armv7m/context_switch.S`, switch-in and switch-out).
   - **Conservatism note**: Kestrel-RT's on-target `wcet_cyc` already includes interrupts that hit the task while running and the `SVC_WAIT_PERIOD` job-end system call (`kernel/scheduler/sched.c:k_job_end_locked`). Adding $O_{\text{job}}$ and $I_{\text{irq}}$ on top of measured `wcet_cyc` is therefore conservatively safe (never underestimates $R_i$).

2. **Blocking term ($B_i = B_{\text{kernel}} + B_{\text{mutex}, i}$)**:
   - **Kernel non-preemptible blocking ($B_{\text{kernel}}$)**: Derived from `arch/armv7m/cpu.h` (`KPRIO_TIMER = 1`, `KPRIO_DEVICE = 2`, `KPRIO_SVC = 4`, `KPRIO_PENDSV = 15`) and `PRIMASK` critical sections (`kcrit_enter()`/`kcrit_exit()`):
     $$B_{\text{kernel}} = \max(C_{\text{svc\_crit}}, C_{\text{pendsv}}) + L_{\text{irq\_entry}} + B_{\text{margin}}$$
     - Phase 1 (`results/cmp_kestrel_v2.json`): $\max(549, 654) + 203 + 103 = 960\text{ cyc}$ (`20.00 us`).
     - Phase 2 (`p2_B1.json`, `p2_FF5.json`, `soak_p2.json` envelope): $\max(535, 1114) + 229 + 97 = 1,440\text{ cyc}$ (`30.00 us`).
   - **Priority-ceiling mutex blocking ($B_{\text{mutex}, i}$)**: Under Immediate Priority Ceiling Protocol (`KMUTEX_CEILING`, `kernel/ipc/mutex.c`), a holder is raised immediately to scheduler level $2 \cdot \text{ceiling} + 1$, bounding blocking to a single critical section:
     $$B_{\text{mutex}, i} = \max \left\{ CS_{k, m} \;\middle|\; \text{prio}(\tau_k) < \text{prio}(\tau_i) \text{ and } \text{ceiling}(m) \ge \text{prio}(\tau_i) \right\}$$
     - In `apps/benchmark/main.c` and `apps/phase2/main.c`, all IPC uses lock-free seqlock mailboxes (`kmailbox_t`) and SPSC rings (`kq_spsc_t`), so $B_{\text{mutex}, i} = 0$.
     - In `apps/inversion/main.c`, `m_res` (`ceiling = 7`, held by `L` for `1,000 us`) yields $B_{\text{mutex}, H} = B_{\text{mutex}, M} = B_{\text{mutex}, \text{comms}} = 1,000\text{ us}$ and $B_{\text{mutex}, L} = 0$.

3. **Interrupt interference ($I_{\text{irq}}$)**:
   - Standard sporadic/periodic ISRs: $N_q(w) = \lceil w / T_q^{\min} \rceil$.
   - Storm-guarded burst ISRs (`drivers/uart/sci1_link.c`, `LINK_ERR_STORM = 32` errors at `10 us` 1 Mbaud character spacing per `LINK_MUTE_MS = 20 ms` mute window):
     $$N_{\text{burst}}(w) = \left\lfloor \frac{w - 1}{T_{\text{mute}}} \right\rfloor N_b + \min\!\left(N_b,\; \left\lceil \frac{((w - 1) \bmod T_{\text{mute}}) + 1}{T_{\text{char}}} \right\rceil\right)$$
     This arrival function is monotonically non-decreasing in $w$, preserving exact fixed-point convergence.
   - Modeled ISRs from source:
     - `adc_trigger_isr` (`drivers/adc/adc.c`, GPT2 @ 2 kHz, `KPRIO_DEVICE = 2`): $T = 500\text{ us}$, $C = 144\text{ cyc}$ (`3.0 us`).
     - `adc_scan_end_isr` (`drivers/adc/adc.c`, ADC0 @ 2 kHz, `KPRIO_DEVICE = 2`): $T = 500\text{ us}$, $C = 288\text{ cyc}$ (`6.0 us`).
     - `sci9_tx_chunk_isrs` (`drivers/uart/sci_uart.c`, DMAC0 end + TEI, `KPRIO_DEVICE = 2`): $T = 2,500\text{ us}$, $C = 384\text{ cyc}$ (`8.0 us` pair). SCI9 RX uses DMAC1 repeat mode (ISR only every 32 MB).
     - `gpt0_ovf_isr` (`kernel/time/timebase.c`, `KPRIO_TIMER = 1`): $T = 89.48\text{ s}$, $C = 120\text{ cyc}$ (`2.5 us`).
     - Phase 2 `sci1_tx_chunk_isrs` (`drivers/uart/sci1_link.c`, DMAC2 end + TEI, `KPRIO_DEVICE = 2`): $T = 5,000\text{ us}$, $C = 384\text{ cyc}$ (`8.0 us` pair). SCI1 RX uses DMAC3 repeat mode (ISR only every 64 MB).
     - Phase 2 fault mode `sci1_eri_storm_guarded`: $N_b = 32$, $T_{\text{char}} = 10\text{ us}$, $T_{\text{mute}} = 20\text{ ms}$, $C = 200\text{ cyc}$ (`4.17 us`).

## 2. Explicit Separation of Measured Data vs Analytical Bounds

| Basis | Source | What It Represents |
|---|---|---|
| **Measured hardware distributions** | `results/cmp_kestrel_v2.json`, `results/soak_10M.json`, `results/p2_B1.json`, `results/p2_FF5.json`, `results/phase2/soak_p2.json` | Observed p50, p95, p99, and maximum cycle/tick counts over 10.43M (Phase 1) and 10.00M (Phase 2) control periods on one physical UNO R4 WiFi. |
| **Analytical RTA bounds ($\alpha = 1.0$)** | `tools/rta/rta_analyze.py` | Worst-case response time $R_i$ under critical-instant phasing, measured max $C_i$, max kernel overhead $O_{\text{job}}$, kernel blocking $B_{\text{kernel}}$, and worst-case ISR arrivals. |
| **Sensitivity / margin bounds ($\alpha = 1.25, 1.5, 2.0, \alpha^*$)** | `tools/rta/rta_analyze.py --sensitivity` | Analytical schedulability under uniform WCET inflation to quantify margin against unexercised paths or workload growth. |

**Important limitation**: Static binary WCET analysis (such as aiT or OTAWA) was **not** performed. All $C_i$ inputs are Measurement-Based Execution Times (MBET) from hardware runs plus explicit scaling margins.

## 3. Phase 1 Results (`apps/benchmark/main.c`)

Model: [`tools/rta/tasksets/kestrel_phase1.json`](../tools/rta/tasksets/kestrel_phase1.json)
Overheads: $O_{\text{job}} = 2,379\text{ cyc}$ (`49.56 us`), $B_{\text{kernel}} = 960\text{ cyc}$ (`20.00 us`).
Utilization: $U_{\text{tasks}} = 0.3381$, $U_{\text{ovh}} = 0.1046$, $U_{\text{irq}} = 0.0212$, **$U_{\text{total}} = 0.4639$** (Liu-Layland bound $0.7435$ PASS; Hyperbolic $1.5118 \le 2.0$ PASS; Audsley OPA FEASIBLE in exact Kestrel order `control > safety > sensor > comms > health`).
Aperiodic task: `logger` (priority 1, stack budget 1,024 B, measured 104 B) runs only when all periodic tasks are blocked.

| Task | Prio | Crit | $T=D$ (us) | Stack (used/budget) | Measured $C$ p50 / p99 / max (us) | $B_i$ (us) | $I_{hp}$ (us) | $I_{\text{irq}}$ (us) | **RTA $R_i$ (us)** | **HW max resp (us)** | Slack (us) | Margin | Verdict |
|---|---:|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---|
| `control` | 7 | yes | 1,000 | 264 / 1,024 B | 172.3 / 172.7 / 181.3 | 20.00 | 0.00 | 19.50 | **270.35** | 213.17 | 729.65 | 73.0% | PASS |
| `safety` | 6 | yes | 2,000 | 312 / 1,024 B | 40.3 / 42.7 / 49.0 | 20.00 | 230.85 | 19.50 | **368.88** | 265.58 | 1,631.12 | 81.6% | PASS |
| `sensor` | 5 | yes | 2,000 | 256 / 1,024 B | 53.7 / 58.0 / 60.3 | 20.00 | 329.38 | 19.50 | **478.69** | 333.96 | 1,521.31 | 76.1% | PASS |
| `comms` | 3 | no | 10,000 | 408 / 2,048 B | 229.0 / 311.3 / 788.6 | 20.00 | 670.04 | 46.50 | **1,574.69** | 1,311.96 | 8,425.31 | 84.3% | PASS |
| `health` | 2 | no | 100,000 | 144 / 1,024 B | 2,324.7 / 2,333.3 / 2,333.8 | 20.00 | 2,848.27 | 125.50 | **5,377.17** | 4,442.13 | 94,622.83 | 94.6% | PASS |

Every analytical RTA bound strictly upper-bounds the physical hardware maximum (ratio $1.20\times$ to $1.43\times$).

### Phase 1 WCET Sensitivity and Breakdown Factor

- **Critical breakdown factor $\alpha^*$ (all periodic tasks)**: **$2.585\times$** ($U_{\text{total}} = 1.000$)
- **Critical breakdown factor $\alpha^*_{\text{crit}}$ (`control`, `safety`, `sensor`)**: **$3.678\times$** ($U_{\text{total}} = 1.369$)

| WCET Scale | $U_{\text{total}}$ | All Periodic | Critical Tasks | `control` $R$ (us) | Failing Tasks |
|---:|---:|---|---|---:|---|
| 1.00x | 0.4639 | PASS | PASS | 270.35 | none |
| 1.25x | 0.5484 | PASS | PASS | 315.69 | none |
| 1.50x | 0.6329 | PASS | PASS | 361.02 | none |
| 2.00x | 0.8020 | PASS | PASS | 451.65 | none |

### Theory vs Hardware Overload Sweep (`results/sweep_kestrel.json`)

Running `rta_analyze.py --verify-sweep results/sweep_kestrel.json` across all 11 hardware load points (`1.0x` to `6.5x`):
- **False-safe predictions**: **0 / 11 steps** (RTA never declared a task schedulable where hardware observed a miss).
- Predicted failure order matches hardware priority order exactly (`health` -> `comms` -> `sensor` -> `safety` -> `control`), conservatively ahead of observed hardware misses by 0.5–1.0 scale steps because rare `comms` 1 Hz spikes do not align with every critical instant.

### Interrupt Storm Sensitivity (`KPRIO_STORM = 3`, 80 cyc/ISR)

| Storm Rate | Storm $U_{\text{irq}}$ | $U_{\text{total}}$ | All Periodic | Critical Tasks | Predicted `control` $R$ (us) | Hardware Result (`docs/BENCHMARKS.md`) |
|---:|---:|---:|---|---|---:|---|
| 0 Hz | 0.000 | 0.4639 | PASS | PASS | 270.35 | 0 misses (response max 213 us) |
| 100 kHz | 0.167 | 0.6305 | PASS | PASS | 325.35 | 0 misses |
| 200 kHz | 0.333 | 0.7972 | PASS | PASS | 407.02 | 0 misses |
| 300 kHz | 0.500 | 0.9639 | PASS | PASS | 559.35 | 0 misses (control exec p50 482 us + start max 62 us) |
| 400 kHz | 0.667 | 1.1305 | FAIL | FAIL | 839.35 (`control` PASS; `sensor/comms/health` FAIL) | not run on hardware |
| 500 kHz | 0.833 | 1.2972 | FAIL | FAIL | 1,785.69 (all FAIL) | not run on hardware |

## 4. Phase 2 Results (`apps/phase2/main.c`)

Model: [`tools/rta/tasksets/kestrel_phase2.json`](../tools/rta/tasksets/kestrel_phase2.json)
Uses the **worst-case measured envelope** across `p2_B1.json` (idle), `p2_FF5.json` (83,711-frame UART flood, link exec max `327.94 us` / wall `313.8 us`), and `results/phase2/soak_p2.json` (10,003,440 control periods + 11 forced ESP32-S3 crashes).
Overheads: $O_{\text{job}} = 3,425\text{ cyc}$ (`71.35 us`), $B_{\text{kernel}} = 1,440\text{ cyc}$ (`30.00 us`).
Utilization: $U_{\text{tasks}} = 0.4536$, $U_{\text{ovh}} = 0.1648$, $U_{\text{irq}} = 0.0228$, **$U_{\text{total}} = 0.6412$** (Liu-Layland $0.7348$ PASS; Hyperbolic $1.7755 \le 2.0$ PASS).

| Task | Prio | Crit | $T=D$ (us) | Stack (used/budget) | Envelope $C_{\max}$ (us) | $B_i$ (us) | $I_{hp}$ (us) | $I_{\text{irq}}$ (us) | **RTA $R_i$ (us)** | **HW max resp (us)** | Margin | Verdict |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `control` | 7 | yes | 1,000 | 264 / 1,024 B | 197.52 | 30.00 | 0.00 | 27.50 | **326.38** | 235.04 | 67.4% | PASS |
| `safety` | 6 | yes | 2,000 | 312 / 1,024 B | 56.73 | 30.00 | 268.88 | 27.50 | **454.46** | 294.63 | 77.3% | PASS |
| `sensor` | 5 | yes | 2,000 | 256 / 1,024 B | 55.40 | 30.00 | 396.96 | 36.50 | **590.21** | 360.25 | 70.5% | PASS |
| `link` | 4 | no | 5,000 | 296 / 2,048 B | 327.94 | 30.00 | 523.71 | 36.50 | **989.50** | 666.79 | 80.2% | PASS |
| `comms` | 3 | no | 10,000 | 700 / 2,048 B | 1,101.06 | 30.00 | 1,715.58 | 80.50 | **2,998.50** | 1,700.54 | 70.0% | PASS |
| `health` | 2 | no | 100,000 | 152 / 1,024 B | 2,431.56 | 30.00 | 5,141.33 | 194.50 | **7,868.75** | 4,826.42 | 92.1% | PASS |

- **Priority isolation**: `link` runs at priority 4, strictly below `control` (7), `safety` (6), and `sensor` (5), so `link` contributes **zero** higher-priority interference to any critical task regardless of ESP32-S3 traffic.
- **Phase 2 breakdown factor $\alpha^*$**: **$1.790\times$** for all periodic tasks ($U = 1.000$), **$3.214\times$** for critical tasks (`control`, `safety`, `sensor`). At $2.00\times$ WCET scaling, only `comms` and `health` miss while all three critical tasks and `link` stay schedulable.
- **F12 break-line receive-error storm (`--enable-irq sci1_eri_storm_guarded`)**: Enabling the storm-guarded SCI1 ERI burst (32 errors $\times$ 200 cyc per 20 ms mute window = `+133.3 us` worst-case burst) raises `control` $R$ from `326.38 us` to `459.71 us` (54.0% margin to 1,000 us deadline); all 6 periodic tasks remain **SCHEDULABLE**.

## 5. Priority-Inversion Demonstrator (`apps/inversion/main.c`)

Model: [`tools/rta/tasksets/kestrel_inversion.json`](../tools/rta/tasksets/kestrel_inversion.json)
- Under `KMUTEX_CEILING` (`ceiling = 7`), RTA computes $B_{\text{mutex}, H} = 1,000\text{ us}$ and $R_H = 1,325.42\text{ us}$ (hardware `results/inversion.json`: mean blocking `909 us`, max `943 us`, since `H` sleeps 200 us before attempting the lock and waits only for the remaining ~800 us + overhead of `L`'s 1 ms critical section).
- Under `KMUTEX_PLAIN`, `M` (`5,000 us`) and `comms` (`790 us`) invert `H`, pushing analytical blocking above `6,000 us` (hardware `results/inversion.json`: mean `5,173 us`, max `5,179 us`).

## 6. Explicit Timing Assumptions and Limitations

1. **Clock source**: 48 MHz HOCO (`KESTREL_ICLK_HZ = 48,000,000`, `startup/clock.c`). Factory HOCO accuracy ($\sim\pm 1.0\%$) scales absolute wall-clock intervals uniformly without altering cycle ratios.
2. **Flash wait states and cache**: `MEMWAIT = 1` above 32 MHz with `FCACHEE = 1` (`startup/clock.c`); straight-line kernel code executes at ~3 CPI (`docs/LIMITATIONS.md`). Unexercised cold-cache miss sequences are not statically bounded.
3. **No static binary WCET tool**: Neither aiT nor OTAWA was run on the ELF binary; WCET inputs are hardware-measured maxima (MBET) guarded by explicit scaling margins ($\alpha \in \{1.25, 1.5, 2.0\}$).
4. **IRQ nesting and `PRIMASK`**: `KPRIO_TIMER = 1` preempts `KPRIO_DEVICE = 2`, `KPRIO_STORM = 3`, `KPRIO_SVC = 4`, and `KPRIO_PENDSV = 15`, except during `PRIMASK` critical sections (`kcrit_enter()`). Fault handlers (`KPRIO_FAULT = 0`) preempt all interrupts and are outside normal schedulability.
5. **DMA / AHB bus contention**: DMAC0/1 (SCI9, 460,800 baud) and DMAC2/3 (SCI1, 1 Mbaud) share the RA4M1 AHB matrix (~146 kB/s combined peak byte rate, $< 0.3\%$ bus cycles); bus arbitration stalls are absorbed into measured `wcet_cyc`.
6. **Hardware boundary**: On the UNO R4 WiFi, the ESP32-S3 retains physical RESET, MD, and SWD authority over the RA4M1; RTA covers software timing isolation across the UART mailbox only (`docs/LIMITATIONS.md`).

## 7. Reproducing the Analysis

```bash
# Run RTA regression test suite (16 tests: textbook cases, IPCP, storm, Phase 1/2, sweep verification)
python3 -m unittest discover -s tools/rta -v

# Phase 1 analysis + sensitivity + hardware sweep check
python3 tools/rta/rta_analyze.py \
  --model tools/rta/tasksets/kestrel_phase1.json \
  --sensitivity --storm --verify-sweep results/sweep_kestrel.json \
  --markdown --fail-unschedulable

# Phase 2 flood envelope + F12 break-line storm guard
python3 tools/rta/rta_analyze.py \
  --model tools/rta/tasksets/kestrel_phase2.json \
  --sensitivity --enable-irq sci1_eri_storm_guarded \
  --markdown --fail-unschedulable
```
