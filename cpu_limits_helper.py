#!/usr/bin/env python3
"""Read-only CPU limit monitor for CPU Degradation Test (Intel only).

Runs as root (the app starts it with pkexec) because model-specific registers
are root-only. It only reads a fixed set of MSRs, never writes, and prints one
JSON line per second:

  {"type": "info", ...}     once: turbo ratio limit registers
  {"type": "sample", ...}   every second: per-CPU voltage (VID) and limit reasons

It exits when its stdin closes, so it stops together with the app.
Run with --once to print a single info + sample and exit (for checking).
"""
import glob
import json
import os
import re
import select
import struct
import subprocess
import sys

IA32_PERF_STATUS = 0x198            # bits 47:32 = core voltage, 1/8192 V
MSR_TURBO_RATIO_LIMIT = 0x1AD       # 8 ratios (one byte each)
MSR_TURBO_RATIO_LIMIT1 = 0x1AE      # active-core count for each ratio above
MSR_SECONDARY_TURBO_RATIO_LIMIT = 0x650  # E-cores on hybrid CPUs
MSR_CORE_PERF_LIMIT_REASONS = 0x64F  # bits 15:0 = what limits the clock now


def rdmsr(cpu, reg):
    try:
        fd = os.open(f"/dev/cpu/{cpu}/msr", os.O_RDONLY)
    except OSError:
        return None
    try:
        return struct.unpack("<Q", os.pread(fd, 8, reg))[0]
    except OSError:
        return None
    finally:
        os.close(fd)


def cpus():
    return sorted(int(re.search(r"(\d+)$", d).group(1))
                  for d in glob.glob("/sys/devices/system/cpu/cpu[0-9]*")
                  if os.path.exists(f"{d}/topology/core_id"))


def first_of(path):
    text = open(path).read().strip() if os.path.exists(path) else ""
    m = re.match(r"(\d+)", text)
    return int(m.group(1)) if m else None


def info():
    p_cpu = first_of("/sys/devices/cpu_core/cpus")
    e_cpu = first_of("/sys/devices/cpu_atom/cpus")
    p_cpu = 0 if p_cpu is None else p_cpu
    out = {"type": "info", "p_cpu": p_cpu, "e_cpu": e_cpu,
           "trl_p": rdmsr(p_cpu, MSR_TURBO_RATIO_LIMIT),
           "trl_p_cores": rdmsr(p_cpu, MSR_TURBO_RATIO_LIMIT1)}
    if e_cpu is not None:
        # 0x1AD on an E-core returns the P-core table; E-core ratios are in 0x650
        out["trl_e_secondary"] = rdmsr(e_cpu, MSR_SECONDARY_TURBO_RATIO_LIMIT)
    return out


def sample(cpu_list):
    vid, reasons = {}, {}
    for c in cpu_list:
        v = rdmsr(c, IA32_PERF_STATUS)
        if v is not None:
            vid[c] = round(((v >> 32) & 0xFFFF) / 8192, 4)
        r = rdmsr(c, MSR_CORE_PERF_LIMIT_REASONS)
        if r is not None:
            reasons[c] = r & 0xFFFF
    return {"type": "sample", "vid": vid, "reasons": reasons}


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    if os.geteuid() != 0:
        sys.exit("cpu_limits_helper: must run as root (the app starts it with pkexec)")
    if not os.path.exists("/dev/cpu/0/msr"):
        subprocess.run(["modprobe", "msr"], check=False)
    cpu_list = cpus()
    emit(info())
    if "--once" in sys.argv:
        emit(sample(cpu_list))
        return
    while True:
        emit(sample(cpu_list))
        ready, _, _ = select.select([sys.stdin], [], [], 1.0)
        if ready and not sys.stdin.buffer.read1(4096):
            return  # stdin closed: the app is gone


if __name__ == "__main__":
    try:
        main()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
