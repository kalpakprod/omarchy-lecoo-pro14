.pragma library

var MIN_MANUAL_DUTY = 40

function clamp(v, lo, hi) {
  v = Number(v)
  if (!isFinite(v)) return lo
  return Math.max(lo, Math.min(hi, v))
}

function clampManualDuty(v) {
  v = Number(v)
  if (!isFinite(v)) return MIN_MANUAL_DUTY
  return clamp(Math.round(v / 5) * 5, MIN_MANUAL_DUTY, 165)
}

// Text from files or commands never reaches a Text sink with markup in it.
function sanitizeText(s) {
  return String(s === undefined || s === null ? "" : s)
    .replace(/[\u0000-\u001f\u007f]/g, " ")
    .replace(/[<>&]/g, "")
    .slice(0, 80)
}

function parseState(raw) {
  var d
  try { d = JSON.parse(String(raw || "{}")) } catch (e) { return { daemon_ok: false } }
  if (!d || typeof d !== "object") return { daemon_ok: false }
  var out = { daemon_ok: d.daemon_ok !== false, ac: d.ac === true, fast: d.fast === true }
  if (typeof d.ctrl === "string" && /^[\w\/.\-]+$/.test(d.ctrl)) out.ctrl = d.ctrl
  var temps = ["cpu_t", "vrm_t", "sys_t", "bat_t"]
  for (var i = 0; i < temps.length; i++)
    if (d[temps[i]] !== undefined) out[temps[i]] = clamp(d[temps[i]], 0, 125)
  if (d.ram_t && d.ram_t.length === 2) out.ram_t = [clamp(d.ram_t[0], 0, 125), clamp(d.ram_t[1], 0, 125)]
  if (d.fan_rpm && d.fan_rpm.length === 2) out.fan_rpm = [clamp(d.fan_rpm[0], 0, 9000), clamp(d.fan_rpm[1], 0, 9000)]
  var nums = { sock_w: [0, 200], charger_w: [0, 240], pct: [0, 100], power_w: [-200, 200], rem_wh: [0, 500],
               full_wh: [0, 500], health: [0, 150], cycles: [0, 100000], cell_v: [0, 10], clk: [0, 7000],
               charge_min: [0, 100], charge_max: [0, 100], fan_cpu_duty: [0, 165], fan_gpu_duty: [0, 165], led_pwm: [0, 255] }
  for (var k in nums) if (d[k] !== undefined) out[k] = clamp(d[k], nums[k][0], nums[k][1])
  var strs = ["state", "eta", "power", "charge", "fan_cpu", "fan_gpu", "kbd", "led", "board"]
  for (var j = 0; j < strs.length; j++) if (d[strs[j]] !== undefined) out[strs[j]] = sanitizeText(d[strs[j]])
  return out
}

// Merge a fresh reading onto the previous state.
// Full readings replace state wholesale so absent keys (e.g. power_w, eta when idle) clear immediately.
// Fast readings preserve full-only fields while clearing dependent fields that no longer apply.
function mergeState(prev, fresh) {
  if (!fresh || fresh.daemon_ok === false) return fresh || { daemon_ok: false }
  if (!fresh.fast) return fresh
  var merged = {}
  if (prev && typeof prev === "object") {
    for (var k in prev) merged[k] = prev[k]
  }
  for (var f in fresh) merged[f] = fresh[f]
  if (merged.fan_cpu !== "Custom") delete merged.fan_cpu_duty
  if (merged.fan_gpu !== "Custom") delete merged.fan_gpu_duty
  if (merged.charge !== "Preserve") {
    delete merged.charge_min
    delete merged.charge_max
  }
  if (merged.led !== "Custom") delete merged.led_pwm
  return merged
}

// What the charge setting is, as the id of a preset button.
function chargePresetId(s) {
  if (!s || s.charge === "Full") return "full"
  if (s.charge !== "Preserve") return ""
  var a = s.charge_min, b = s.charge_max
  if (a === 40 && b === 50) return "desk"
  if (a === 55 && b === 60) return "lifespan"
  if (a === 70 && b === 80) return "balanced"
  return "custom"
}

// Where the battery bar marks the limit, 0..1.
function chargeLimitFraction(s) {
  if (!s || s.charge !== "Preserve" || s.charge_max === undefined) return 0
  return clamp(s.charge_max, 0, 100) / 100
}

// Auto, full or custom. Turbo does not exist here: it wears the fan bearings.
function fanModeId(s) {
  if (!s) return "auto"
  if (s.fan_cpu === "Full" || s.fan_gpu === "Full") return "full"
  if (s.fan_cpu === "Custom" || s.fan_gpu === "Custom") return "custom"
  return "auto"
}

function fanDuty(s) {
  return s && s.fan_cpu_duty !== undefined ? clamp(s.fan_cpu_duty, 0, 165) : 100
}

function ledPresetId(s) {
  if (!s) return "auto"
  if (s.led === "Custom") return s.led_pwm <= 30 ? "dim" : "bright"
  if (s.led === "Animation") return "breath"
  return "auto"
}

function powerId(s) {
  var p = s && s.power
  return p === "Silent" ? "silent" : (p === "Performance" ? "perf" : "default")
}

function kbdId(s) {
  var k = s && s.kbd
  return k === "Off" ? "off" : (k === "Medium" ? "medium" : (k === "High" ? "high" : "low"))
}

