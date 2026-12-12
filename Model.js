.pragma library

function clamp(v, lo, hi) {
  v = Number(v)
  if (!isFinite(v)) return lo
  return Math.max(lo, Math.min(hi, v))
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
  var out = { daemon_ok: d.daemon_ok !== false, ac: d.ac === true }
  if (typeof d.ctrl === "string" && /^[\w\/.\-]+$/.test(d.ctrl)) out.ctrl = d.ctrl
  var temps = ["cpu_t", "vrm_t", "sys_t", "bat_t"]
  for (var i = 0; i < temps.length; i++)
    if (d[temps[i]] !== undefined) out[temps[i]] = clamp(d[temps[i]], 0, 125)
  if (d.ram_t && d.ram_t.length === 2) out.ram_t = [clamp(d.ram_t[0], 0, 125), clamp(d.ram_t[1], 0, 125)]
  if (d.fan_rpm && d.fan_rpm.length === 2) out.fan_rpm = [clamp(d.fan_rpm[0], 0, 9000), clamp(d.fan_rpm[1], 0, 9000)]
  var nums = { sock_w: [0, 200], charger_w: [0, 240], pct: [0, 100], power_w: [-200, 200], rem_wh: [0, 500],
               full_wh: [0, 500], health: [0, 150], cycles: [0, 100000], cell_v: [0, 10], clk: [0, 7000],
               charge_min: [0, 100], charge_max: [0, 100], fan_cpu_duty: [0, 165], led_pwm: [0, 255] }
  for (var k in nums) if (d[k] !== undefined) out[k] = clamp(d[k], nums[k][0], nums[k][1])
  var strs = ["state", "eta", "power", "charge", "fan_cpu", "fan_gpu", "kbd", "led", "board"]
  for (var j = 0; j < strs.length; j++) if (d[strs[j]] !== undefined) out[strs[j]] = sanitizeText(d[strs[j]])
  return out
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
  if (s.fan_cpu === "Full") return "full"
  if (s.fan_cpu === "Custom") return "custom"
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
function band(cpu, vrm) {
  if ((vrm !== undefined && vrm >= 81) || (cpu !== undefined && cpu >= 90)) return 2
  if ((vrm !== undefined && vrm >= 76) || (cpu !== undefined && cpu >= 85)) return 1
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

// Fan auto-boost. Full speed from `cpuOn` (or `vrmOn` where that sensor exists); back to auto only after
// `holdMs` below `cpuOn - 10` and `vrmOn - 5`, so the fans do not hunt. Returns the next state and the
// action to take ("full", "auto" or "").
function stepAutoBoost(boosted, coolSinceMs, nowMs, cpu, vrm, cpuOn, vrmOn, holdMs) {
  var hot = (cpu !== undefined && cpu >= cpuOn) || (vrm !== undefined && vrm >= vrmOn)
  var cool = (cpu === undefined || cpu <= cpuOn - 10) && (vrm === undefined || vrm <= vrmOn - 5)
  if (!boosted) return hot ? { boosted: true, coolSinceMs: 0, action: "full" } : { boosted: false, coolSinceMs: 0, action: "" }
  if (!cool) return { boosted: true, coolSinceMs: 0, action: "" }
  var since = coolSinceMs > 0 ? coolSinceMs : nowMs
  if (nowMs - since >= holdMs) return { boosted: false, coolSinceMs: 0, action: "auto" }
  return { boosted: true, coolSinceMs: since, action: "" }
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
