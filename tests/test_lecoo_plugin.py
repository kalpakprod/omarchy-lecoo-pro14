#!/usr/bin/env python3
"""Checks for the plugin's state script and Model.js. Needs python3 and node. Run: python3 tests/test_lecoo_plugin.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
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


def make_env(tmp, board="N155A Motherboard", ctrl_ok=True, with_sysfs=True):
    ctrl = os.path.join(tmp, "lecoo-ctrl")
    body = FAKE_CTRL.replace("@INFO@", INFO).replace("@TEMPS@", TEMPS).replace("@FANS@", FANS).replace("@BATTERY@", BATTERY)
    with open(ctrl, "w") as f:
        f.write(body if ctrl_ok else "#!/bin/sh\nexit 1\n")
    os.chmod(ctrl, 0o755)
    state = os.path.join(tmp, "state.json")
    with open(state, "w") as f:
        json.dump(SETTINGS, f)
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
    return dict(os.environ, LECOO_CTRL_BIN=ctrl, LECOO_STATE_FILE=state, LECOO_DMI_BOARD=board, LECOO_SYSFS=sysfs)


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

    def test_n155a_full(self):
        d = run_state(make_env(self.tmp))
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
        self.assertEqual((d["cpu_t"], d["vrm_t"]), (94, 81))
        for key in ("fan_rpm", "cycles", "ram_t"):
            self.assertNotIn(key, d)

    def test_no_private_dependencies(self):
        src = open(SCRIPT).read() + open(os.path.join(ROOT, "Panel.qml")).read()
        self.assertNotIn("prochot", src)
        self.assertNotIn("fan-boost", src)


class Model(unittest.TestCase):
    def test_sanitize_and_clamps(self):
        out = node("console.log(JSON.stringify(sanitizeText(\"<img src='https://e/x'><b>hi</b>\\n\")))")
        self.assertNotIn("<", out)
        self.assertNotIn(">", out)
        d = node("console.log(JSON.stringify(parseState(JSON.stringify({cpu_t:900,fan_rpm:[99999,1],power:'<b>',ctrl:'x; rm'}))))")
        self.assertEqual((d["cpu_t"], d["fan_rpm"], d["power"]), (125, [9000, 1], "b"))
        self.assertNotIn("ctrl", d)
        self.assertFalse(node("console.log(JSON.stringify(parseState('garbage')))")["daemon_ok"])

    def test_presets_and_fan(self):
        js = ("console.log(JSON.stringify([chargePresetId({charge:'Full'}),"
              "chargePresetId({charge:'Preserve',charge_min:55,charge_max:60}),"
              "chargeLimitFraction({charge:'Preserve',charge_max:60}),"
              "fanModeId({fan_cpu:'Full'}),fanDuty({fan_cpu_duty:220})]))")
        self.assertEqual(node(js), ["full", "lifespan", 0.6, "full", 165])

    def test_auto_boost_lifecycle(self):
        js = """
        var s = {boosted:false, coolSinceMs:0}, log = [];
        function step(t, cpu, vrm) {
          s = stepAutoBoost(s.boosted, s.coolSinceMs, t, cpu, vrm, 90, 76, 30000);
          log.push(s.action);
        }
        step(0, 70, 60);          // cool: nothing
        step(3000, 91, 60);       // CPU hot: full
        step(6000, 85, 60);       // in the band: stays
        step(9000, 78, 60);       // cool starts
        step(20000, 78, 60);      // 11 s: stays
        step(25000, 88, 60);      // hot again: timer resets
        step(30000, 78, 60);      // cool again
        step(61000, 78, 60);      // 31 s cool: auto
        step(64000, 70, 77);      // power zone hot: full
        step(67000, 70, 72);      // vrm 72 > 71: stays
        console.log(JSON.stringify(log));
        """
        self.assertEqual(node(js), ["", "full", "", "", "", "", "", "auto", "full", ""])

    def test_boost_without_vrm_sensor(self):
        js = "console.log(JSON.stringify([stepAutoBoost(false,0,0,95,undefined,90,76,30000).action, stepAutoBoost(true,1,40000,70,undefined,90,76,30000).action]))"
        self.assertEqual(node(js), ["full", "auto"])

    def test_board_code_and_low_auto_off(self):
        js = ("console.log(JSON.stringify([boardCode({board:'N155A Motherboard'}),boardCode({board:'N161A Motherboard'}),boardCode({}),"
              "hasLowAutoOff({board:'N155A Motherboard'}),hasLowAutoOff({board:'N155C'}),hasLowAutoOff({board:'N155D'}),hasLowAutoOff({board:'N161A'})]))")
        self.assertEqual(node(js), ["N155A", "N161A", "", True, True, False, False])


if __name__ == "__main__":
    unittest.main()