// Thermal band of a reading: 0 fine, 1 warm, 2 hot.
function band(cpu, vrm, cpuOn, vrmOn) {
  var cHot = cpuOn === undefined ? 95 : cpuOn
  var vHot = vrmOn === undefined ? 78 : vrmOn
  if ((vrm !== undefined && vrm >= Math.min(81, vHot + 3)) || (cpu !== undefined && cpu >= cHot)) return 2
  if ((vrm !== undefined && vrm >= vHot) || (cpu !== undefined && cpu >= cHot - 5)) return 1
  return 0
}

// Keyboard cursor over the panel's rows. Returns the new { row, col }.
function moveCursor(counts, row, col, dx, dy) {
  var n = counts.length
  if (n === 0) return { row: 0, col: 0 }
  row = clamp(row, 0, n - 1)
  if (dy !== 0) {
    row = clamp(row + dy, 0, n - 1)
    return { row: row, col: clamp(col, 0, Math.max(0, counts[row] - 1)) }
  }
  return { row: row, col: clamp(col + dx, 0, Math.max(0, counts[row] - 1)) }
}

function resetBoostState() {
  return { boosted: false, cpuHotSinceMs: -1, vrmHotSinceMs: -1, coolSinceMs: -1, action: "" }
}

// Fan auto-boost with sustained-overheat debounce, emergency bypass, fast cooldown, and user-pin respect.
// Returns the next state object plus `action` ("full", "auto" or "").
function stepAutoBoost(state, nowMs, cpu, vrm, fanMode, userPinned, cfg) {
  cfg = cfg || {}
  var cpuOn = cfg.cpuOn === undefined ? 95 : cfg.cpuOn
  var vrmOn = cfg.vrmOn === undefined ? 78 : cfg.vrmOn
  var cpuOff = cfg.cpuOff === undefined ? cpuOn - 8 : cfg.cpuOff
  var vrmOff = cfg.vrmOff === undefined ? vrmOn - 4 : cfg.vrmOff
  var cpuHotMs = cfg.cpuHotMs === undefined ? 6000 : cfg.cpuHotMs
  var vrmHotMs = cfg.vrmHotMs === undefined ? 4000 : cfg.vrmHotMs
  var coolHoldMs = cfg.coolHoldMs === undefined ? 8000 : cfg.coolHoldMs

  if (userPinned) return resetBoostState()

  var s = {
    boosted: state ? state.boosted === true : false,
    cpuHotSinceMs: state && state.cpuHotSinceMs >= 0 ? state.cpuHotSinceMs : -1,
    vrmHotSinceMs: state && state.vrmHotSinceMs >= 0 ? state.vrmHotSinceMs : -1,
    coolSinceMs: state && state.coolSinceMs >= 0 ? state.coolSinceMs : -1,
    action: ""
  }

  // Self-heal a leftover unpinned Full state (e.g. after shell reload or crash).
  if (!s.boosted && fanMode === "full") {
    s.boosted = true
    s.coolSinceMs = -1
  }
  // Do not fight externally set Manual mode.
  if (!s.boosted && fanMode === "custom") return resetBoostState()
  // Sync down if externally switched away from Full.
  if (s.boosted && fanMode !== "full") {
    s.boosted = false
    s.coolSinceMs = -1
  }

  var cpuHot = cpu !== undefined && cpu >= cpuOn
  var vrmHot = vrm !== undefined && vrm >= vrmOn
  var emergency = (cpu !== undefined && cpu >= Math.max(99, cpuOn + 4)) || (vrm !== undefined && vrm >= 81)
  var cool = (cpu === undefined || cpu <= cpuOff) && (vrm === undefined || vrm <= vrmOff)

  if (!s.boosted) {
    s.coolSinceMs = -1
    s.cpuHotSinceMs = cpuHot ? (s.cpuHotSinceMs >= 0 ? s.cpuHotSinceMs : nowMs) : -1
    s.vrmHotSinceMs = vrmHot ? (s.vrmHotSinceMs >= 0 ? s.vrmHotSinceMs : nowMs) : -1
    if (emergency || (cpuHot && nowMs - s.cpuHotSinceMs >= cpuHotMs) || (vrmHot && nowMs - s.vrmHotSinceMs >= vrmHotMs)) {
      s.boosted = true
      s.cpuHotSinceMs = -1
      s.vrmHotSinceMs = -1
      s.action = "full"
    }
    return s
  }

  s.cpuHotSinceMs = -1
  s.vrmHotSinceMs = -1
  if (!cool) {
    s.coolSinceMs = -1
    return s
  }
  s.coolSinceMs = s.coolSinceMs >= 0 ? s.coolSinceMs : nowMs
  if (nowMs - s.coolSinceMs >= coolHoldMs) {
    s.boosted = false
    s.coolSinceMs = -1
    s.action = "auto"
  }
  return s
}

// Short board code from the DMI board name ("N155A Motherboard" -> "N155A").
function boardCode(s) {
  var m = /^(N\d+[A-Z0-9]*)/.exec(String((s && s.board) || ""))
  return m ? m[1] : ""
}

// On these boards the EC turns the "Low" backlight level off after 30 s without a key press.
function hasLowAutoOff(s) {
  var c = boardCode(s)
  return c === "N155A" || c === "N155C"
}
