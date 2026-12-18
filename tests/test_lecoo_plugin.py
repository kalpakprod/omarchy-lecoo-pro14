#!/usr/bin/env python3
"""Checks for the plugin's state script and Model.js. Needs python3 and node. Run: python3 tests/test_lecoo_plugin.py"""
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "lecoo-state.py")
MODEL = os.path.join(ROOT, "Model.js")

INFO = "Controller: IT5571 (Rev 07)\nHRAM Offset: 0x0400\nDaemon Version: 0.6.0\n"
TEMPS = "🌡️ Temperatures:\n   CPU: 94 °C\n   System: 58 °C\n"
FANS = "⚙️ Fan Speeds:\n   CPU: 6594 RPM\n   GPU: 6514 RPM\n"
BATTERY = """🔋 Battery:
   State:      Charging
   Power:      +25.9 W (+1616 mA)
   Until Full: ~52m
   Voltage:    16.02 V (~4.01 V/cell)
   Charge:     2756 / 5200 mAh (53.0%)
   Energy:     42.4 / 80.1 Wh
   Health:     100.0%
   Cycles:     108
   Limit:      55% .. 60%
"""
SETTINGS = {"keyboard_backlight": {"t": "Low"}, "led_mode": {"t": "Custom", "c": 5}, "power_profile": "Performance",
            "charge": {"t": "Preserve", "c": {"min": 55, "max": 60}},
            "fan_mode_cpu": {"t": "Custom", "c": 400}, "fan_mode_gpu": {"t": "Full"}}

FAKE_CTRL = r'''#!/bin/sh
case "$1" in
  info) cat <<'EOF'
@INFO@EOF
  ;;
  temps) cat <<'EOF'
@TEMPS@EOF
  ;;
  fans) cat <<'EOF'
@FANS@EOF
  ;;
  battery) cat <<'EOF'
@BATTERY@EOF
  ;;
  read)
    case "$2" in
      0x472) echo "0x0472 = 0x51 (81)";;
      0x46a) echo "0x046A = 0x28 (40)";;
      0x4b4) echo "0x04B4: 13 88";;
      *) exit 1;;
    esac;;
  *) exit 1;;
esac
'''


def make_sysfs(tmp, with_sysfs=True):
    sysfs = os.path.join(tmp, "sys")
    if with_sysfs:
        for n, (name, files) in enumerate((("spd5118", {"temp1_input": "58000"}), ("spd5118", {"temp1_input": "68750"}),
                                           ("amdgpu", {"power1_average": "42357000"}))):
            d = os.path.join(sysfs, "class/hwmon", "hwmon%d" % n)
            os.makedirs(d)
            open(os.path.join(d, "name"), "w").write(name + "\n")
            for k, v in files.items():
                open(os.path.join(d, k), "w").write(v + "\n")
        ps = os.path.join(sysfs, "class/power_supply/ADP1")
        os.makedirs(ps)
        open(os.path.join(ps, "type"), "w").write("Mains\n")
        open(os.path.join(ps, "online"), "w").write("1\n")
    return sysfs


def make_env(tmp, board="N155A Motherboard", ctrl_ok=True, with_sysfs=True):
    ctrl = os.path.join(tmp, "lecoo-ctrl")
    body = FAKE_CTRL.replace("@INFO@", INFO).replace("@TEMPS@", TEMPS).replace("@FANS@", FANS).replace("@BATTERY@", BATTERY)
    with open(ctrl, "w") as f:
        f.write(body if ctrl_ok else "#!/bin/sh\nexit 1\n")
    os.chmod(ctrl, 0o755)
    state = os.path.join(tmp, "state.json")
    with open(state, "w") as f:
        json.dump(SETTINGS, f)
    sysfs = make_sysfs(tmp, with_sysfs=with_sysfs)
    env = dict(os.environ, LECOO_CTRL_BIN=ctrl, LECOO_STATE_FILE=state, LECOO_DMI_BOARD=board, LECOO_SYSFS=sysfs)
    env.pop("LECOO_IPC_SOCKET", None)
    return env


