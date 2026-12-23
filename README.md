# CPU Degradation Test

A GNOME desktop app (Python + GTK4/libadwaita) that runs verified [stress-ng](https://github.com/ColinIanKing/stress-ng) workloads to detect CPU instability or degradation, for example on Intel 13th/14th-gen Raptor Lake chips.

![CPU Degradation Test after a passing Standard run with variable load on an i9-13900K](docs/screenshot.png)

## Features

- **Presets**
  - *Standard*: light load (2 threads, high boost), then full load
  - *Thorough*: thread ladder (1, 2, 4, 8, half, all)
  - *Per-core sweep*: one thread pinned to each physical core in turn, to pinpoint a bad core (P/E cores labelled on hybrid CPUs). Set *Rounds* to cycle through the cores several times, like OCCT's core cycling. Set *Threads per core* to 2 to also load each P-core's second (Hyper-Threading) thread.
- **Workloads**: mixed CPU math, AVX-heavy matrix math, vector floating point, 3D matrix (cache + memory), memory (70% of free RAM), or CPU + memory combined
- **Data set** (matrix workloads): small (in cache), medium (fills L3) or large (spills to RAM), as in OCCT
- **Load**: *Steady*, or *Variable*, which pauses and resumes the load in random 0.2–4 s bursts to stress the voltage regulation with load transients (needs `setsid`)
- Every result is checked with `--verify`, so wrong answers count as failures, not just crashes
- **Stop at first error** (on by default): skips the remaining phases once one fails
- Checks the kernel log for machine-check (MCE) and hardware errors after each phase
- Counts thermal throttling events per phase
- **Clock limits** (no admin needed): max clock per core type with the TVB (favoured) cores, PL1/PL2/PL4 power limits and TjMax. In a sweep, favoured cores show whether they reached their TVB clock.
- **Live limits and voltage** (Intel, optional): click *Enable* in the System panel and enter your password. A small read-only helper (`cpu_limits_helper.py`, started with `pkexec`) reads CPU registers to show core voltage (VID), the turbo ratio limits per active-core count, and what is limiting the clock right now (thermal, PL1/PL2, current, max turbo, etc.). Each phase records its peak voltage and how many seconds each limit was active; both go into the CSV too. The helper only reads, and exits when the app closes.
- **Per-core temperature heatmap**: one row per physical core over time (Intel `coretemp`), with the core under test highlighted during a sweep. Each sweep result also shows that core's own peak temperature.
- Live package/core temperature, clock speed, a progress bar and a chart. Package power is shown when the RAPL energy counter is readable (usually root-only).
- Aborts automatically above a temperature limit (95 °C by default)
- Per-phase pass/fail with ops/s, peak temperature, clock and power, plus an overall verdict
- **Slow core detection**: in a per-core sweep, a core more than 10% slower than the median of its type (P or E) is flagged
- **Run history**: each complete steady-load run's ops/s is saved to `~/.local/share/cpu-degradation-test/history.json`. The next identical run (same CPU, preset, workload, data set, load and duration) shows the change per phase and overall, so you can track degradation over time.
- Saves a text report, and exports the sensor log as CSV (including per-core temperatures)

## Requirements

```bash
sudo apt install stress-ng python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
```

GTK 4.10+ and libadwaita 1.4+. Your user must be able to read the kernel journal (`journalctl -k`), for example as a member of the `adm` or `systemd-journal` group.

## Run

```bash
python3 cpu_degradation_test.py
```

To add it to your app menu, edit the `Exec=` path in `local.CpuDegradationTest.desktop` and copy the file to `~/.local/share/applications/`.

## Reading the results

- **PASSED**: no verification errors or machine-check errors. A pass is a good sign, not proof: for confidence, run longer tests (overnight).
- **FAILED**: the CPU computed wrong results or logged machine-check errors, a sign of instability or degradation. Check the BIOS settings (Intel default profile, latest microcode) and retest. If it still fails, consider an RMA.
- **Too hot**: the run was aborted at the temperature limit. That points to cooling, not degradation.
- **Slow** (per-core sweep): the core passed, but ran well behind others of the same type. Small differences are normal (favoured cores boost higher); a big or growing gap is worth a closer look.
- **vs last run**: a performance drop of more than about 5% in an identical test can mean degradation, but also a BIOS, microcode, cooling or background-load change. Close other apps before comparing.
