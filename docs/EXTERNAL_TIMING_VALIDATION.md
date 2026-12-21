# External timing validation

**Status: no external measurement exists.** The tools in `tools/timing_validation/` have only processed synthetic
captures, and the pin marks in the firmware have been compiled but never run. All published timing comes from the
board's own counters. This document is the protocol for the first bench session, planned for January 2027.

## 1. Question

Do the times the kernel records about itself agree with an independent clock? The internal numbers could be wrong
in ways the board cannot see: clock frequency error, a wrong stamp position, or lost records.

## 2. Equipment

- Arduino UNO R4 WiFi and its USB cable.
- Logic analyzer, 4 channels, at least 24 MS/s, inputs that accept **5 V** (the RA4M1 runs at 5 V here).
  Otherwise use a level shifter.
- A frequency reference for the analyzer: a signal generator or a second instrument with a stated accuracy.
- Short ground lead from a board GND pin to the analyzer.

## 3. Pins

Build with `make APP=benchmark VARIANT=_pins EXTRA_CFLAGS=-DKESTREL_TIMING_PINS=1`. Without the define the images
are byte-identical to those without the marks.

| Analyzer channel | RA4M1 pin | Expected header pin | High while |
|---|---|---|---|
| `control_pin` | P104 | D2 | the control job runs: dispatch to job end |
| `release_pin` | P105 | D3 | from the release of control to the end of that timer interrupt |
| `isr_pin` | P106 | D4 | the body of the kernel timer interrupt |
| `miss_pin` | P107 | D5 | from a counted deadline miss to the end of a timer interrupt |

Check the header pins against the board schematic before wiring; they have not been verified on the board. Do not
connect anything to P408, which switches the USB bridge. The marks are written by the kernel, so tasks stay
unprivileged. The release edge comes from inside the interrupt: the time from the ideal release to the interrupt
(`release_lat`) is not visible on the pins and is subtracted from the internal response before comparing.

Pulse width equals execution time only for control. It has the highest priority, so no task preempts it.

## 4. Procedure

1. **Analyzer clock.** Capture the reference for 60 s. Record the error in ppm. Pass: below 100 ppm.
2. **Cost of the marks.** Run `host/experiment.py` for 60 s on the normal and on the `_pins` image, three times
   each, alternating. Pass: control start-latency p50 and p99 differ by at most 1 us.
3. **Wiring.** Capture 1 s. Pass: about 1,000 control and release pulses, 1,200 interrupt pulses (section 2 of
   [SCHEDULABILITY_ANALYSIS.md](SCHEDULABILITY_ANALYSIS.md)), none on `miss_pin`.
4. **Main capture, five times.** Start the log, then the analyzer. The capture must be at least 100 s, so that it
   contains a wrap of the 32-bit counter (89.5 s) and of the 16-bit job number (65.5 s), and must lie inside the
   log:

   ```bash
   python3 host/kestrel_link.py record results/raw/ext1.bin --secs 130 --mark
   ```

   `--mark` changes the control work at irregular times. Without it the execution time is so constant that the
   two recordings cannot be aligned with certainty.
5. **Known miss.** Capture 20 s while `python3 host/experiment.py ext_miss --secs 20 --inject 12:control:1` makes
   one control job run 1 ms too long. Pass: `miss_pin`, the measured response and the internal miss flag report
   the same job, and the tool fails the capture.
6. **Reconcile** each capture:

   ```bash
   python3 tools/timing_validation/validate_timing.py reconcile ext1.csv results/raw/ext1.bin \
     --release-channel release_pin --isr-channel isr_pin --miss-channel miss_pin \
     --sample-rate-hz 24e6 --min-pairs 90000 --fail-on-gate --json-out results/external_1.json
   ```

Total: five captures of at least 90,000 matched jobs. Commit every result, including failures.

## 5. Pass criteria

Fixed before any capture. A quantity that cannot be measured fails its gate. Changing a limit after seeing data
must be reported as such.

| Gate | Limit | Reason |
|---|---|---|
| `aligned_pairs` | at least 90,000 (step 4) | tail statistics |
| `alignment_unique` | best offset twice as good as the next | otherwise the wrong jobs may be compared |
| `unmatched_fraction` | 0.1 % | lost telemetry or lost edges |
| `saturated_records` | 0 | a clipped 16-bit field is not a measurement |
| `sample_period_us` | 0.1 us | each edge is late by up to one sample, 0.042 us at 24 MS/s |
| `clock_drift_ppm` | 15,000 | internal oscillator tolerance of about 1 % plus temperature |
| `systematic_offset_us` | 5 us | the marks sit next to the kernel's own stamps |
| `exec_residual_p99_us` | 1 us | record resolution 0.33 us plus two samples plus mark cost |
| `exec_residual_max_us` | 5 us | one interrupt between stamp and mark |
| `response_residual_p99_us` | 2 us | as above, two marks further apart |
| `period_jitter_p2p_us` | 60 us | recorded start latency spans about 50 us |
| `signal_integrity` | 0 | gaps, overlong pulses, unpaired pulses, runts |
| `missed_deadlines` | 0 | |

The offsets and the drift are reported as results. A drift near 1 % would mean that all published times carry that
scale error.

## 6. How the tool handles bad data

| Problem | Handling |
|---|---|
| Lost pulse | Pulses are numbered by period, so later pairs stay correct; gate fails |
| Lost edge pair | Pulse longer than a period; gate fails |
| Capture starts inside a pulse | First partial pulse ignored |
| Lost job records | Matched by job number, not by position; counted as unmatched |
| Job number wrap | Undone, for gaps below 65,536 jobs |
| Overrun | One skipped release is assumed per overrun flag, so a job longer than two periods shifts the numbering |
| Analyzer time running backwards | File refused |
| Clock error | Deadline and internal durations are scaled by the measured drift |
| No release pin | Response and misses reported as unknown; gate fails |

Formats: Saleae Logic 2 CSV, sigrok/PulseView CSV, Rigol CSV. The parsers follow the documented layouts and have not
seen a file from a real instrument, so expect to adjust them.

```bash
python3 -m unittest discover -s tools/timing_validation     # synthetic captures only
```

## 7. Measurements the schedulability analysis needs

In the same session, in this order of value:

1. Cost of each device interrupt handler, entry to exit. These are the only assumed inputs of the analysis.
2. SCI1 error burst (ESP32-S3 at a wrong baud rate) and a held break on the host UART while recording response
   times. The analysis cannot vouch for control in either case.
3. If the empty timer interrupt is fixed: the full latency comparison again, since the published numbers would no
   longer describe the kernel.
