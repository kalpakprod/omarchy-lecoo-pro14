#!/usr/bin/env python3
"""One JSON line with the Lecoo Pro 14 state for the omarchy-lecoo-pro14 plugin.

Everything comes from Lecoo Control Center (`lecoo-ctrl`, v0.6.0 or newer) and from standard Linux
sysfs; nothing else has to be installed. Read-only. Always exits 0 with valid JSON; a missing source
only leaves its keys out.

  lecoo-state.py          full state (panel open)
  lecoo-state.py --fast   temperatures and fan state only (background watch, a few ms)

Env for tests: LECOO_CTRL_BIN, LECOO_STATE_FILE, LECOO_DMI_BOARD, LECOO_SYSFS (root of /sys).
"""
import json
import os
import re
import shutil
import subprocess
import sys

CTRL = os.environ.get("LECOO_CTRL_BIN") or shutil.which("lecoo-ctrl") or "/usr/local/bin/lecoo-ctrl"
STATE = os.environ.get("LECOO_STATE_FILE", "/var/lib/lecoo-control/daemon_state.bin")
SYS = os.environ.get("LECOO_SYSFS", "/sys")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def ctrl(*args):
    try:
        r = subprocess.run([CTRL, *args], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    return ANSI.sub("", r.stdout) if r.returncode == 0 else None


def grab(txt, pat, cast=float):
    m = re.search(pat, txt)
    if not m:
        return None
    try:
        return cast(m.group(1))
    except ValueError:
        return None


def read_settings():
    try:
        with open(STATE, "rb") as f:
            d = json.loads(f.read(65536))
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    out = {}

    def tag(v):
        return v.get("t") if isinstance(v, dict) else v

    try:
        out["power"] = str(tag(d.get("power_profile")))[:16]
        ch = d.get("charge")
        if isinstance(ch, dict):
            out["charge"] = str(ch.get("t", ""))[:16]
            c = ch.get("c")
            if isinstance(c, dict):
                out["charge_min"] = clamp(int(c.get("min", 0)), 0, 100)
                out["charge_max"] = clamp(int(c.get("max", 0)), 0, 100)
        for k, name in (("fan_mode_cpu", "fan_cpu"), ("fan_mode_gpu", "fan_gpu")):
            v = d.get(k)
            if isinstance(v, dict):
                out[name] = str(v.get("t", ""))[:16]
                if v.get("t") == "Custom":
                    out[name + "_duty"] = clamp(int(v.get("c", 0)), 0, 165)
        out["kbd"] = str(tag(d.get("keyboard_backlight")))[:16]
        led = d.get("led_mode")
        if isinstance(led, dict):
            out["led"] = str(led.get("t", ""))[:16]
            if led.get("t") == "Custom":
                out["led_pwm"] = clamp(int(led.get("c", 0)), 0, 255)
    except (TypeError, ValueError):
        pass
    return out


def board():
    name = os.environ.get("LECOO_DMI_BOARD")
    if name is None:
        try:
            with open(SYS + "/devices/virtual/dmi/id/board_name") as f:
                name = f.read().strip()
        except OSError:
            name = ""
    return name[:32]


def hwmon(name):
    base = SYS + "/class/hwmon"
    try:
        dirs = sorted(os.listdir(base))
    except OSError:
        return []
    out = []
    for d in dirs:
        try:
            with open(f"{base}/{d}/name") as f:
                if f.read().strip() == name:
                    out.append(f"{base}/{d}")
        except OSError:
            pass
    return out


def read_int(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def ec_byte(hram, off):
    """One byte of the N155A embedded controller, through `lecoo-ctrl read` (the daemon owns the port)."""
    txt = ctrl("read", hex(hram + off), "1")
    v = grab(txt or "", r"=\s*0x[0-9A-Fa-f]+ \((\d+)\)", int)
    return v if v is not None and 1 <= v <= 125 else None


def main():
    args = sys.argv[1:]
    if args not in ([], ["--fast"]):
        sys.exit(__doc__)
    fast = bool(args)
    out = {"daemon_ok": True, "ctrl": CTRL if re.fullmatch(r"[\w/.\-]+", CTRL) else "lecoo-ctrl"}
    out.update(read_settings())

    info = ctrl("info")
    if info is None:
        out["daemon_ok"] = False
        print(json.dumps(out, ensure_ascii=True, separators=(",", ":")))
        return
    b = board()
    out["board"] = b
    hram = grab(info, r"HRAM Offset:\s*(0x[0-9A-Fa-f]+)", lambda s: int(s, 16))
    n155a = b.startswith("N155A") and hram is not None

    temps = ctrl("temps") or ""
    for key, pat in (("cpu_t", r"CPU:\s*(\d+)\s*°C"), ("sys_t", r"System:\s*(\d+)\s*°C")):
        v = grab(temps, pat, int)
        if v is not None:
            out[key] = clamp(v, 0, 125)

    if n155a:
        v = ec_byte(hram, 0x72)
        if v is not None:
            out["vrm_t"] = v

    if not fast:
        fans = ctrl("fans") or ""
        c, g = grab(fans, r"CPU:\s*(\d+) RPM", int), grab(fans, r"GPU:\s*(\d+) RPM", int)
        if c is not None and g is not None:
            out["fan_rpm"] = [clamp(c, 0, 9000), clamp(g, 0, 9000)]
        bat = ctrl("battery") or ""
        st = re.search(r"State:\s+([A-Za-z ]+?)\s*$", bat, re.M)
        if st:
            out["state"] = st.group(1)[:16]
        for key, pat, lo, hi, cast in (
            ("power_w", r"Power:\s+([+-]?[\d.]+) W", -200, 200, float),
            ("pct", r"Charge:.*\(([\d.]+)%\)", 0, 100, float),
            ("rem_wh", r"Energy:\s+([\d.]+) /", 0, 500, float),
            ("full_wh", r"Energy:\s+[\d.]+ / ([\d.]+) Wh", 0, 500, float),
            ("health", r"Health:\s+([\d.]+)%", 0, 150, float),
            ("cycles", r"Cycles:\s+(\d+)", 0, 100000, int),
        ):
            v = grab(bat, pat, cast)
            if v is not None:
                out[key] = clamp(v, lo, hi)
        eta = re.search(r"(?:Until Full|Time Left|Until limit):\s+~?([\dhm ]+)", bat)
        if eta:
            out["eta"] = eta.group(1).strip()[:12]
        if "charge_max" not in out:
            m = re.search(r"Limit:\s+(\d+)% \.\. (\d+)%", bat)
            if m:
                out["charge"] = "Preserve"
                out["charge_min"], out["charge_max"] = int(m.group(1)), int(m.group(2))

        if n155a:
            v = ec_byte(hram, 0x6A)
            if v is not None:
                out["bat_t"] = v
            pda = ctrl("read", hex(hram + 0xB4), "2")
            m = re.search(r":\s*([0-9A-Fa-f]{2}) ([0-9A-Fa-f]{2})", pda or "")
            if m:
                out["charger_w"] = clamp(round(int(m.group(1) + m.group(2), 16) * 20 / 1000), 0, 240)

        dimms = [read_int(p + "/temp1_input") for p in hwmon("spd5118")]
        dimms = [clamp(v // 1000, 0, 125) for v in dimms if v is not None][:2]
        if dimms:
            out["ram_t"] = dimms if len(dimms) == 2 else [dimms[0], dimms[0]]
        for p in hwmon("amdgpu"):
            w = read_int(p + "/power1_average")
            if w is None:
                w = read_int(p + "/power1_input")
            if w is not None:
                out["sock_w"] = round(clamp(w / 1e6, 0, 200), 1)
                break
        try:
            for ps in sorted(os.listdir(SYS + "/class/power_supply")):
                base = f"{SYS}/class/power_supply/{ps}"
                with open(base + "/type") as f:
                    if f.read().strip() == "Mains":
                        out["ac"] = read_int(base + "/online") == 1
                        break
        except OSError:
            pass
    print(json.dumps(out, ensure_ascii=True, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        print(json.dumps({"daemon_ok": False}))