class MockIpcServer:
    def __init__(self, sock_path, current_ma=1616):
        self.sock_path = sock_path
        self.current_ma = current_ma
        self.accept_count = 0
        self.stop_event = threading.Event()
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(sock_path)
        self.srv.listen(4)
        self.srv.settimeout(0.2)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=2)
        try:
            self.srv.close()
        except OSError:
            pass

    def _recv_exact(self, conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def _send_msg(self, conn, obj):
        data = json.dumps(obj).encode("utf-8")
        conn.sendall(struct.pack("<I", len(data)) + data)

    def _handle_req(self, req):
        t = req.get("t")
        if t == "GetSystemState":
            return {"t": "SystemInfo", "c": {"chip": "IT5571", "revision": "07", "hram_offset": 0x0400, "daemon_version": "0.6.0"}}
        if t == "GetTemperatures":
            return {"t": "Temps", "c": {"cpu_c": 71, "sys_c": 48}}
        if t == "GetFansRPM":
            return {"t": "FanRpm", "c": {"cpu": 4473, "gpu": 4739}}
        if t == "GetBatteryInfo":
            return {"t": "BatteryInfo", "c": {
                "design_mah": 5200, "design_mv": 15400, "full_mah": 5200,
                "remaining_mah": 2756 if self.current_ma > 0 else 3120,
                "voltage_mv": 16020 if self.current_ma > 0 else 15776,
                "cycles": 109, "current_ma": self.current_ma, "cells": 4,
            }}
        if t == "GetChargeStatus":
            return {"t": "ChargeStatus", "c": {
                "desired": {"t": "Preserve", "c": {"min": 55, "max": 60}},
                "effective": {"t": "Preserve", "c": {"min": 55, "max": 60}},
                "soc": 60, "thresholds": [55, 60],
            }}
        if t == "DaemonCommand":
            c = req.get("c")
            if c == "GetSettings":
                return {"t": "Settings", "c": {
                    "keyboard_backlight": {"t": "Low"},
                    "led_mode": {"t": "Custom", "c": 5},
                    "power_profile": "Performance",
                    "charge": {"t": "Preserve", "c": {"min": 55, "max": 60}},
                    "fan_mode_cpu": {"t": "Auto"},
                    "fan_mode_gpu": {"t": "Auto"},
                }}
            if isinstance(c, dict) and "Read" in c:
                vals = {0x0472: 69, 0x046A: 34, 0x04B4: 0x13, 0x04B5: 0x88}
                return {"t": "Byte", "c": vals.get(c["Read"], 0)}
        return {"t": "Success"}

    def _serve(self):
        while not self.stop_event.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.accept_count += 1
            conn.settimeout(2.0)
            try:
                hs = self._recv_exact(conn, 5)
                if hs != b"LCC\x01\x00":
                    continue
                conn.sendall(b"OKKCE")
                while not self.stop_event.is_set():
                    hdr = self._recv_exact(conn, 4)
                    if not hdr:
                        break
                    n = struct.unpack("<I", hdr)[0]
                    body = self._recv_exact(conn, n)
                    if not body:
                        break
                    req = json.loads(body.decode("utf-8"))
                    self._send_msg(conn, self._handle_req(req))
            except (OSError, ValueError):
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass


def run_state(env, *args):
    r = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert len(lines) == 1
    return json.loads(lines[0])


def node(js):
    src = open(MODEL).read().replace(".pragma library", "")
    r = subprocess.run(["node", "-e", src + "\n" + js], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


class StateScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_n155a_full_cli_fallback(self):
        d = run_state(make_env(self.tmp))
        self.assertFalse(d["fast"])
        self.assertEqual((d["cpu_t"], d["sys_t"], d["vrm_t"], d["bat_t"], d["charger_w"]), (94, 58, 81, 40, 100))
        self.assertEqual((d["ram_t"], d["sock_w"], d["ac"]), ([58, 68], 42.4, True))
        self.assertEqual(d["fan_rpm"], [6594, 6514])
        self.assertEqual((d["state"], d["pct"], d["health"], d["cycles"], d["eta"]), ("Charging", 53.0, 100.0, 108, "52m"))
        self.assertEqual((d["charge_min"], d["charge_max"], d["power"], d["fan_cpu_duty"]), (55, 60, "Performance", 165))

    def test_other_board_has_no_n155a_sensors(self):
        d = run_state(make_env(self.tmp, board="N161A Motherboard"))
        for key in ("vrm_t", "bat_t", "charger_w"):
            self.assertNotIn(key, d)
        self.assertEqual(d["cpu_t"], 94)

    def test_no_sysfs_sensors(self):
        d = run_state(make_env(self.tmp, with_sysfs=False))
        for key in ("ram_t", "sock_w", "ac"):
            self.assertNotIn(key, d)
        self.assertTrue(d["daemon_ok"])

    def test_control_center_missing(self):
        d = run_state(make_env(self.tmp, ctrl_ok=False))
        self.assertFalse(d["daemon_ok"])

    def test_fast_mode(self):
        d = run_state(make_env(self.tmp), "--fast")
        self.assertTrue(d["fast"])
        self.assertEqual((d["cpu_t"], d["vrm_t"]), (94, 81))
        for key in ("fan_rpm", "cycles", "ram_t"):
            self.assertNotIn(key, d)

    def test_ipc_full_charging_and_idle(self):
        sock_path = os.path.join(self.tmp, "lecoo.sock")
        sysfs = make_sysfs(self.tmp)
        env = dict(os.environ, LECOO_IPC_SOCKET=sock_path, LECOO_DMI_BOARD="N155A Motherboard", LECOO_SYSFS=sysfs)
        srv = MockIpcServer(sock_path, current_ma=1616)
        try:
            d = run_state(env)
            self.assertTrue(d["daemon_ok"])
            self.assertFalse(d["fast"])
            self.assertEqual((d["cpu_t"], d["sys_t"], d["vrm_t"], d["bat_t"], d["charger_w"]), (71, 48, 69, 34, 100))
            self.assertEqual(d["fan_rpm"], [4473, 4739])
            self.assertEqual(d["state"], "Charging")
            self.assertAlmostEqual(d["power_w"], 25.9, places=1)
            self.assertIn("eta", d)

            srv.current_ma = 0
            d_idle = run_state(env)
            self.assertEqual(d_idle["state"], "On AC, not charging")
            self.assertNotIn("power_w", d_idle)
            self.assertNotIn("eta", d_idle)
        finally:
            srv.close()

    def test_ipc_watch_uses_single_persistent_connection(self):
        sock_path = os.path.join(self.tmp, "watch.sock")
        sysfs = make_sysfs(self.tmp)
        env = dict(os.environ, LECOO_IPC_SOCKET=sock_path, LECOO_DMI_BOARD="N155A Motherboard", LECOO_SYSFS=sysfs)
        srv = MockIpcServer(sock_path, current_ma=0)
        try:
            p = subprocess.Popen(
                [sys.executable, SCRIPT, "--watch"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
            )
            lines = []
            # Initial fast reading
            lines.append(json.loads(p.stdout.readline()))
            for cmd in ("open\n", "poll\n", "closed_fast\n", "poll\n"):
                p.stdin.write(cmd)
                p.stdin.flush()
                lines.append(json.loads(p.stdout.readline()))
            p.stdin.close()
            rc = p.wait(timeout=3)
            self.assertEqual(rc, 0)
            self.assertEqual(len(lines), 5)
            self.assertTrue(lines[0]["fast"])
            self.assertFalse(lines[1]["fast"])
            self.assertFalse(lines[2]["fast"])
            self.assertTrue(lines[3]["fast"])
            self.assertEqual(srv.accept_count, 1)
        finally:
            srv.close()

    def test_ipc_offline(self):
        sock_path = os.path.join(self.tmp, "missing.sock")
        env = dict(os.environ, LECOO_IPC_SOCKET=sock_path, LECOO_DMI_BOARD="N155A Motherboard")
        d = run_state(env)
        self.assertFalse(d["daemon_ok"])

    def test_no_private_dependencies(self):
        src = open(SCRIPT).read() + open(os.path.join(ROOT, "Panel.qml")).read()
        self.assertNotIn("prochot", src)
        self.assertNotIn("fan-boost", src)


class Model(unittest.TestCase):
    def test_sanitize_and_clamps(self):
        out = node("console.log(JSON.stringify(sanitizeText(\"<img src='https://e/x'><b>hi</b>\\n\")))")
        self.assertNotIn("<", out)
        self.assertNotIn(">", out)
        d = node("console.log(JSON.stringify(parseState(JSON.stringify({cpu_t:900,fan_rpm:[99999,1],fan_gpu_duty:220,power:'<b>',ctrl:'x; rm'}))))")
        self.assertEqual((d["cpu_t"], d["fan_rpm"], d["fan_gpu_duty"], d["power"]), (125, [9000, 1], 165, "b"))
        self.assertNotIn("ctrl", d)
        self.assertFalse(node("console.log(JSON.stringify(parseState('garbage')))")["daemon_ok"])

    def test_merge_state_clears_stale_fields(self):
        js = """
        var prev = {daemon_ok:true, fast:false, pct:60, power_w:28.2, eta:'25m', fan_rpm:[4473,4739], fan_cpu:'Custom', fan_cpu_duty:140, sock_w:38};
        var fullIdle = parseState(JSON.stringify({daemon_ok:true, fast:false, pct:60, state:'On AC, not charging', fan_cpu:'Auto', fan_gpu:'Auto', ac:true}));
        var afterFull = mergeState(prev, fullIdle);
        var fastAuto = parseState(JSON.stringify({daemon_ok:true, fast:true, cpu_t:70, fan_cpu:'Auto', fan_gpu:'Auto', ac:true}));
        var afterFast = mergeState(prev, fastAuto);
        console.log(JSON.stringify({
          fullHasPower: 'power_w' in afterFull,
          fullHasEta: 'eta' in afterFull,
          fullHasDuty: 'fan_cpu_duty' in afterFull,
          fastKeptRpm: 'fan_rpm' in afterFast,
          fastKeptPower: 'power_w' in afterFast,
          fastClearedDuty: !('fan_cpu_duty' in afterFast)
        }));
        """
        r = node(js)
        self.assertFalse(r["fullHasPower"])
        self.assertFalse(r["fullHasEta"])
        self.assertFalse(r["fullHasDuty"])
        self.assertTrue(r["fastKeptRpm"])
        self.assertTrue(r["fastKeptPower"])
        self.assertTrue(r["fastClearedDuty"])

    def test_presets_fan_and_manual_duty_clamp(self):
        js = ("console.log(JSON.stringify(["
              "chargePresetId({charge:'Full'}),"
              "chargePresetId({charge:'Preserve',charge_min:55,charge_max:60}),"
              "chargeLimitFraction({charge:'Preserve',charge_max:60}),"
              "fanModeId({fan_cpu:'Auto',fan_gpu:'Full'}),"
              "fanModeId({fan_cpu:'Auto',fan_gpu:'Custom'}),"
              "fanDuty({fan_cpu_duty:220}),"
              "clampManualDuty(0),"
              "clampManualDuty(157),"
              "clampManualDuty(158),"
              "clampManualDuty(220)"
              "]))")
        self.assertEqual(node(js), ["full", "lifespan", 0.6, "full", "custom", 165, 40, 155, 160, 165])

    def test_auto_boost_debounce_emergency_and_cooldown(self):
        js = """
        var s = resetBoostState(), log = [];
        var cfg = {cpuOn:95, vrmOn:78, cpuHotMs:6000, vrmHotMs:4000, coolHoldMs:8000};
        function step(t, cpu, vrm, mode, pinned) {
          s = stepAutoBoost(s, t, cpu, vrm, mode, pinned, cfg);
          log.push(s.action);
        }
        step(0, 95, 70, 'auto', false);       // nowMs=0 spike starts
        step(3000, 95, 70, 'auto', false);    // 3s < 6s: ignored
        step(6000, 95, 70, 'auto', false);    // 6s: triggers full!
        step(9000, 88, 70, 'full', false);    // still > 87°C: stays
        step(12000, 85, 70, 'full', false);   // cool starts
        step(16000, 85, 70, 'full', false);   // 4s < 8s: stays
        step(18000, 89, 70, 'full', false);   // warm again: resets cool timer
        step(21000, 85, 70, 'full', false);   // cool restarts
        step(29000, 85, 70, 'full', false);   // 8s cool: returns to auto!
        step(32000, 70, 78, 'auto', false);   // VRM hot starts
        step(36000, 70, 78, 'auto', false);   // 4s VRM: triggers full!
        step(39000, 70, 70, 'auto', false);   // externally switched to auto -> sync down
        step(42000, 70, 81, 'auto', false);   // VRM emergency 81°C: immediate full!
        console.log(JSON.stringify(log));
        """
        self.assertEqual(node(js), ["", "", "full", "", "", "", "", "", "auto", "", "full", "", "full"])

    def test_auto_boost_respects_user_pin_and_self_heals(self):
        js = """
        var cfg = {cpuOn:95, vrmOn:78, cpuHotMs:6000, vrmHotMs:4000, coolHoldMs:8000};
        // User pinned Full or Manual: never touch
        var p1 = stepAutoBoost(resetBoostState(), 0, 60, 60, 'full', true, cfg);
        var p2 = stepAutoBoost(p1, 30000, 60, 60, 'full', true, cfg);
        // External custom mode (unpinned): do not fight
        var c1 = stepAutoBoost(resetBoostState(), 0, 99, 82, 'custom', false, cfg);
        // Leftover unpinned Full after restart: self-heals back to auto after 8s cool
        var h1 = stepAutoBoost(resetBoostState(), 0, 65, 65, 'full', false, cfg);
        var h2 = stepAutoBoost(h1, 8000, 65, 65, 'full', false, cfg);
        // Works without VRM sensor
        var n1 = stepAutoBoost(resetBoostState(), 0, 99, undefined, 'auto', false, cfg);
        var n2 = stepAutoBoost(n1, 1000, 70, undefined, 'full', false, cfg);
        var n3 = stepAutoBoost(n2, 9000, 70, undefined, 'full', false, cfg);
        console.log(JSON.stringify([p1.action, p2.action, c1.action, h1.action, h2.action, n1.action, n2.action, n3.action]));
        """
        self.assertEqual(node(js), ["", "", "", "", "auto", "full", "", "auto"])

    def test_board_code_and_low_auto_off(self):
        js = ("console.log(JSON.stringify([boardCode({board:'N155A Motherboard'}),boardCode({board:'N161A Motherboard'}),boardCode({}),"
              "hasLowAutoOff({board:'N155A Motherboard'}),hasLowAutoOff({board:'N155C'}),hasLowAutoOff({board:'N155D'}),hasLowAutoOff({board:'N161A'})]))")
        self.assertEqual(node(js), ["N155A", "N161A", "", True, True, False, False])


if __name__ == "__main__":
    unittest.main()
