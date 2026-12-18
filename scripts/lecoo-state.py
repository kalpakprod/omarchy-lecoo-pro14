#!/usr/bin/env python3
"""JSON state reader for the omarchy-lecoo-pro14 plugin.

Everything comes from Lecoo Control Center (`lecoo-ec-daemon` v0.6.0+ over its local IPC socket,
with `lecoo-ctrl` CLI fallback) and from standard Linux sysfs; nothing else has to be installed.
Read-only. Always exits 0 with valid JSON lines; a missing source only leaves its keys out.

  lecoo-state.py          one-shot full state (panel open)
  lecoo-state.py --fast   one-shot temperatures and fan state only (background watch)
  lecoo-state.py --watch  persistent IPC connection driven by stdin commands:
                          open | closed_fast | closed_slow | poll (EOF exits 0)

Env for tests: LECOO_IPC_SOCKET, LECOO_CTRL_BIN, LECOO_STATE_FILE, LECOO_DMI_BOARD, LECOO_SYSFS.
"""
import json
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import time

CTRL = os.environ.get("LECOO_CTRL_BIN") or shutil.which("lecoo-ctrl") or "/usr/local/bin/lecoo-ctrl"
STATE = os.environ.get("LECOO_STATE_FILE", "/var/lib/lecoo-control/daemon_state.bin")
SYS = os.environ.get("LECOO_SYSFS", "/sys")
IPC_SOCKET = os.environ.get("LECOO_IPC_SOCKET", "@lecoo_ctl_daemon")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MAX_FRAME = 1024 * 1024


class ProtocolError(Exception):
    pass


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


def parse_settings_dict(d):
    if not isinstance(d, dict):
        return {}
    out = {}

    def tag(v):
        return v.get("t") if isinstance(v, dict) else v

    try:
        if d.get("power_profile") is not None:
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
        if d.get("keyboard_backlight") is not None:
            out["kbd"] = str(tag(d.get("keyboard_backlight")))[:16]
        led = d.get("led_mode")
        if isinstance(led, dict):
            out["led"] = str(led.get("t", ""))[:16]
            if led.get("t") == "Custom":
                out["led_pwm"] = clamp(int(led.get("c", 0)), 0, 255)
    except (TypeError, ValueError):
        pass
    return out


def read_settings():
    try:
        with open(STATE, "rb") as f:
            d = json.loads(f.read(65536))
    except (OSError, ValueError):
        return {}
    return parse_settings_dict(d)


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


def read_sysfs(out):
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


def format_eta(mins):
    return f"{mins}m" if mins < 60 else f"{mins // 60}h {mins % 60:02d}m"


class LecooIpc:
    """Persistent Unix-socket client for lecoo-ec-daemon (protocol v1)."""

    def __init__(self, address=None):
        self.address = address or IPC_SOCKET
        self.sock = None
        self.hram = None

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self.hram = None

    def _recv_exact(self, n):
        chunks = []
        got = 0
        while got < n:
            chunk = self.sock.recv(n - got)
            if not chunk:
                raise ConnectionError("peer closed")
            chunks.append(chunk)
            got += len(chunk)
        return b"".join(chunks)

    def connect(self):
        self.close()
        addr = "\0" + self.address[1:] if self.address.startswith("@") else self.address
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2.0)
        try:
            s.connect(addr)
            s.sendall(b"LCC\x01\x00")
            self.sock = s
            hs = self._recv_exact(5)
        except Exception:
            try:
                s.close()
            except OSError:
                pass
            self.sock = None
            raise
        if hs[:3] == b"ERR":
            self.close()
            raise ProtocolError("IPC protocol mismatch")
        if hs[:3] != b"OKK":
            self.close()
            raise ProtocolError("invalid IPC handshake")
        info = self.request({"t": "GetSystemState"})
        if isinstance(info, dict) and info.get("t") == "SystemInfo" and isinstance(info.get("c"), dict):
            off = info["c"].get("hram_offset")
            if isinstance(off, int):
                self.hram = off

    def ensure(self):
        if self.sock is None:
            self.connect()

    def request(self, payload):
        self.ensure()
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if len(data) > MAX_FRAME:
            raise ProtocolError("request too large")
        self.sock.sendall(struct.pack("<I", len(data)) + data)
        length = struct.unpack("<I", self._recv_exact(4))[0]
        if length > MAX_FRAME:
            raise ProtocolError("response too large")
        body = self._recv_exact(length)
        return json.loads(body.decode("utf-8"))

    def read_ec_byte(self, addr):
        r = self.request({"t": "DaemonCommand", "c": {"Read": int(addr)}})
        if isinstance(r, dict) and r.get("t") == "Byte" and isinstance(r.get("c"), int):
            return r["c"]
        return None


