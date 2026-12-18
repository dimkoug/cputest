# CPU Degradation Test

A GNOME desktop app (Python + GTK4/libadwaita) that runs verified [stress-ng](https://github.com/ColinIanKing/stress-ng) workloads to detect CPU instability or degradation, for example on Intel 13th/14th-gen Raptor Lake chips.

![CPU Degradation Test after a passing Standard run on an i9-13900K](docs/screenshot.png)

## Features

- **Presets**
  - *Standard*: light load (2 threads, high boost), then full load
  - *Thorough*: thread ladder (1, 2, 4, 8, half, all)
  - *Per-core sweep*: one thread pinned to each physical core in turn, to pinpoint a bad core (P/E cores labelled on hybrid CPUs)
- **Workloads**: mixed CPU math (`--cpu-method all`) or AVX-heavy matrix math
- Every result is checked with `--verify`, so wrong answers count as failures, not just crashes
- Checks the kernel log for machine-check (MCE) and hardware errors after each phase
- Live package/core temperature, clock speed, a progress bar and a chart
- Aborts automatically above a temperature limit (95 °C by default)
- Per-phase pass/fail with ops/s, peak temperature and clock, plus an overall verdict
- Saves a text report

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
- In the per-core sweep, a core whose ops/s falls well behind others of the same type is worth a closer look.
