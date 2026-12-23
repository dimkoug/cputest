#!/usr/bin/env python3
"""CPU Degradation Test — a GTK4/libadwaita front end for stress-ng.

Runs verified stress-ng workloads in phases (light load, thread ladder, or a
per-core sweep), watches temperatures and clocks, checks the kernel log for
machine-check errors, and gives a pass/fail verdict.
"""
import csv
import glob
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

APP_ID = "local.CpuDegradationTest"
STRESS_NG = shutil.which("stress-ng")
SETSID = shutil.which("setsid")
HISTORY_FILE = os.path.join(GLib.get_user_data_dir(), "cpu-degradation-test", "history.json")
SLOW_CORE = 0.90  # flag a core below 90% of the median of its kind
PKEXEC = shutil.which("pkexec")
LIMITS_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cpu_limits_helper.py")
# MSR_CORE_PERF_LIMIT_REASONS (0x64F) status bits: what is holding the clock back
LIMIT_REASONS = {
    0: "PROCHOT", 1: "Thermal", 4: "Residency", 5: "Thermal average", 6: "VR thermal",
    7: "VR current", 8: "Electrical", 9: "Core power", 10: "PL1", 11: "PL2",
    12: "Max turbo (TRL)", 13: "Turbo transition",
}

KERNEL_FAIL = re.compile(r"mce:|machine check|hardware error", re.I)
KERNEL_WARN = re.compile(r"segfault|general protection|traps:|invalid opcode|throttl", re.I)
RE_FAILED = re.compile(r"\bfailed: (\d+)")
RE_FAIL_LINE = re.compile(r"stress-ng: fail:")
RE_METRIC = re.compile(
    r"metrc:\s+\[\d+\]\s+([\w-]+)\s+(\d+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)"
)

PRESETS = [
    ("Standard: light + full load", 10),
    ("Thorough: thread ladder", 10),
    ("Per-core sweep: find a bad core", 1),
]
WORKLOADS = [
    ("Mixed CPU math (all methods)", "cpu"),
    ("Matrix math (AVX-heavy)", "matrix"),
    ("Vector floating point (SSE/AVX)", "vecfp"),
    ("3D matrix math (cache + memory)", "matrix-3d"),
    ("Memory (RAM, 70% of free)", "vm"),
    ("CPU + memory combined", "combined"),
]
# OCCT-style data set: small stays in cache, large spills to RAM
DATASETS = [
    ("Small (in cache)", 128, 32),
    ("Medium (fills L3)", 512, 64),
    ("Large (spills to RAM)", 1024, 128),
]
LOAD_MODES = [
    ("Steady", "steady"),
    ("Variable (load transients)", "variable"),
]


# ---------------------------------------------------------------- system info
def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def cpuinfo_field(name):
    for line in read("/proc/cpuinfo").splitlines():
        if line.startswith(name):
            return line.split(":", 1)[1].strip()
    return "unknown"


def parse_cpulist(text):
    out = set()
    for part in text.strip().split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return out


def cpu_num(path):
    return int(re.search(r"(\d+)$", path).group(1))


@dataclass
class Core:
    cpu: int          # first logical CPU of the core
    kind: str         # P-core, E-core or core
    core_id: int      # topology core_id, matches coretemp's "Core N"
    cpus: list        # all logical CPUs (hardware threads) of the core
    num: int = 0      # number within its kind: P-cores 0..n, E-cores 0..m
    max_mhz: int = 0  # highest clock this core may reach (TVB included)

    @property
    def letter(self):
        return {"P-core": "P", "E-core": "E"}.get(self.kind, "C")

    @property
    def short(self):
        return f"{self.letter}{self.num}"

    @property
    def name(self):
        return f"{self.kind} {self.num}" if self.kind != "core" else f"Core {self.num}"


def physical_cores():
    """One Core per physical core, in logical-CPU order."""
    p_cores = parse_cpulist(read("/sys/devices/cpu_core/cpus"))
    e_cores = parse_cpulist(read("/sys/devices/cpu_atom/cpus"))
    seen, cores = set(), []
    for d in sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*"), key=cpu_num):
        siblings = read(f"{d}/topology/thread_siblings_list")
        if not siblings or siblings in seen:
            continue
        seen.add(siblings)
        cpu = cpu_num(d)
        kind = "P-core" if cpu in p_cores else "E-core" if cpu in e_cores else "core"
        core_id = int(read(f"{d}/topology/core_id", "-1") or -1)
        num = sum(1 for c in cores if c.kind == kind)
        max_mhz = int(read(f"{d}/cpufreq/cpuinfo_max_freq", "0") or 0) // 1000
        cores.append(Core(cpu, kind, core_id, sorted(parse_cpulist(siblings)), num, max_mhz))
    return cores


def favoured_cores(cores):
    """{cpu: (max MHz, base MHz)} for cores allowed a higher clock than others of their kind."""
    out = {}
    for kind in {c.kind for c in cores}:
        same = [c for c in cores if c.kind == kind and c.max_mhz]
        if not same:
            continue
        base = min(c.max_mhz for c in same)
        for c in same:
            if c.max_mhz > base:
                out[c.cpu] = (c.max_mhz, base)
    return out


def turbo_summary(cores):
    parts = []
    fav = favoured_cores(cores)
    for kind in ("P-core", "E-core", "core"):
        same = [c for c in cores if c.kind == kind and c.max_mhz]
        if not same:
            continue
        base = min(c.max_mhz for c in same)
        label = {"P-core": "P-cores", "E-core": "E-cores"}.get(kind, "Cores")
        parts.append(f"{label} {base / 1000:.1f} GHz")
        top = [c for c in same if c.cpu in fav]
        if top:
            names = ", ".join(c.short for c in top)
            parts.append(f"{names} up to {top[0].max_mhz / 1000:.1f} GHz (TVB, while cool)")
    return " · ".join(parts) or "unknown"


def power_limits():
    base = "/sys/class/powercap/intel-rapl:0"
    if not os.path.isdir(base):
        base = "/sys/class/powercap/amd-rapl:0"
    names = {"long_term": "PL1", "short_term": "PL2", "peak_power": "PL4"}
    parts = []
    for i in range(3):
        name = names.get(read(f"{base}/constraint_{i}_name"))
        watts = read(f"{base}/constraint_{i}_power_limit_uw")
        if not name or not watts.isdigit():
            continue
        text = f"{name} {int(watts) / 1e6:.0f} W"
        tau = read(f"{base}/constraint_{i}_time_window_us")
        if name == "PL1" and tau.isdigit() and int(tau) >= 1e6:
            text += f" ({int(tau) / 1e6:.0f} s)"
        parts.append(text)
    return " · ".join(parts) or "unknown"


def tjmax():
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        if read(f"{d}/name") == "coretemp":
            crit = read(f"{d}/temp1_crit")
            if crit.isdigit():
                return f"{int(crit) / 1000:.0f} °C"
    return "unknown"


def decode_trl(ratios, counts):
    """Turbo ratio limit MSRs -> 'n active: X GHz' groups."""
    if not ratios:
        return ""
    groups, prev = [], 0  # [first core count, last core count, ratio]
    for i in range(8):
        r = (ratios >> (8 * i)) & 0xFF
        c = (counts >> (8 * i)) & 0xFF if counts else i + 1
        if not r or not c or c <= prev:
            break
        if groups and groups[-1][2] == r:
            groups[-1][1] = c  # same clock as the previous group: merge
        else:
            groups.append([prev + 1, c, r])
        prev = c
    return " · ".join(f"{a}–{b} active: {r / 10:.1f} GHz" if b > a else
                      f"{a} active: {r / 10:.1f} GHz" for a, b, r in groups)