def base_out(fast):
    return {
        "daemon_ok": True,
        "fast": fast,
        "ctrl": CTRL if re.fullmatch(r"[\w/.\-]+", CTRL) else "lecoo-ctrl",
    }


def collect_ipc(client, fast):
    client.ensure()
    out = base_out(fast)
    b = board()
    out["board"] = b
    n155a = b.startswith("N155A") and client.hram is not None

    r_set = client.request({"t": "DaemonCommand", "c": "GetSettings"})
    if isinstance(r_set, dict) and r_set.get("t") == "Settings":
        out.update(parse_settings_dict(r_set.get("c")))
    else:
        out.update(read_settings())

    r_t = client.request({"t": "GetTemperatures"})
    if isinstance(r_t, dict) and r_t.get("t") == "Temps" and isinstance(r_t.get("c"), dict):
        tc = r_t["c"]
        if isinstance(tc.get("cpu_c"), int):
            out["cpu_t"] = clamp(tc["cpu_c"], 0, 125)
        if isinstance(tc.get("sys_c"), int):
            out["sys_t"] = clamp(tc["sys_c"], 0, 125)

    if n155a:
        v = client.read_ec_byte(client.hram + 0x72)
        if v is not None and 1 <= v <= 125:
            out["vrm_t"] = v

    if not fast:
        r_f = client.request({"t": "GetFansRPM"})
        if isinstance(r_f, dict) and r_f.get("t") == "FanRpm" and isinstance(r_f.get("c"), dict):
            fc = r_f["c"]
            if isinstance(fc.get("cpu"), int) and isinstance(fc.get("gpu"), int):
                out["fan_rpm"] = [clamp(fc["cpu"], 0, 9000), clamp(fc["gpu"], 0, 9000)]

        r_b = client.request({"t": "GetBatteryInfo"})
        if isinstance(r_b, dict) and r_b.get("t") == "BatteryInfo" and isinstance(r_b.get("c"), dict):
            bi = r_b["c"]
            cur = int(bi.get("current_ma", 0))
            volt_mv = int(bi.get("voltage_mv", 0))
            rem = int(bi.get("remaining_mah", 0))
            full = int(bi.get("full_mah", 0))
            design = int(bi.get("design_mah", 0))
            design_mv = int(bi.get("design_mv", 0))

            if cur > 0:
                out["state"] = "Charging"
            elif cur < 0:
                out["state"] = "Discharging"
            else:
                out["state"] = "On AC, not charging"

            if cur != 0:
                out["power_w"] = round(clamp(cur * volt_mv / 1e6, -200, 200), 1)
            if full > 0:
                out["pct"] = round(clamp(rem * 100.0 / full, 0, 100), 1)
            out["rem_wh"] = round(clamp(rem * design_mv / 1e6, 0, 500), 1)
            out["full_wh"] = round(clamp(full * design_mv / 1e6, 0, 500), 1)
            if design > 0:
                out["health"] = round(clamp(full * 100.0 / design, 0, 150), 1)
            out["cycles"] = clamp(int(bi.get("cycles", 0)), 0, 100000)

            stop_pct = 100
            if cur >= 0:
                r_ch = client.request({"t": "GetChargeStatus"})
                if isinstance(r_ch, dict) and r_ch.get("t") == "ChargeStatus" and isinstance(r_ch.get("c"), dict):
                    cs = r_ch["c"]
                    eff = cs.get("effective")
                    if isinstance(eff, dict):
                        et = eff.get("t")
                        ec = eff.get("c")
                        if et == "Preserve" and isinstance(ec, dict):
                            stop_pct = int(ec.get("max", 100))
                            if "charge_max" not in out:
                                out["charge"] = "Preserve"
                                out["charge_min"] = clamp(int(ec.get("min", 0)), 0, 100)
                                out["charge_max"] = clamp(stop_pct, 0, 100)
                        elif et == "Preserve" and isinstance(cs.get("thresholds"), list) and len(cs["thresholds"]) == 2:
                            stop_pct = int(cs["thresholds"][1])
                            if "charge_max" not in out:
                                out["charge"] = "Preserve"
                                out["charge_min"] = clamp(int(cs["thresholds"][0]), 0, 100)
                                out["charge_max"] = clamp(stop_pct, 0, 100)

            if cur != 0:
                left = rem if cur < 0 else (full * stop_pct // 100 - rem)
                if left > 0:
                    mins = (left * 60) // abs(cur)
                    out["eta"] = format_eta(mins)[:12]

        if n155a:
            v = client.read_ec_byte(client.hram + 0x6A)
            if v is not None and 1 <= v <= 125:
                out["bat_t"] = v
            hi = client.read_ec_byte(client.hram + 0xB4)
            lo = client.read_ec_byte(client.hram + 0xB5)
            if hi is not None and lo is not None:
                out["charger_w"] = clamp(round(((hi << 8) | lo) * 20 / 1000), 0, 240)

        read_sysfs(out)

    return out


def ec_byte_cli(hram, off):
    """One byte of the N155A embedded controller, through `lecoo-ctrl read`."""
    txt = ctrl("read", hex(hram + off), "1")
    v = grab(txt or "", r"=\s*0x[0-9A-Fa-f]+ \((\d+)\)", int)
    return v if v is not None and 1 <= v <= 125 else None


def collect_cli(fast):
    out = base_out(fast)
    out.update(read_settings())

    info = ctrl("info")
    if info is None:
        out["daemon_ok"] = False
        return out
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
        v = ec_byte_cli(hram, 0x72)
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
            v = ec_byte_cli(hram, 0x6A)
            if v is not None:
                out["bat_t"] = v
            pda = ctrl("read", hex(hram + 0xB4), "2")
            m = re.search(r":\s*([0-9A-Fa-f]{2}) ([0-9A-Fa-f]{2})", pda or "")
            if m:
                out["charger_w"] = clamp(round(int(m.group(1) + m.group(2), 16) * 20 / 1000), 0, 240)

        read_sysfs(out)

    return out


def use_cli_only():
    return bool(os.environ.get("LECOO_CTRL_BIN")) and not os.environ.get("LECOO_IPC_SOCKET")


def emit(obj):
    print(json.dumps(obj, ensure_ascii=True, separators=(",", ":")), flush=True)


def run_once(fast):
    if use_cli_only():
        emit(collect_cli(fast))
        return
    client = LecooIpc()
    try:
        emit(collect_ipc(client, fast))
    except ProtocolError:
        client.close()
        emit(collect_cli(fast))
    except (OSError, ValueError):
        client.close()
        emit({"daemon_ok": False, "fast": fast})
    finally:
        client.close()


def run_watch():
    client = LecooIpc()
    cli_fallback = use_cli_only()
    fast = True
    interval = 3.0
    next_poll = 0.0

    try:
        while True:
            now = time.monotonic()
            if now >= next_poll:
                if cli_fallback:
                    emit(collect_cli(fast))
                else:
                    try:
                        emit(collect_ipc(client, fast))
                    except ProtocolError:
                        client.close()
                        cli_fallback = True
                        emit(collect_cli(fast))
                    except (OSError, ValueError):
                        client.close()
                        emit({"daemon_ok": False, "fast": fast})
                next_poll = time.monotonic() + interval

            wait_s = max(0.05, next_poll - time.monotonic())
            readable, _, _ = select.select([sys.stdin], [], [], wait_s)
            if not readable:
                continue
            line = sys.stdin.readline()
            if line == "":
                break
            cmd = line.strip()
            if cmd == "open":
                fast = False
                interval = 2.0
                next_poll = 0.0
            elif cmd == "closed_fast":
                fast = True
                interval = 3.0
                next_poll = 0.0
            elif cmd == "closed_slow":
                fast = True
                interval = 15.0
                next_poll = 0.0
            elif cmd == "poll":
                next_poll = 0.0
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        client.close()


def main():
    args = sys.argv[1:]
    if args == ["--watch"]:
        run_watch()
    elif args in ([], ["--fast"]):
        run_once(bool(args))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        emit({"daemon_ok": False})
