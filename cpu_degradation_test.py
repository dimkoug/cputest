#!/usr/bin/env python3
"""CPU Degradation Test — a GTK4/libadwaita front end for stress-ng.

Runs verified stress-ng workloads in phases (light load, thread ladder, or a
per-core sweep), watches temperatures and clocks, checks the kernel log for
machine-check errors, and gives a pass/fail verdict.
"""
import glob
import math
import os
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

KERNEL_FAIL = re.compile(r"mce:|machine check|hardware error", re.I)
KERNEL_WARN = re.compile(r"segfault|general protection|traps:|invalid opcode|throttl", re.I)
RE_FAILED = re.compile(r"\bfailed: (\d+)")
RE_FAIL_LINE = re.compile(r"stress-ng: fail:")
RE_METRIC = re.compile(
    r"metrc:\s+\[\d+\]\s+(\w+)\s+(\d+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)"
)

PRESETS = [
    ("Standard: light + full load", 10),
    ("Thorough: thread ladder", 10),
    ("Per-core sweep: find a bad core", 1),
]
WORKLOADS = [
    ("Mixed CPU math (all methods)", "cpu"),
    ("Matrix math (AVX-heavy)", "matrix"),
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


def physical_cores():
    """One (logical_cpu, kind) per physical core, first sibling of each."""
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
        cores.append((cpu, kind))
    return cores


class Sensors:
    def __init__(self):
        self.pkg_files, self.core_files = [], []
        for d in glob.glob("/sys/class/hwmon/hwmon*"):
            if read(f"{d}/name") not in ("coretemp", "k10temp", "zenpower"):
                continue
            for lab in glob.glob(f"{d}/temp*_label"):
                label = read(lab)
                inp = lab.replace("_label", "_input")
                if label.startswith(("Package", "Tctl", "Tdie")):
                    self.pkg_files.append(inp)
                elif label.startswith(("Core", "Tccd")):
                    self.core_files.append(inp)
        self.freq_files = glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")
        hw_max = [int(read(f, "0")) for f in
                  glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq")]
        self.max_mhz = max(hw_max, default=0) / 1000 or 6000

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
    taskset: int | None = None
    status: str = "pending"  # pending running passed failed stopped overheat error
    failures: int = 0
    fail_lines: list = field(default_factory=list)
    kernel_fail: list = field(default_factory=list)
    kernel_warn: list = field(default_factory=list)
    ops_per_sec: float | None = None
    peak_temp: float | None = None
    peak_mhz: float | None = None
    exit_code: int | None = None
    started: float = 0.0
    ended: float = 0.0
    row: Adw.ActionRow | None = None
    badge: Gtk.Label | None = None

    @property
    def subtitle(self):
        if self.status in ("pending", "running"):
            where = f" · pinned to CPU {self.taskset}" if self.taskset is not None else ""
            return f"{self.threads} thread{'s' if self.threads != 1 else ''}{where}"
        bits = []
        if self.ops_per_sec is not None:
            bits.append(f"{self.ops_per_sec:,.0f} ops/s")
        if self.peak_temp is not None:
            bits.append(f"peak {self.peak_temp:.0f}°C")
        if self.peak_mhz is not None:
            bits.append(f"{self.peak_mhz / 1000:.2f} GHz")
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
        self.samples = []  # (t, pkg, core, mhz)
        self.proc = None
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
        n_p = sum(1 for _, k in self.cores if k == "P-core")
        n_e = sum(1 for _, k in self.cores if k == "E-core")
        topo = f"{len(self.cores)} cores / {os.cpu_count()} threads"
        if n_p and n_e:
            topo += f" ({n_p}P + {n_e}E)"
        for title, value in [
            ("Processor", cpuinfo_field("model name")),
            ("Topology", topo),
            ("Microcode", cpuinfo_field("microcode")),
            ("BIOS", bios),
            ("Governor", read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor", "?")),
        ]:
            row = Adw.ActionRow(title=title, subtitle=value, subtitle_selectable=True)
            row.add_css_class("property")
            sysgrp.add(row)
        box.append(sysgrp)

        plan = Adw.PreferencesGroup(title="Test plan")
        self.preset_row = Adw.ComboRow(title="Preset",
                                       model=Gtk.StringList.new([p[0] for p in PRESETS]))
        self.preset_row.connect("notify::selected", self._on_preset_changed)
        plan.add(self.preset_row)
        self.workload_row = Adw.ComboRow(title="Workload",
                                         model=Gtk.StringList.new([w[0] for w in WORKLOADS]))
        plan.add(self.workload_row)
        self.minutes_row = Adw.SpinRow.new_with_range(1, 240, 1)
        self.minutes_row.set_title("Minutes per phase")
        self.minutes_row.set_value(PRESETS[0][1])
        self.minutes_row.connect("notify::value", self._on_plan_changed)
        plan.add(self.minutes_row)
        self.limit_row = Adw.SpinRow.new_with_range(70, 105, 1)
        self.limit_row.set_title("Abort above (°C)")
        self.limit_row.set_subtitle("Stops the test if the package stays this hot for 3 s")
        self.limit_row.set_value(95)
        plan.add(self.limit_row)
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
        for t in (t1, t2, t3, t4):
            tiles.append(t)
        box.append(tiles)

        self.progress = Gtk.ProgressBar(show_text=True, text="Idle")
        box.append(self.progress)

        self.chart = Gtk.DrawingArea(vexpand=True, content_height=260)
        self.chart.set_draw_func(self._draw_chart)
        frame = Gtk.Frame(child=self.chart)
        box.append(frame)

        self.log = Gtk.TextView(editable=False, monospace=True, cursor_visible=False,
                                wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                top_margin=6, bottom_margin=6, left_margin=8, right_margin=8)
        self.log_end = self.log.get_buffer().create_mark(
            None, self.log.get_buffer().get_end_iter(), False)
        log_scroll = Gtk.ScrolledWindow(child=self.log, min_content_height=190)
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
        return [Phase(f"Core {i} ({kind})", 1, taskset=cpu)
                for i, (cpu, kind) in enumerate(self.cores)]

    def _on_plan_changed(self, *_):
        if self.running:
            return
        sweep = self.preset_row.get_selected() == 2
        self.minutes_row.set_title("Minutes per core" if sweep else "Minutes per phase")
        n = len(self._build_phases())
        total = n * int(self.minutes_row.get_value()) * 60
        self.minutes_row.set_subtitle(f"{n} phases · {fmt_dur(total)} total")

    def _set_controls(self, running):
        for w in (self.preset_row, self.workload_row, self.minutes_row,
                  self.limit_row, self.kernel_row):
            w.set_sensitive(not running)
        if running:
            self.start_btn.set_label("Stop")
            self.start_btn.remove_css_class("suggested-action")
            self.start_btn.add_css_class("destructive-action")
        else:
            self.start_btn.set_label("Start test")
            self.start_btn.remove_css_class("destructive-action")
            self.start_btn.add_css_class("suggested-action")
        self.save_btn.set_sensitive(not running and bool(self.phases))

    # ---- run control
    def _on_start_clicked(self, _btn):
        if self.running:
            self._stop("user")
        else:
            self._start()

    def _start(self):
        self.phases = self._build_phases()
        self.phase_seconds = int(self.minutes_row.get_value()) * 60
        self.total_seconds = self.phase_seconds * len(self.phases)
        self.workload = WORKLOADS[self.workload_row.get_selected()][1]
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
            self.proc.send_signal(signal.SIGINT)

    def _command(self, phase):
        if self.workload == "matrix":
            args = ["--matrix", str(phase.threads), "--matrix-method", "all"]
        else:
            args = ["--cpu", str(phase.threads), "--cpu-method", "all"]
        cmd = [STRESS_NG, *args, "--verify", "--metrics-brief", "-t", f"{self.phase_seconds}s"]
        if phase.taskset is not None:
            cmd += ["--taskset", str(phase.taskset)]
        return cmd

    def _next_phase(self):
        self.idx += 1
        if self.stop_reason or self.idx >= len(self.phases):
            self._finish()
            return
        phase = self.phases[self.idx]
        phase.status = "running"
        phase.started = time.time()
        self._update_row(phase)
        cmd = self._command(phase)
        self._log(f"\n=== Phase {self.idx + 1}/{len(self.phases)}: {phase.name} ===\n$ "
                  + " ".join(cmd[1:]) + "\n")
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
        state["exited"] = True
        self._maybe_done(phase, state)

    def _parse(self, phase, line):
        if m := RE_FAILED.search(line):
            phase.failures = int(m.group(1))
        if RE_FAIL_LINE.search(line):
            phase.fail_lines.append(line.strip())
        if m := RE_METRIC.search(line):
            phase.ops_per_sec = float(m.group(6))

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
        self._check_kernel(phase)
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
            done = st.count("passed")
            text = f"Stopped early: {done} of {len(st)} phases passed, the rest didn't run."
            style = "dim-label"
        elif "error" in st:
            text = "stress-ng reported an error. Check the log."
            style = "warning"
        else:
            peak = max((p.peak_temp or 0) for p in self.phases)
            text = (f"PASSED: no errors in {len(st)} phase(s), peak {peak:.0f}°C. "
                    "No sign of degradation in this run.")
            style = "success"
            if warn:
                text += f" ({warn} unrelated-looking kernel warnings; see the log.)"
        self._set_verdict(text, style)
        self.toasts.add_toast(Adw.Toast(title=text.split(":")[0] if ":" in text else text))
        self.progress.set_text("Finished")

    # ---- live updates
    def _tick(self):
        pkg, core, mhz = self.sensors.sample()
        self.v_pkg.set_label(f"{pkg:.0f} °C" if pkg is not None else "–")
        self.v_core.set_label(f"{core:.0f} °C" if core is not None else "–")
        self.v_mhz.set_label(f"{mhz / 1000:.2f} GHz" if mhz else "–")
        if self.running:
            t = time.time() - self.run_start
            self.samples.append((t, pkg, core, mhz))
            if 0 <= self.idx < len(self.phases):
                p = self.phases[self.idx]
                hot = core if core is not None else pkg
                if hot is not None:
                    p.peak_temp = max(p.peak_temp or 0, pkg or 0, hot)
                own = mhz if p.taskset is None else self.sensors.cpu_mhz(p.taskset)
                if own:
                    p.peak_mhz = max(p.peak_mhz or 0, own)
                left = self.phase_seconds - (time.time() - p.started)
                self.progress.set_text(
                    f"Phase {self.idx + 1}/{len(self.phases)}: {p.name} · {fmt_dur(left)} left")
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

    # ---- report
    def _report(self):
        lines = [
            "CPU Degradation Test report",
            f"Date:       {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.run_start))}",
            f"Processor:  {cpuinfo_field('model name')}",
            f"Microcode:  {cpuinfo_field('microcode')}",
            f"BIOS:       {read('/sys/class/dmi/id/bios_version')} ({read('/sys/class/dmi/id/bios_date')})",
            f"Kernel:     {os.uname().release}",
            f"stress-ng:  {STRESS_NG}",
            f"Preset:     {PRESETS[self.preset_row.get_selected()][0]}",
            f"Workload:   {WORKLOADS[self.workload_row.get_selected()][0]}",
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

    def _on_close(self, *_):
        self._stop("user")
        return False


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_activate(self):
        win = self.get_active_window() or MainWindow(self)
        win.present()


if __name__ == "__main__":
    sys.exit(App().run(sys.argv))