def decode_ratios(value):
    """Distinct non-zero ratio bytes, low byte first, in GHz."""
    out = []
    for i in range(8):
        r = ((value or 0) >> (8 * i)) & 0xFF
        if not r:
            break
        if not out or out[-1] != r / 10:
            out.append(r / 10)
    return out


def reason_names(bits):
    return [name for bit, name in LIMIT_REASONS.items() if bits >> bit & 1] + \
        [f"bit {b}" for b in range(16) if bits >> b & 1 and b not in LIMIT_REASONS]


class Sensors:
    def __init__(self):
        self.pkg_files, self.core_files = [], []
        self.core_temp_files = {}  # core_id -> temp input (Intel coretemp)
        for d in glob.glob("/sys/class/hwmon/hwmon*"):
            name = read(f"{d}/name")
            if name not in ("coretemp", "k10temp", "zenpower"):
                continue
            for lab in glob.glob(f"{d}/temp*_label"):
                label = read(lab)
                inp = lab.replace("_label", "_input")
                if label.startswith(("Package", "Tctl", "Tdie")):
                    self.pkg_files.append(inp)
                elif label.startswith(("Core", "Tccd")):
                    self.core_files.append(inp)
                    if name == "coretemp" and (m := re.fullmatch(r"Core (\d+)", label)):
                        self.core_temp_files[int(m.group(1))] = inp
        self.freq_files = glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")
        hw_max = [int(read(f, "0")) for f in
                  glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq")]
        self.max_mhz = max(hw_max, default=0) / 1000 or 6000
        self.throttle_files = glob.glob(
            "/sys/devices/system/cpu/cpu[0-9]*/thermal_throttle/core_throttle_total_time_ms")
        self.throttle_files += glob.glob(
            "/sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_total_time_ms")
        # RAPL package energy; usually root-only, so power is shown only when readable
        self.energy_file = None
        for f in ("/sys/class/powercap/intel-rapl:0/energy_uj",
                  "/sys/class/powercap/amd-rapl:0/energy_uj"):
            if read(f).isdigit():
                self.energy_file = f
                break
        self.energy_max = int(read(os.path.join(os.path.dirname(self.energy_file or "/"),
                                                "max_energy_range_uj"), "0") or 0)
        self._last_energy = None

    @staticmethod
    def _max(files, scale):
        vals = []
        for f in files:
            try:
                vals.append(int(read(f)) / scale)
            except ValueError:
                pass
        return max(vals) if vals else None

    def sample(self):
        pkg = self._max(self.pkg_files, 1000)
        core = self._max(self.core_files, 1000)
        return (pkg if pkg is not None else core), core, self._max(self.freq_files, 1000)

    def core_temps(self):
        """{core_id: °C} for every core with its own sensor."""
        out = {}
        for cid, f in self.core_temp_files.items():
            try:
                out[cid] = int(read(f)) / 1000
            except ValueError:
                pass
        return out

    def power(self):
        """Package watts since the last call, or None."""
        if not self.energy_file:
            return None
        try:
            e, t = int(read(self.energy_file)), time.monotonic()
        except ValueError:
            return None
        last, self._last_energy = self._last_energy, (e, t)
        if last is None or t <= last[1]:
            return None
        de = e - last[0]
        if de < 0:
            de += self.energy_max
        return de / 1e6 / (t - last[1])

    def throttle(self):
        """(events, total ms) of thermal throttling so far, summed over CPUs."""
        count = ms = 0
        for f in self.throttle_files:
            ms += int(read(f, "0") or 0)
            count += int(read(f.replace("total_time_ms", "count"), "0") or 0)
        return count, ms

    @staticmethod
    def cpu_mhz(cpu):
        try:
            return int(read(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_cur_freq")) / 1000
        except ValueError:
            return None


# ---------------------------------------------------------------- test model
@dataclass
class Phase:
    name: str
    threads: int
    taskset: int | None = None  # first pinned CPU (for its clock)
    cpus: list | None = None     # all pinned CPUs
    status: str = "pending"  # pending running passed failed stopped overheat error
    failures: int = 0
    fail_lines: list = field(default_factory=list)
    kernel_fail: list = field(default_factory=list)
    kernel_warn: list = field(default_factory=list)
    ops_per_sec: float | None = None
    peak_temp: float | None = None
    peak_mhz: float | None = None
    peak_watts: float | None = None
    peak_core_temp: float | None = None
    peak_vid: float | None = None
    limit_secs: dict = field(default_factory=dict)
    tvb_mhz: int | None = None  # favoured core: the TVB clock it may reach
    core_id: int | None = None
    core: int | None = None
    kind: str = ""
    throttle_start: tuple = (0, 0)
    throttle_events: int = 0
    throttle_ms: int = 0
    slow_pct: float | None = None
    delta_pct: float | None = None
    exit_code: int | None = None
    started: float = 0.0
    ended: float = 0.0
    row: Adw.ActionRow | None = None
    badge: Gtk.Label | None = None

    @property
    def subtitle(self):
        if self.status in ("pending", "running"):
            cpus = ",".join(map(str, self.cpus or []))
            where = f" · pinned to CPU {cpus}" if self.cpus else ""
            return f"{self.threads} thread{'s' if self.threads != 1 else ''}{where}"
        bits = []
        if self.ops_per_sec is not None:
            bits.append(f"{self.ops_per_sec:,.0f} ops/s")
        if self.peak_temp is not None:
            bits.append(f"peak {self.peak_temp:.0f}°C")
        if self.peak_core_temp is not None:
            bits.append(f"this core {self.peak_core_temp:.0f}°C")
        if self.peak_mhz is not None:
            bits.append(f"{self.peak_mhz / 1000:.2f} GHz")
            if self.tvb_mhz:
                reached = self.peak_mhz >= self.tvb_mhz - 60
                bits.append("TVB reached" if reached else "TVB not reached")
        if self.peak_vid is not None:
            bits.append(f"{self.peak_vid:.3f} V")
        if self.limit_secs:
            top = sorted(self.limit_secs.items(), key=lambda kv: -kv[1])[:3]
            bits.append("limited by " + ", ".join(f"{k} {v} s" for k, v in top))
        if self.peak_watts is not None:
            bits.append(f"{self.peak_watts:.0f} W")
        if self.throttle_events:
            bits.append(f"throttled {self.throttle_events}× ({self.throttle_ms / 1000:.1f} s)")
        if self.slow_pct is not None:
            bits.append(f"{self.slow_pct:.0f}% slower than other {self.kind}s")
        if self.delta_pct is not None:
            bits.append(f"{self.delta_pct:+.1f}% vs last run")
        if self.failures or self.fail_lines:
            bits.append(f"{max(self.failures, len(self.fail_lines))} verify errors")
        if self.kernel_fail:
            bits.append(f"{len(self.kernel_fail)} machine-check errors")
        elif self.kernel_warn:
            bits.append(f"{len(self.kernel_warn)} kernel warnings")
        return " · ".join(bits) or self.status


STATUS_STYLE = {
    "pending": ("Pending", "dim-label"),
    "running": ("Running…", "accent"),
    "passed": ("Passed", "success"),
    "failed": ("FAILED", "error"),
    "stopped": ("Stopped", "dim-label"),
    "overheat": ("Too hot", "warning"),
    "error": ("Error", "warning"),
    "slow": ("Slow", "warning"),
}


def fmt_dur(seconds):
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


# ---------------------------------------------------------------- window
class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="CPU Degradation Test",
                         default_width=1250, default_height=820)
        self.sensors = Sensors()
        self.cores = physical_cores()
        self.phases: list[Phase] = []
        # cores with their own temperature sensor, for the heatmap: (index, Core)
        self.heat_cores = [(i, c) for i, c in enumerate(self.cores)
                           if c.core_id in self.sensors.core_temp_files]
        self.samples = []  # (t, pkg, core, mhz, watts, phase index, [per-core °C])
        self.proc = None
        self.pgid = None
        self.var_timer = 0
        self.paused = False
        self.comparison = None
        self.limits_proc = None
        self.limits_info = None
        self.limits_now = None   # latest helper sample
        self.trl_rows = []
        self.fav = favoured_cores(self.cores)
        self.running = False
        self.stop_reason = None
        self.run_start = 0.0
        self.total_seconds = 1
        self.phase_seconds = 60
        self.idx = -1
        self.hot_count = 0
        self.verdict_text = ""

        self.toasts = Adw.ToastOverlay()
        view = Adw.ToolbarView()
        view.add_top_bar(self._build_header())
        self.banner = Adw.Banner(
            title="stress-ng is not installed. Run: sudo apt install stress-ng",
            revealed=STRESS_NG is None)
        view.add_top_bar(self.banner)
        view.set_content(self._build_body())
        self.toasts.set_child(view)
        self.set_content(self.toasts)

        self._on_plan_changed()
        self._tick()
        GLib.timeout_add_seconds(1, self._tick)
        self.connect("close-request", self._on_close)

    # ---- layout
    def _build_header(self):
        header = Adw.HeaderBar()
        self.start_btn = Gtk.Button(label="Start test", css_classes=["suggested-action"])
        self.start_btn.set_sensitive(STRESS_NG is not None)
        self.start_btn.connect("clicked", self._on_start_clicked)
        header.pack_start(self.start_btn)
        self.save_btn = Gtk.Button(icon_name="document-save-symbolic",
                                   tooltip_text="Save report", sensitive=False)
        self.save_btn.connect("clicked", self._on_save_clicked)
        header.pack_end(self.save_btn)
        self.csv_btn = Gtk.Button(icon_name="x-office-spreadsheet-symbolic",
                                  tooltip_text="Export sensor log (CSV)", sensitive=False)
        self.csv_btn.connect("clicked", self._on_csv_clicked)
        header.pack_end(self.csv_btn)
        return header

    def _build_body(self):
        body = Gtk.Box(spacing=18, margin_top=12, margin_bottom=12,
                       margin_start=12, margin_end=12)
        body.append(self._build_sidebar())
        body.append(self._build_live())
        return body

    def _build_sidebar(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        sysgrp = Adw.PreferencesGroup(title="System")
        bios = f"{read('/sys/class/dmi/id/bios_version', '?')} ({read('/sys/class/dmi/id/bios_date', '?')})"
        n_p = sum(1 for c in self.cores if c.kind == "P-core")
        n_e = sum(1 for c in self.cores if c.kind == "E-core")
        topo = f"{len(self.cores)} cores / {os.cpu_count()} threads"
        if n_p and n_e:
            topo += f" ({n_p}P + {n_e}E)"
        for title, value in [
            ("Processor", cpuinfo_field("model name")),
            ("Topology", topo),
            ("Microcode", cpuinfo_field("microcode")),
            ("BIOS", bios),
            ("Governor", read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor", "?")),
            ("Max clocks", turbo_summary(self.cores)),
            ("Power limits", power_limits()),
            ("TjMax", tjmax()),
        ]:
            row = Adw.ActionRow(title=title, subtitle=value, subtitle_selectable=True)
            row.add_css_class("property")
            sysgrp.add(row)
        self.sysgrp = sysgrp
        self.limits_row = Adw.ActionRow(title="Live limits and voltage")
        self.limits_btn = Gtk.Button(label="Enable", valign=Gtk.Align.CENTER)
        self.limits_btn.connect("clicked", self._on_limits_clicked)
        self.limits_row.add_suffix(self.limits_btn)
        intel = os.path.isdir("/sys/devices/system/cpu/cpu0/thermal_throttle")
        if PKEXEC and os.path.exists(LIMITS_HELPER) and intel:
            self.limits_row.set_subtitle(self.LIMITS_HINT)
        else:
            self.limits_btn.set_sensitive(False)
            self.limits_row.set_subtitle("Needs an Intel CPU and pkexec (polkit)")
        sysgrp.add(self.limits_row)
        box.append(sysgrp)

        plan = Adw.PreferencesGroup(title="Test plan")
        self.preset_row = Adw.ComboRow(title="Preset",
                                       model=Gtk.StringList.new([p[0] for p in PRESETS]))
        self.preset_row.connect("notify::selected", self._on_preset_changed)
        plan.add(self.preset_row)
        self.workload_row = Adw.ComboRow(title="Workload",
                                         model=Gtk.StringList.new([w[0] for w in WORKLOADS]))
        self.workload_row.connect("notify::selected", self._on_plan_changed)
        plan.add(self.workload_row)
        self.dataset_row = Adw.ComboRow(title="Data set",
                                        model=Gtk.StringList.new([d[0] for d in DATASETS]))
        self.dataset_row.set_selected(1)
        plan.add(self.dataset_row)
        self.load_row = Adw.ComboRow(title="Load",
                                     model=Gtk.StringList.new([m[0] for m in LOAD_MODES]))
        self.load_row.connect("notify::selected", self._on_plan_changed)
        self.load_row.set_sensitive(SETSID is not None)
        plan.add(self.load_row)
        self.minutes_row = Adw.SpinRow.new_with_range(0.5, 240, 0.5)
        self.minutes_row.set_digits(1)
        self.minutes_row.set_title("Minutes per phase")
        self.minutes_row.set_value(PRESETS[0][1])
        self.minutes_row.connect("notify::value", self._on_plan_changed)
        plan.add(self.minutes_row)
        self.rounds_row = Adw.SpinRow.new_with_range(1, 50, 1)
        self.rounds_row.set_title("Rounds")
        self.rounds_row.set_subtitle("Cycle through all cores this many times")
        self.rounds_row.connect("notify::value", self._on_plan_changed)
        plan.add(self.rounds_row)
        self.max_smt = max((len(c.cpus) for c in self.cores), default=1)
        self.tpc_row = Adw.SpinRow.new_with_range(1, max(1, self.max_smt), 1)
        self.tpc_row.set_title("Threads per core")
        self.tpc_row.set_subtitle("2 also loads each P-core's Hyper-Thread; E-cores have 1"
                                  if self.max_smt > 1 else "This CPU has 1 thread per core")
        self.tpc_row.connect("notify::value", self._on_plan_changed)
        plan.add(self.tpc_row)
        self.limit_row = Adw.SpinRow.new_with_range(70, 105, 1)
        self.limit_row.set_title("Abort above (°C)")
        self.limit_row.set_subtitle("Stops the test if the package stays this hot for 3 s")
        self.limit_row.set_value(95)
        plan.add(self.limit_row)
        self.stop_err_row = Adw.SwitchRow(title="Stop at first error",
                                          subtitle="Skip the remaining phases once one fails",
                                          active=True)
        plan.add(self.stop_err_row)
        self.kernel_row = Adw.SwitchRow(title="Check kernel log",
                                        subtitle="Look for machine-check (MCE) errors",
                                        active=True)
        plan.add(self.kernel_row)
        box.append(plan)

        res = Adw.PreferencesGroup(title="Results")
        self.verdict = Gtk.Label(label="No test run yet", wrap=True, xalign=0,
                                 css_classes=["title-4", "dim-label"], margin_bottom=8)
        res.add(self.verdict)
        self.results = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                   css_classes=["boxed-list"])
        res.add(self.results)
        box.append(res)

        scroller = Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      propagate_natural_width=True)
        scroller.set_size_request(400, -1)
        return scroller

    def _tile(self, caption):
        value = Gtk.Label(label="–", css_classes=["title-1", "numeric"], xalign=0)
        tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True,
                       css_classes=["card"])
        for m in ("top", "bottom", "start", "end"):
            getattr(tile, f"set_margin_{m}")(0)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                        margin_top=10, margin_bottom=10, margin_start=14, margin_end=14)
        inner.append(Gtk.Label(label=caption, css_classes=["caption", "dim-label"], xalign=0))
        inner.append(value)
        tile.append(inner)
        return tile, value

    def _build_live(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, hexpand=True)
        tiles = Gtk.Box(spacing=12, homogeneous=True)
        t1, self.v_pkg = self._tile("Package temperature")
        t2, self.v_core = self._tile("Hottest core")
        t3, self.v_mhz = self._tile("Fastest core clock")
        t4, self.v_time = self._tile("Elapsed / remaining")
        for t in (t1, t2, t3):
            tiles.append(t)
        if self.sensors.energy_file:
            t5, self.v_watts = self._tile("Package power")
            tiles.append(t5)
        else:
            self.v_watts = None
        self.vid_tile, self.v_vid = self._tile("Core voltage (VID)")
        self.vid_tile.set_visible(False)
        tiles.append(self.vid_tile)
        tiles.append(t4)
        box.append(tiles)

        self.progress = Gtk.ProgressBar(show_text=True, text="Idle")
        box.append(self.progress)
        self.limit_label = Gtk.Label(xalign=0, visible=False, css_classes=["caption"])
        box.append(self.limit_label)

        self.chart = Gtk.DrawingArea(vexpand=True, content_height=200 if self.heat_cores else 260)
        self.chart.set_draw_func(self._draw_chart)
        frame = Gtk.Frame(child=self.chart)
        box.append(frame)

        self.heat = None
        if self.heat_cores:
            self.heat = Gtk.DrawingArea(content_height=len(self.heat_cores) * 9 + 34)
            self.heat.set_draw_func(self._draw_heat)
            box.append(Gtk.Frame(child=self.heat))

        self.log = Gtk.TextView(editable=False, monospace=True, cursor_visible=False,
                                wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                top_margin=6, bottom_margin=6, left_margin=8, right_margin=8)
        self.log_end = self.log.get_buffer().create_mark(
            None, self.log.get_buffer().get_end_iter(), False)
        log_scroll = Gtk.ScrolledWindow(child=self.log,
                                        min_content_height=140 if self.heat_cores else 190)
        box.append(Gtk.Frame(child=log_scroll))
        return box

    # ---- plan
    def _on_preset_changed(self, *_):
        idx = self.preset_row.get_selected()
        self.minutes_row.set_value(PRESETS[idx][1])
        self._on_plan_changed()

    def _build_phases(self):
        preset = self.preset_row.get_selected()
        n = os.cpu_count() or 1
        if preset == 0:
            return [Phase("Light load, high boost", min(2, n)), Phase("Full load", n)]
        if preset == 1:
            ladder = sorted({t for t in (1, 2, 4, 8, n // 2, n) if 1 <= t <= n})
            return [Phase(f"{t} thread{'s' if t > 1 else ''}", t) for t in ladder]
        rounds = int(self.rounds_row.get_value())
        tpc = int(self.tpc_row.get_value())
        phases = []
        for r in range(1, rounds + 1):
            for i, c in enumerate(self.cores):
                cpus = c.cpus[:tpc]
                extra = f" ({len(cpus)} threads)" if len(cpus) > 1 else ""
                name = (f"Round {r} · " if rounds > 1 else "") + f"{c.name}{extra}"
                phases.append(Phase(name, len(cpus), taskset=c.cpu, cpus=cpus,
                                    core=i, kind=c.kind, core_id=c.core_id,
                                    tvb_mhz=self.fav.get(c.cpu, (None,))[0]))
        return phases

    def _phase_seconds(self):
        return max(1, round(self.minutes_row.get_value() * 60))

    def _on_plan_changed(self, *_):
        if self.running:
            return
        sweep = self.preset_row.get_selected() == 2
        self.minutes_row.set_title("Minutes per core" if sweep else "Minutes per phase")
        self.rounds_row.set_visible(sweep)
        self.tpc_row.set_visible(sweep)
        workload = WORKLOADS[self.workload_row.get_selected()][1]
        self.dataset_row.set_sensitive(workload in ("matrix", "matrix-3d"))
        if LOAD_MODES[self.load_row.get_selected()][1] == "variable":
            self.load_row.set_subtitle("Bursts of full load and idle, every 0.2–4 s")
        else:
            self.load_row.set_subtitle("" if SETSID else "Variable load needs setsid (util-linux)")
        n = len(self._build_phases())
        total = n * self._phase_seconds()
        self.minutes_row.set_subtitle(f"{n} phases · {fmt_dur(total)} total")

    def _set_controls(self, running):
        for w in (self.preset_row, self.workload_row, self.minutes_row, self.rounds_row,
                  self.tpc_row, self.limit_row, self.stop_err_row, self.kernel_row):
            w.set_sensitive(not running)
        self.load_row.set_sensitive(not running and SETSID is not None)
        workload = WORKLOADS[self.workload_row.get_selected()][1]
        self.dataset_row.set_sensitive(not running and workload in ("matrix", "matrix-3d"))
        if running:
            self.start_btn.set_label("Stop")
            self.start_btn.remove_css_class("suggested-action")
            self.start_btn.add_css_class("destructive-action")
        else:
            self.start_btn.set_label("Start test")
            self.start_btn.remove_css_class("destructive-action")
            self.start_btn.add_css_class("suggested-action")
        self.save_btn.set_sensitive(not running and bool(self.phases))
        self.csv_btn.set_sensitive(not running and bool(self.samples))

    # ---- run control
    def _on_start_clicked(self, _btn):
        if self.running:
            self._stop("user")
        else:
            self._start()

    def _start(self):
        self.phases = self._build_phases()
        self.phase_seconds = self._phase_seconds()
        self.total_seconds = self.phase_seconds * len(self.phases)
        self.workload = WORKLOADS[self.workload_row.get_selected()][1]
        self.dataset = DATASETS[self.dataset_row.get_selected()]
        self.load_mode = LOAD_MODES[self.load_row.get_selected()][1] if SETSID else "steady"
        self.comparison = None
        self.sensors.power()  # prime the energy counter
        self.samples.clear()
        self.results.remove_all()
        for p in self.phases:
            p.badge = Gtk.Label(valign=Gtk.Align.CENTER)
            p.row = Adw.ActionRow(title=p.name)
            p.row.add_suffix(p.badge)
            self.results.append(p.row)
            self._update_row(p)
        self.log.get_buffer().set_text("")
        self._set_verdict("Test running…", "accent")
        self.stop_reason = None
        self.hot_count = 0
        self.running = True
        self.run_start = time.time()
        self.idx = -1
        self._set_controls(True)
        self._next_phase()

    def _stop(self, reason):
        if not self.running:
            return
        self.stop_reason = reason
        if self.proc is not None:
            self._cancel_variable()
            self.proc.send_signal(signal.SIGINT)

    def _command(self, phase):
        n = str(phase.threads)
        _, msize, m3size = self.dataset
        args = {
            "cpu": ["--cpu", n, "--cpu-method", "all"],
            "matrix": ["--matrix", n, "--matrix-method", "all", "--matrix-size", str(msize)],
            "vecfp": ["--vecfp", n],
            "matrix-3d": ["--matrix-3d", n, "--matrix-3d-method", "all",
                          "--matrix-3d-size", str(m3size)],
            "vm": ["--vm", n, "--vm-bytes", "70%", "--vm-method", "all"],
            "combined": ["--cpu", n, "--cpu-method", "all",
                         "--vm", str(max(1, phase.threads // 2)), "--vm-bytes", "50%",
                         "--vm-method", "all"],
        }[self.workload]
        cmd = [STRESS_NG, *args, "--verify", "--metrics-brief", "-t", f"{self.phase_seconds}s"]
        if phase.cpus:
            cmd += ["--taskset", ",".join(map(str, phase.cpus))]
        if self.load_mode == "variable":
            # own process group, so the whole stress-ng tree can be paused and resumed
            cmd = [SETSID, *cmd]
        return cmd

    # ---- variable load: pause/resume the stress-ng group to create load transients
    def _schedule_variable(self):
        delay = random.uniform(0.2, 1.5) if self.paused else random.uniform(1.0, 4.0)
        self.var_timer = GLib.timeout_add(int(delay * 1000), self._toggle_variable)

    def _toggle_variable(self):
        self.var_timer = 0
        if self.pgid is None:
            return GLib.SOURCE_REMOVE
        self.paused = not self.paused
        try:
            os.killpg(self.pgid, signal.SIGSTOP if self.paused else signal.SIGCONT)
        except OSError:
            return GLib.SOURCE_REMOVE
        self._schedule_variable()
        return GLib.SOURCE_REMOVE

    def _cancel_variable(self):
        if self.var_timer:
            GLib.source_remove(self.var_timer)
            self.var_timer = 0
        if self.pgid is not None and self.paused:
            try:
                os.killpg(self.pgid, signal.SIGCONT)
            except OSError:
                pass
        self.paused = False

    def _next_phase(self):
        self.idx += 1
        if self.stop_reason or self.idx >= len(self.phases):
            self._finish()
            return
        phase = self.phases[self.idx]
        phase.status = "running"
        phase.started = time.time()
        phase.throttle_start = self.sensors.throttle()
        self._update_row(phase)
        cmd = self._command(phase)
        shown = cmd[2:] if cmd[0] == SETSID else cmd[1:]
        self._log(f"\n=== Phase {self.idx + 1}/{len(self.phases)}: {phase.name} ===\n$ "
                  + " ".join(shown) + "\n")
        try:
            self.proc = Gio.Subprocess.new(
                cmd, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)
        except GLib.Error as e:
            self._log(f"Could not start stress-ng: {e.message}\n")
            phase.status = "error"
            self._update_row(phase)
            self.stop_reason = "error"
            self._finish()
            return
        if self.load_mode == "variable":
            self.pgid = int(self.proc.get_identifier())
            self.paused = False
            self._schedule_variable()
        state = {"eof": False, "exited": False, "buf": b""}
        stream = self.proc.get_stdout_pipe()
        stream.read_bytes_async(65536, GLib.PRIORITY_DEFAULT, None, self._on_chunk, phase, state)
        self.proc.wait_async(None, self._on_exit, phase, state)

    def _on_chunk(self, stream, res, phase, state):
        try:
            data = stream.read_bytes_finish(res).get_data() or b""
        except GLib.Error:
            data = b""
        if not data:  # zero-length read means end of output
            if state["buf"]:
                self._emit_line(phase, state["buf"])
            state["eof"] = True
            self._maybe_done(phase, state)
            return
        *lines, state["buf"] = (state["buf"] + data).split(b"\n")
        for raw in lines:
            self._emit_line(phase, raw)
        stream.read_bytes_async(65536, GLib.PRIORITY_DEFAULT, None, self._on_chunk, phase, state)

    def _emit_line(self, phase, raw):
        line = raw.decode("utf-8", "replace")
        self._parse(phase, line)
        self._log(line + "\n")

    def _on_exit(self, proc, res, phase, state):
        try:
            proc.wait_finish(res)
        except GLib.Error:
            pass
        if proc.get_if_exited():
            phase.exit_code = proc.get_exit_status()
        elif proc.get_if_signaled():
            phase.exit_code = -proc.get_term_sig()
        self._cancel_variable()
        self.pgid = None
        state["exited"] = True
        self._maybe_done(phase, state)

    def _parse(self, phase, line):
        if m := RE_FAILED.search(line):
            phase.failures = int(m.group(1))
        if RE_FAIL_LINE.search(line):
            phase.fail_lines.append(line.strip())
        if m := RE_METRIC.search(line):
            # combined workloads print one row per stressor: add them up
            ops = float(m.group(6))
            phase.ops_per_sec = ops if phase.ops_per_sec is None else phase.ops_per_sec + ops
        if (phase.failures or phase.fail_lines) and self._stop_on_error():
            self._log("\n!!! Error detected, stopping the test.\n")
            self._stop("failure")

    def _stop_on_error(self):
        return self.stop_err_row.get_active() and not self.stop_reason

    def _check_kernel(self, phase):
        if not self.kernel_row.get_active():
            return
        try:
            out = subprocess.run(
                ["journalctl", "-k", "--no-pager", "-q", "--since", f"@{int(phase.started) - 1}"],
                capture_output=True, text=True, timeout=15).stdout
        except (OSError, subprocess.TimeoutExpired):
            self._log("(kernel log unavailable)\n")
            return
        for line in out.splitlines():
            if KERNEL_FAIL.search(line):
                phase.kernel_fail.append(line)
            elif KERNEL_WARN.search(line) and "stress-ng" not in line:
                phase.kernel_warn.append(line)
        for line in (phase.kernel_fail + phase.kernel_warn)[:20]:
            self._log(f"[kernel] {line}\n")

    def _maybe_done(self, phase, state):
        if not (state["eof"] and state["exited"]):
            return
        self.proc = None
        phase.ended = time.time()
        count, ms = self.sensors.throttle()
        phase.throttle_events = count - phase.throttle_start[0]
        phase.throttle_ms = ms - phase.throttle_start[1]
        self._check_kernel(phase)
        if phase.kernel_fail and self._stop_on_error():
            self.stop_reason = "failure"
        if phase.failures or phase.fail_lines or phase.kernel_fail or phase.exit_code == 2:
            phase.status = "failed"
        elif self.stop_reason == "user":
            phase.status = "stopped"
        elif self.stop_reason == "overheat":
            phase.status = "overheat"
        elif phase.exit_code == 0:
            phase.status = "passed"
        else:
            phase.status = "error"
            self._log(f"stress-ng exited with code {phase.exit_code}\n")
        self._update_row(phase)
        self._next_phase()

    def _finish(self):
        self.running = False
        self._flag_slow_cores()
        self._compare_history()
        self._set_controls(False)
        st = [p.status for p in self.phases]
        failed = [p for p in self.phases if p.status == "failed"]
        warn = sum(len(p.kernel_warn) for p in self.phases)
        if failed:
            names = ", ".join(p.name for p in failed[:6])
            text = (f"FAILED in {len(failed)} phase(s): {names}. The CPU produced wrong results "
                    "or machine-check errors. This is a sign of instability or degradation.")
            style = "error"
        elif "overheat" in st:
            text = ("Aborted: the CPU reached the temperature limit. That points to a cooling "
                    "problem; it doesn't prove degradation.")
            style = "warning"
        elif "stopped" in st or "pending" in st:
            done = st.count("passed") + st.count("slow")
            text = f"Stopped early: {done} of {len(st)} phases passed, the rest didn't run."
            style = "dim-label"
        elif "error" in st:
            text = "stress-ng reported an error. Check the log."
            style = "warning"
        elif "slow" in st:
            slow = [p for p in self.phases if p.status == "slow"]
            names = ", ".join(sorted({self.cores[p.core].name for p in slow}))
            text = (f"PASSED with a warning: no errors, but {names} ran more than "
                    f"{(1 - SLOW_CORE) * 100:.0f}% slower than other cores of the same type. "
                    "That can be normal (boost differences), or an early sign of a weak core.")
            style = "warning"
        else:
            peak = max((p.peak_temp or 0) for p in self.phases)
            text = (f"PASSED: no errors in {len(st)} phase(s), peak {peak:.0f}°C. "
                    "No sign of degradation in this run.")
            style = "success"
            if warn:
                text += f" ({warn} unrelated-looking kernel warnings; see the log.)"
        if self.comparison:
            date, pct = self.comparison
            text += f" Performance: {pct:+.1f}% vs the same test on {date}."
            if pct <= -5:
                text += (" A drop this large can mean degradation, or a change in BIOS, "
                         "microcode, cooling or background load.")
        hits = {}
        for p in self.phases:
            for k, v in p.limit_secs.items():
                if k != "Max turbo (TRL)":
                    hits[k] = hits.get(k, 0) + v
        if hits:
            top = sorted(hits.items(), key=lambda kv: -kv[1])[:4]
            text += " Clock limits hit: " + ", ".join(f"{k} {v} s" for k, v in top) + "."
        throttled = sum(p.throttle_events for p in self.phases)
        if throttled:
            text += f" The CPU thermally throttled {throttled}× during the run."
        self._set_verdict(text, style)
        self.toasts.add_toast(Adw.Toast(title=text.split(":")[0] if ":" in text else text))
        self.progress.set_text("Finished")

    # ---- live limits (read-only root helper started with pkexec)
    LIMITS_HINT = "Voltage, turbo ratio limits and limit reasons; asks for your password"

    def _on_limits_clicked(self, _btn):
        if self.limits_proc is not None:
            self._stop_limits()
            return
        try:
            self.limits_proc = Gio.Subprocess.new(
                [PKEXEC, sys.executable, LIMITS_HELPER],
                Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE)
        except GLib.Error as e:
            self.toasts.add_toast(Adw.Toast(title=f"Couldn't start: {e.message}"))
            return
        self.limits_btn.set_sensitive(False)
        self.limits_row.set_subtitle("Waiting for authorization…")
        stream = Gio.DataInputStream.new(self.limits_proc.get_stdout_pipe())
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._on_limits_line, stream)
        self.limits_proc.wait_async(None, self._on_limits_exit)

    def _on_limits_line(self, stream, res, _data):
        try:
            line, _ = stream.read_line_finish_utf8(res)
        except GLib.Error:
            line = None
        if line is None:
            return
        try:
            msg = json.loads(line)
        except ValueError:
            msg = {}
        if msg.get("type") == "info":
            self._show_limits_info(msg)
        elif msg.get("type") == "sample":
            self.limits_now = {
                "vid": {int(k): v for k, v in msg.get("vid", {}).items()},
                "reasons": {int(k): v for k, v in msg.get("reasons", {}).items()},
            }
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._on_limits_line, stream)

    def _show_limits_info(self, info):
        self.limits_info = info
        self.limits_row.set_subtitle("Active")
        self.limits_btn.set_label("Disable")
        self.limits_btn.set_sensitive(True)
        self.vid_tile.set_visible(True)
        self.limit_label.set_visible(True)
        groups = [("Turbo ratio limits (P-cores)", info.get("trl_p"), info.get("trl_p_cores"))]
        for title, ratios, counts in groups:
            text = decode_trl(ratios, counts)
            if text:
                row = Adw.ActionRow(title=title, subtitle=text, subtitle_selectable=True)
                row.add_css_class("property")
                self.sysgrp.add(row)
                self.trl_rows.append(row)
        # E-cores: the register gives clocks but not how many active cores each applies to
        e_ratios = decode_ratios(info.get("trl_e_secondary"))
        if e_ratios:
            text = f"up to {e_ratios[0]:.1f} GHz"
            if len(e_ratios) > 1:
                text += ", " + ", ".join(f"{r:.1f}" for r in e_ratios[1:]) + \
                    " GHz as more E-cores are busy"
            row = Adw.ActionRow(title="Turbo ratio limits (E-cores)", subtitle=text,
                                subtitle_selectable=True)
            row.add_css_class("property")
            self.sysgrp.add(row)
            self.trl_rows.append(row)

    def _on_limits_exit(self, proc, res):
        try:
            proc.wait_finish(res)
        except GLib.Error:
            pass
        failed = not self.limits_info
        self.limits_proc = None
        self.limits_info = None
        self.limits_now = None
        for row in self.trl_rows:
            self.sysgrp.remove(row)
        self.trl_rows = []
        self.vid_tile.set_visible(False)
        self.limit_label.set_visible(False)
        self.limits_btn.set_label("Enable")
        self.limits_btn.set_sensitive(True)
        self.limits_row.set_subtitle("Not authorized or not available" if failed
                                     else self.LIMITS_HINT)

    def _stop_limits(self):
        if self.limits_proc is not None:
            # closing its stdin makes the root helper exit by itself
            self.limits_proc.get_stdin_pipe().close(None)

    def _limits_for(self, phase):
        """(max VID, OR of limit bits) over the CPUs the phase uses, or all CPUs."""
        if not self.limits_now:
            return None, 0
        cpus = phase.cpus if phase is not None and phase.cpus else None
        vids = [v for c, v in self.limits_now["vid"].items() if cpus is None or c in cpus]
        bits = 0
        for c, b in self.limits_now["reasons"].items():
            if cpus is None or c in cpus:
                bits |= b
        return (max(vids) if vids else None), bits

    # ---- analysis
    def _flag_slow_cores(self):
        """Per-core sweep: flag cores well below the median of their own kind."""
        swept = [p for p in self.phases if p.core is not None and p.status == "passed"
                 and p.ops_per_sec]
        per_core = {}
        for p in swept:
            per_core.setdefault((p.core, p.kind), []).append(p.ops_per_sec)
        by_kind = {}
        for (core, kind), ops in per_core.items():
            by_kind.setdefault(kind, []).append((core, sum(ops) / len(ops)))
        for kind, cores in by_kind.items():
            if len(cores) < 3:
                continue
            vals = sorted(v for _, v in cores)
            median = vals[len(vals) // 2]
            slow = {c: (1 - v / median) * 100 for c, v in cores if v < SLOW_CORE * median}
            for p in swept:
                if p.kind == kind and p.core in slow:
                    p.status = "slow"
                    p.slow_pct = slow[p.core]
                    self._update_row(p)

    def _history_key(self):
        return {
            "cpu": cpuinfo_field("model name"),
            "preset": PRESETS[self.preset_row.get_selected()][0],
            "workload": self.workload,
            "dataset": self.dataset[0] if self.workload in ("matrix", "matrix-3d") else "",
            "load": self.load_mode,
            "seconds": self.phase_seconds,
            "phases": [p.name for p in self.phases],
        }

    def _compare_history(self):
        """Compare ops/s with the last identical run, then record this one.

        Steady load only: random idle bursts make variable-load ops/s incomparable."""
        if self.load_mode != "steady" or not self.phases or any(
                p.status not in ("passed", "slow") or not p.ops_per_sec for p in self.phases):
            return
        try:
            with open(HISTORY_FILE) as f:
                history = json.load(f)
        except (OSError, ValueError):
            history = []
        key = self._history_key()
        prev = next((h for h in reversed(history) if h.get("key") == key), None)
        if prev:
            deltas = []
            for p, old in zip(self.phases, prev["ops"]):
                if old:
                    p.delta_pct = (p.ops_per_sec / old - 1) * 100
                    deltas.append(p.delta_pct)
                    self._update_row(p)
            if deltas:
                self.comparison = (prev["date"], sum(deltas) / len(deltas))
        history.append({
            "date": time.strftime("%Y-%m-%d %H:%M", time.localtime(self.run_start)),
            "microcode": cpuinfo_field("microcode"),
            "bios": read("/sys/class/dmi/id/bios_version"),
            "key": key,
            "ops": [p.ops_per_sec for p in self.phases],
        })
        try:
            os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
            with open(HISTORY_FILE, "w") as f:
                json.dump(history[-200:], f, indent=1)
        except OSError as e:
            self._log(f"(couldn't save run history: {e.strerror})\n")

    # ---- live updates
    def _tick(self):
        pkg, core, mhz = self.sensors.sample()
        watts = self.sensors.power()
        temps = self.sensors.core_temps()
        cur = (self.phases[self.idx] if self.running and 0 <= self.idx < len(self.phases)
               else None)
        vid, limit_bits = self._limits_for(cur)
        if self.limits_now:
            self.v_vid.set_label(f"{vid:.3f} V" if vid else "–")
            names = reason_names(limit_bits)
            where = f" ({cur.name})" if cur is not None and cur.cpus else ""
            self.limit_label.set_label(f"Clock limited by{where}: " + ", ".join(names)
                                       if names else "Clock not limited")
        if self.v_watts is not None and watts is not None:
            self.v_watts.set_label(f"{watts:.0f} W")
        self.v_pkg.set_label(f"{pkg:.0f} °C" if pkg is not None else "–")
        self.v_core.set_label(f"{core:.0f} °C" if core is not None else "–")
        self.v_mhz.set_label(f"{mhz / 1000:.2f} GHz" if mhz else "–")
        if self.running:
            t = time.time() - self.run_start
            heat = [temps.get(c.core_id) for _, c in self.heat_cores]
            self.samples.append((t, pkg, core, mhz, watts, self.idx, heat, vid, limit_bits))
            if 0 <= self.idx < len(self.phases):
                p = self.phases[self.idx]
                if vid:
                    p.peak_vid = max(p.peak_vid or 0, vid)
                for name in reason_names(limit_bits):
                    p.limit_secs[name] = p.limit_secs.get(name, 0) + 1
                if temps.get(p.core_id) is not None:
                    p.peak_core_temp = max(p.peak_core_temp or 0, temps[p.core_id])
                if watts is not None:
                    p.peak_watts = max(p.peak_watts or 0, watts)
                hot = core if core is not None else pkg
                if hot is not None:
                    p.peak_temp = max(p.peak_temp or 0, pkg or 0, hot)
                own = mhz if p.taskset is None else self.sensors.cpu_mhz(p.taskset)
                if own:
                    p.peak_mhz = max(p.peak_mhz or 0, own)
                left = self.phase_seconds - (time.time() - p.started)
                idle = " · idle burst" if self.paused else ""
                self.progress.set_text(f"Phase {self.idx + 1}/{len(self.phases)}: {p.name}"
                                       f" · {fmt_dur(left)} left{idle}")
            self.progress.set_fraction(min(1.0, t / self.total_seconds))
            self.v_time.set_label(f"{fmt_dur(t)} / {fmt_dur(self.total_seconds - t)}")
            limit = self.limit_row.get_value()
            self.hot_count = self.hot_count + 1 if (pkg or 0) >= limit else 0
            if self.hot_count >= 3 and not self.stop_reason:
                self._log(f"\n!!! Package reached {pkg:.0f}°C (limit {limit:.0f}°C), aborting.\n")
                self._stop("overheat")
        elif not self.phases:
            self.v_time.set_label("–")
        self.chart.queue_draw()
        if self.heat:
            self.heat.queue_draw()
        return GLib.SOURCE_CONTINUE

    def _update_row(self, p):
        text, css = STATUS_STYLE[p.status]
        p.badge.set_label(text)
        p.badge.set_css_classes(["heading", css])
        p.row.set_subtitle(p.subtitle)

    def _set_verdict(self, text, css):
        self.verdict_text = text
        self.verdict.set_label(text)
        self.verdict.set_css_classes(["title-4", css])

    def _log(self, text):
        buf = self.log.get_buffer()
        buf.insert(buf.get_end_iter(), text)
        self.log.scroll_to_mark(self.log_end, 0, False, 0, 1)

    # ---- chart
    def _draw_chart(self, area, cr, w, h):
        fg = area.get_color()
        ml, mr, mt, mb = 46, 58, 28, 22
        pw, ph = w - ml - mr, h - mt - mb
        if pw < 60 or ph < 60:
            return
        cr.select_font_face("Sans")
        cr.set_font_size(11)
        tmax = 110.0
        fmax = math.ceil(self.sensors.max_mhz / 1000) or 6

        def ink(alpha):
            cr.set_source_rgba(fg.red, fg.green, fg.blue, alpha)

        cr.set_line_width(1)
        for t in range(0, 101, 20):
            y = mt + ph - t / tmax * ph
            ink(0.12)
            cr.move_to(ml, y)
            cr.line_to(ml + pw, y)
            cr.stroke()
            ink(0.65)
            label = f"{t}°C"
            cr.move_to(ml - 6 - cr.text_extents(label).width, y + 4)
            cr.show_text(label)
        for g in range(0, fmax + 1):
            y = mt + ph - g / fmax * ph
            ink(0.65)
            cr.move_to(ml + pw + 6, y + 4)
            cr.show_text(f"{g} GHz")

        limit = self.limit_row.get_value()
        y = mt + ph - limit / tmax * ph
        cr.set_source_rgba(0.90, 0.55, 0.10, 0.9)
        cr.set_dash([5, 4])
        cr.move_to(ml, y)
        cr.line_to(ml + pw, y)
        cr.stroke()
        cr.set_dash([])
        cr.move_to(ml + 4, y - 4)
        cr.show_text(f"abort at {limit:.0f}°C")

        temp_rgb, freq_rgb = (0.88, 0.20, 0.20), (0.22, 0.52, 0.90)
        lx = ml
        for label, rgb in (("Package °C", temp_rgb), ("Fastest clock (GHz)", freq_rgb)):
            cr.set_source_rgb(*rgb)
            cr.rectangle(lx, 8, 10, 10)
            cr.fill()
            ink(0.8)
            cr.move_to(lx + 14, 17)
            cr.show_text(label)
            lx += 30 + cr.text_extents(label).width

        if not self.samples:
            ink(0.5)
            msg = "Start a test to see temperature and clock speed"
            cr.move_to(ml + (pw - cr.text_extents(msg).width) / 2, mt + ph / 2)
            cr.show_text(msg)
            return

        span = self.total_seconds if self.running else max(self.samples[-1][0], 1)
        span = max(span, 1)

        ink(0.25)
        for p in self.phases[1:]:
            if p.started:
                x = ml + (p.started - self.run_start) / span * pw
                cr.move_to(x, mt)
                cr.line_to(x, mt + ph)
                cr.stroke()

        step = max(1, len(self.samples) // max(pw, 1))
        pts = self.samples[::step]

        def plot(index, scale, rgb):
            cr.set_source_rgb(*rgb)
            cr.set_line_width(2)
            pen = False
            for s in pts:
                v = s[index]
                if v is None:
                    pen = False
                    continue
                x = ml + min(s[0] / span, 1) * pw
                y = mt + ph - min(v / scale, 1) * ph
                if pen:
                    cr.line_to(x, y)
                else:
                    cr.move_to(x, y)
                    pen = True
            cr.stroke()

        plot(3, fmax * 1000, freq_rgb)
        plot(1, tmax, temp_rgb)

    # ---- per-core heatmap
    HEAT_MIN, HEAT_MAX = 30.0, 100.0
    HEAT_STOPS = [  # dark purple -> red -> orange -> pale yellow
        (0.00, (0.12, 0.08, 0.28)),
        (0.35, (0.55, 0.13, 0.42)),
        (0.60, (0.88, 0.31, 0.22)),
        (0.80, (0.98, 0.62, 0.12)),
        (1.00, (0.99, 0.95, 0.58)),
    ]

    def _heat_rgb(self, temp):
        x = min(1.0, max(0.0, (temp - self.HEAT_MIN) / (self.HEAT_MAX - self.HEAT_MIN)))
        for (x0, c0), (x1, c1) in zip(self.HEAT_STOPS, self.HEAT_STOPS[1:]):
            if x <= x1:
                f = (x - x0) / (x1 - x0)
                return tuple(a + (b - a) * f for a, b in zip(c0, c1))
        return self.HEAT_STOPS[-1][1]

    def _heat_row(self, core_index):
        return next((r for r, (i, _) in enumerate(self.heat_cores) if i == core_index), -99)

    def _draw_heat(self, area, cr, w, h):
        fg = area.get_color()
        ml, mr, mt, mb = 46, 58, 24, 6  # same side margins as the chart
        pw, ph = w - ml - mr, h - mt - mb
        n = len(self.heat_cores)
        if pw < 60 or ph < n:
            return
        row_h = ph / n
        cr.select_font_face("Sans")
        cr.set_font_size(11)

        def ink(alpha):
            cr.set_source_rgba(fg.red, fg.green, fg.blue, alpha)

        ink(0.8)
        cr.move_to(ml, 16)
        cr.show_text("Per-core temperature")
        # legend: gradient bar with its range
        lw, lx = 120, ml + pw - 120
        for k in range(lw):
            cr.set_source_rgb(*self._heat_rgb(self.HEAT_MIN + k / lw * (self.HEAT_MAX - self.HEAT_MIN)))
            cr.rectangle(lx + k, 7, 1, 10)
            cr.fill()
        ink(0.65)
        lo, hi = f"{self.HEAT_MIN:.0f}°C", f"{self.HEAT_MAX:.0f}°C"
        cr.move_to(lx - 6 - cr.text_extents(lo).width, 16)
        cr.show_text(lo)
        cr.move_to(lx + lw + 6, 16)
        cr.show_text(hi)

        active = None
        if self.running and 0 <= self.idx < len(self.phases):
            active = self.phases[self.idx].core
        # label every few rows (rows are too thin to label each), plus the tested core
        cr.set_font_size(8)
        every = max(1, math.ceil(8.5 / row_h))
        for r, (i, c) in enumerate(self.heat_cores):
            first_of_kind = r == 0 or self.heat_cores[r - 1][1].kind != c.kind
            if not (i == active or first_of_kind or r % every == 0):
                continue
            if i != active and active is not None and abs(r - self._heat_row(active)) < every:
                continue  # keep clear of the highlighted label
            label = c.short
            ink(1.0 if i == active else 0.55)
            y = mt + r * row_h + row_h / 2 + 3
            cr.move_to(ml - 6 - cr.text_extents(label).width, y)
            cr.show_text(label)
            if i == active:
                ym = mt + r * row_h + row_h / 2
                cr.move_to(ml + pw + 4, ym)
                cr.line_to(ml + pw + 10, ym - 4)
                cr.line_to(ml + pw + 10, ym + 4)
                cr.close_path()
                cr.fill()
                cr.move_to(ml + pw + 13, y)
                cr.show_text("testing")

        if not self.samples:
            ink(0.08)
            cr.rectangle(ml, mt, pw, ph)
            cr.fill()
            return
        span = max(self.total_seconds if self.running else self.samples[-1][0], 1)
        step = max(1, len(self.samples) // max(pw, 1))
        pts = self.samples[::step]
        for k, s in enumerate(pts):
            x0 = ml + min(s[0] / span, 1) * pw
            t1 = pts[k + 1][0] if k + 1 < len(pts) else s[0] + step
            x1 = ml + min(t1 / span, 1) * pw
            for r, temp in enumerate(s[6]):
                if temp is None:
                    continue
                cr.set_source_rgb(*self._heat_rgb(temp))
                cr.rectangle(x0, mt + r * row_h, max(x1 - x0, 1) + 0.5, row_h)
                cr.fill()
        # P/E boundary
        for r in range(1, n):
            if self.heat_cores[r][1].kind != self.heat_cores[r - 1][1].kind:
                ink(0.9)
                cr.set_line_width(1)
                cr.move_to(ml, mt + r * row_h)
                cr.line_to(ml + pw, mt + r * row_h)
                cr.stroke()

    # ---- report
    def _report(self):
        lines = [
            "CPU Degradation Test report",
            f"Date:       {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.run_start))}",
            f"Processor:  {cpuinfo_field('model name')}",
            f"Microcode:  {cpuinfo_field('microcode')}",
            f"BIOS:       {read('/sys/class/dmi/id/bios_version')} ({read('/sys/class/dmi/id/bios_date')})",
            f"Kernel:     {os.uname().release}",
            f"Max clocks: {turbo_summary(self.cores)}",
            f"Power:      {power_limits()}",
            f"TjMax:      {tjmax()}",
            f"stress-ng:  {STRESS_NG}",
            f"Preset:     {PRESETS[self.preset_row.get_selected()][0]}",
            f"Workload:   {WORKLOADS[self.workload_row.get_selected()][0]}",
            f"Data set:   {self.dataset[0]}",
            f"Load:       {self.load_mode}",
            f"Per phase:  {fmt_dur(self.phase_seconds)}",
            "",
            f"VERDICT: {self.verdict_text}",
            "",
            "Phases:",
        ]
        for i, p in enumerate(self.phases, 1):
            lines.append(f"  {i:>2}. {p.name:<28} {STATUS_STYLE[p.status][0]:<8} {p.subtitle}")
            for k in p.fail_lines[:10] + p.kernel_fail[:10] + p.kernel_warn[:5]:
                lines.append(f"        {k}")
        lines += ["", "Full stress-ng log:", ""]
        buf = self.log.get_buffer()
        lines.append(buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False))
        return "\n".join(lines)

    def _on_save_clicked(self, _btn):
        dialog = Gtk.FileDialog(
            title="Save report",
            initial_name=time.strftime("cpu-test-%Y%m%d-%H%M.txt", time.localtime(self.run_start)))
        dialog.save(self, None, self._on_save_done)

    def _on_save_done(self, dialog, res):
        try:
            f = dialog.save_finish(res)
        except GLib.Error:
            return
        try:
            with open(f.get_path(), "w") as out:
                out.write(self._report())
            self.toasts.add_toast(Adw.Toast(title=f"Saved {os.path.basename(f.get_path())}"))
        except OSError as e:
            self.toasts.add_toast(Adw.Toast(title=f"Couldn't save: {e.strerror}"))

    def _on_csv_clicked(self, _btn):
        dialog = Gtk.FileDialog(
            title="Export sensor log",
            initial_name=time.strftime("cpu-test-%Y%m%d-%H%M.csv", time.localtime(self.run_start)))
        dialog.save(self, None, self._on_csv_done)

    def _on_csv_done(self, dialog, res):
        try:
            path = dialog.save_finish(res).get_path()
        except GLib.Error:
            return
        try:
            with open(path, "w", newline="") as out:
                w = csv.writer(out)
                w.writerow(["seconds", "phase", "package_c", "hottest_core_c",
                            "fastest_mhz", "package_w",
                            *(f"{c.short}_c" for _, c in self.heat_cores),
                            "vid_v", "limited_by"])
                for t, pkg, core, mhz, watts, idx, heat, vid, bits in self.samples:
                    name = self.phases[idx].name if 0 <= idx < len(self.phases) else ""
                    w.writerow([f"{t:.1f}", name,
                                *("" if v is None else f"{v:.1f}"
                                  for v in (pkg, core, mhz, watts, *heat)),
                                f"{vid:.4f}" if vid else "",
                                "; ".join(reason_names(bits))])
            self.toasts.add_toast(Adw.Toast(title=f"Saved {os.path.basename(path)}"))
        except OSError as e:
            self.toasts.add_toast(Adw.Toast(title=f"Couldn't save: {e.strerror}"))

    def _on_close(self, *_):
        self._stop("user")
        self._stop_limits()
        return False


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_activate(self):
        win = self.get_active_window() or MainWindow(self)
        win.present()


if __name__ == "__main__":
    sys.exit(App().run(sys.argv))
