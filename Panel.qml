import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model

Panel {
  id: root
  moduleName: "kalpakprod.lecoo-pro14"
  ipcTarget: "kalpakprod.lecoo-pro14"
  manageIpc: false

  readonly property string pluginRoot: decodeURIComponent(String(Qt.resolvedUrl(".")))
    .replace(/^file:\/\//, "").replace(/\/$/, "")
  readonly property string stateScript: root.pluginRoot + "/scripts/lecoo-state.py"
  readonly property string ctrl: st.ctrl || "/usr/local/bin/lecoo-ctrl"

  readonly property color fg: root.bar ? root.bar.foreground : Commons.Color.foreground
  readonly property string fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
  readonly property color dim: Qt.darker(root.fg, 1.4)

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  // The newest reading, already clamped by Model.parseState.
  property var st: ({ daemon_ok: true })
  readonly property bool showLabel: setting("showLabel", false) === true

  // Fans go to full only on sustained overheating (6 s CPU / 4 s VRM, immediate emergency)
  // and return to auto after 8 s cool below the lower thresholds.
  readonly property bool autoBoost: setting("autoBoost", true) === true
  readonly property int boostCpuC: Model.clamp(setting("autoBoostCpuC", 95), 75, 100)
  readonly property int boostVrmC: Model.clamp(setting("autoBoostVrmC", 78), 65, 85)
  property var boostState: Model.resetBoostState()
  readonly property bool boostEngaged: root.boostState.boosted === true
  property bool userPinnedFans: false

  readonly property int band: Model.band(st.cpu_t, st.vrm_t, boostCpuC, boostVrmC)
  readonly property string fanId: Model.fanModeId(st)
  readonly property string chargeId: Model.chargePresetId(st)
  readonly property string powerIdNow: Model.powerId(st)
  readonly property string kbdIdNow: Model.kbdId(st)
  readonly property string ledIdNow: Model.ledPresetId(st)
  readonly property color bandColor: band === 2 ? Commons.Color.urgent : (band === 1 ? Commons.Color.warning : root.fg)
  readonly property bool charging: st.state === "Charging"

  readonly property string barGlyph: band > 0 || fanId !== "auto" ? "\u{F0210}"
    : (chargeId === "full" && st.ac === true ? "\u{F0085}" : "\u{F0322}")

  readonly property string statusText: {
    if (st.daemon_ok === false) return strings.t("statusOffline")
    if (band === 2) return strings.t("statusHot")
    if (boostEngaged) return strings.t("statusBoost")
    if (st.ac === false) return strings.t("statusDischarging")
    if (st.charge === "Preserve" && st.pct !== undefined && st.charge_max !== undefined && st.pct >= st.charge_max - 1)
      return strings.t("statusHolding").arg(Commons.I18n.formatNumber(st.charge_max))
    if (charging) return strings.t("statusCharging").arg(Commons.I18n.formatNumber(st.charge === "Preserve" ? st.charge_max : 100))
    return autoBoost ? strings.t("statusGuard") : strings.t("guardOff")
  }

  readonly property string titleText: {
    var code = Model.boardCode(st)
    if (!code) return strings.t("title")
    return /^N155/.test(code) ? strings.t("titleWithBoard").arg(code) : strings.t("titleOtherBoard").arg(code)
  }

  readonly property string chargerText: {
    if (st.ac === false) return strings.t("chargerNone")
    if (st.charger_w === undefined) return st.ac === true ? strings.t("chargerAc") : ""
    var w = Commons.I18n.formatNumber(st.charger_w)
    return st.charger_w < 100 ? strings.t("chargerHub").arg(w) : strings.t("chargerDirect").arg(w)
  }

  function deg(v) { return v === undefined ? "–" : Commons.I18n.formatNumber(v) + "°" }

  // ---- Rows of the keyboard cursor: [id, count] ----
  readonly property var rowIds: fanId === "custom" ? ["boost", "fans", "duty", "charge", "power", "kbd", "led"]
                                                   : ["boost", "fans", "charge", "power", "kbd", "led"]
  readonly property var rowCounts: fanId === "custom" ? [1, 3, 1, 4, 3, 4, 4] : [1, 3, 4, 3, 4, 4]
  property int cursorRow: 0
  property int cursorCol: 0
  property bool cursorActive: false

  function rowIs(id) { return rowIds[cursorRow] === id }
  function cursorOn(id, col) { return cursorActive && rowIs(id) && cursorCol === col }

  function move(dx, dy) {
    if (!cursorActive) { cursorActive = true; return }
    if (rowIs("duty") && dy === 0) { nudgeDuty(dx * 5); return }
    var next = Model.moveCursor(rowCounts, cursorRow, cursorCol, dx, dy)
    cursorRow = next.row
    cursorCol = next.col
  }

  function activate() {
    if (!cursorActive) return
    var id = rowIds[cursorRow]
    if (id === "boost") toggleAutoBoost()
    else if (id === "fans") setFans(["auto", "full", "custom"][cursorCol])
    else if (id === "charge") setCharge(["desk", "lifespan", "balanced", "full"][cursorCol])
    else if (id === "power") setPower(["silent", "default", "perf"][cursorCol])
    else if (id === "kbd") setKbd(["off", "low", "medium", "high"][cursorCol])
    else if (id === "led") setLed(["auto", "dim", "bright", "breath"][cursorCol])
  }

  // ---- Actions: one at a time, in the order asked ----
  property var queue: []

  function run(command) {
    queue = queue.concat([command])
    if (!actionProc.running) next()
  }

  function next() {
    if (queue.length === 0) { refresh(); return }
    actionProc.command = queue[0]
    queue = queue.slice(1)
    actionProc.running = true
  }

  function patch(changes) {
    var copy = {}
    for (var k in st) copy[k] = st[k]
    for (var c in changes) {
      if (changes[c] === undefined) delete copy[c]
      else copy[c] = changes[c]
    }
    st = copy
  }

  function osd(glyph, message) {
    osdProc.command = ["omarchy-osd", "-i", glyph, "-m", Model.sanitizeText(message)]
    osdProc.running = true
  }

  function cancelDutyDebounce() {
    dutyDebounce.stop()
    pendingDuty = -1
  }

  function applyBoostAction(mode) {
    cancelDutyDebounce()
    var tag = mode === "full" ? "Full" : "Auto"
    patch({ fan_cpu: tag, fan_gpu: tag, fan_cpu_duty: undefined, fan_gpu_duty: undefined })
    run([ctrl, "fan", "both", mode])
  }

  function setFans(mode) {
    cancelDutyDebounce()
    boostState = Model.resetBoostState()
    if (mode === "custom") {
      userPinnedFans = true
      var duty = Model.clampManualDuty(Model.fanDuty(st))
      patch({ fan_cpu: "Custom", fan_gpu: "Custom", fan_cpu_duty: duty, fan_gpu_duty: duty })
      run([ctrl, "fan", "both", "custom", String(duty)])
    } else {
      userPinnedFans = (mode === "full")
      var tag = mode === "full" ? "Full" : "Auto"
      patch({ fan_cpu: tag, fan_gpu: tag, fan_cpu_duty: undefined, fan_gpu_duty: undefined })
      run([ctrl, "fan", "both", mode])
    }
  }

  property int pendingDuty: -1
  function nudgeDuty(delta) {
    previewDuty(Model.clampManualDuty(Model.fanDuty(st) + delta))
  }
  function previewDuty(duty) {
    var d = Model.clampManualDuty(duty)
    userPinnedFans = true
    boostState = Model.resetBoostState()
    pendingDuty = d
    patch({ fan_cpu: "Custom", fan_gpu: "Custom", fan_cpu_duty: d, fan_gpu_duty: d })
    dutyDebounce.restart()
  }

  readonly property var chargeArgs: ({
    desk: { cmd: ["desk"], patch: { charge: "Preserve", charge_min: 40, charge_max: 50 } },
    lifespan: { cmd: ["lifespan"], patch: { charge: "Preserve", charge_min: 55, charge_max: 60 } },
    balanced: { cmd: ["balanced"], patch: { charge: "Preserve", charge_min: 70, charge_max: 80 } },
    full: { cmd: ["full"], patch: { charge: "Full" } }
  })

  function setCharge(preset) {
    var spec = chargeArgs[preset]
    if (!spec) return
    patch(spec.patch)
    run([ctrl, "charge"].concat(spec.cmd))
  }

  function setPower(profile) {
    patch({ power: profile === "silent" ? "Silent" : (profile === "perf" ? "Performance" : "Default") })
    run([ctrl, "power", profile])
  }

  function setKbd(level) {
    patch({ kbd: level === "off" ? "Off" : (level === "medium" ? "Medium" : (level === "high" ? "High" : "Low")) })
    run([ctrl, "kbd", level])
  }

  function setLed(mode) {
    if (mode === "auto") { patch({ led: "Auto" }); run([ctrl, "led", "auto"]) }
    else if (mode === "dim") { patch({ led: "Custom", led_pwm: 5 }); run([ctrl, "led", "custom", "5"]) }
    else if (mode === "bright") { patch({ led: "Custom", led_pwm: 120 }); run([ctrl, "led", "custom", "120"]) }
    else { patch({ led: "Animation" }); run([ctrl, "led", "breath", "smooth"]) }
  }

  // One-key toggles for the hotkeys.
  function toggleCharge() {
    var toFull = chargeId !== "full"
    setCharge(toFull ? "full" : "lifespan")
    osd("\u{F0085}", strings.t("osdCharge").arg(toFull ? "100%" : "55–60%"))
  }

  function toggleFans() {
    var toFull = fanId !== "full"
    setFans(toFull ? "full" : "auto")
    osd("\u{F0210}", strings.t("osdFans").arg(toFull ? strings.t("fanFull") : strings.t("fanAuto")))
  }

  function cyclePower() {
    var order = ["silent", "default", "perf"]
    var to = order[(order.indexOf(powerIdNow) + 1) % 3]
    setPower(to)
    osd("\u{F04C5}", strings.t("osdPower").arg(strings.t(to === "silent" ? "powerSilent" : (to === "perf" ? "powerPerf" : "powerDefault"))))
  }

  function saveSetting(key, value) {
    var next = Object.assign({}, root.settings)
    next[key] = value
    root.settings = next
    if (root.bar && root.bar.shell) root.bar.shell.updateEntryInline(root.moduleName, root.settings)
  }

  function toggleAutoBoost() {
    var on = !autoBoost
    saveSetting("autoBoost", on)
    if (!on && boostEngaged) {
      boostState = Model.resetBoostState()
      userPinnedFans = false
      applyBoostAction("auto")
    }
    syncWatchMode()
    osd("\u{F0210}", strings.t(on ? "osdAutoBoostOn" : "osdAutoBoostOff").arg(Commons.I18n.formatNumber(boostCpuC)))
  }

  function runAutoBoost() {
    if (!autoBoost || st.daemon_ok === false || st.cpu_t === undefined) return
    var r = Model.stepAutoBoost(boostState, Date.now(), st.cpu_t, st.vrm_t, fanId, userPinnedFans, {
      cpuOn: boostCpuC,
      vrmOn: boostVrmC,
      cpuHotMs: 6000,
      vrmHotMs: 4000,
      coolHoldMs: 8000
    })
    boostState = r
    if (r.action === "full" || r.action === "auto") applyBoostAction(r.action)
  }

  function syncWatchMode() {
    if (!watchProc.running) return
    watchProc.write(root.opened ? "open\n" : (root.autoBoost ? "closed_fast\n" : "closed_slow\n"))
  }

  function refresh() {
    if (watchProc.running) watchProc.write("poll\n")
    else watchProc.running = true
  }

  function onStateLine(text) {
    if (root.queue.length > 0 || actionProc.running || dutyDebounce.running) return
    var fresh = Model.parseState(text)
    root.st = Model.mergeState(root.st, fresh)
    root.runAutoBoost()
  }

  ShellIpc {
    target: "kalpakprod.lecoo-pro14"

    function open() { root.open() }
    function close() { root.close() }
    function show() { root.open() }
    function hide() { root.close() }
    function toggle() { root.toggle() }
    function toggleCharge() { root.toggleCharge() }
    function toggleFans() { root.toggleFans() }
    function cyclePower() { root.cyclePower() }
    function toggleAutoBoost() { root.toggleAutoBoost() }
  }

  function togglePercentage() { saveSetting("showLabel", !root.showLabel) }

  onOpenedChanged: {
    if (opened) { cursorRow = 0; cursorCol = 0; cursorActive = false }
    syncWatchMode()
  }
  onAutoBoostChanged: syncWatchMode()

  Component.onDestruction: {
    watchRestartTimer.stop()
    watchProc.running = false
    if (boostEngaged) Quickshell.execDetached([ctrl, "fan", "both", "auto"])
  }

  Timer {
    id: watchRestartTimer
    interval: 2000
    onTriggered: if (!watchProc.running) watchProc.running = true
  }
  Timer {
    id: dutyDebounce
    interval: 180
    onTriggered: {
      if (root.pendingDuty >= 0) {
        var d = root.pendingDuty
        root.pendingDuty = -1
        root.run([root.ctrl, "fan", "both", "custom", String(d)])
      }
    }
  }

  Process {
    id: watchProc
    command: [root.stateScript, "--watch"]
    running: true
    stdinEnabled: true
    onRunningChanged: if (running) root.syncWatchMode()
    onExited: watchRestartTimer.restart()
    stdout: SplitParser {
      onRead: function(line) { root.onStateLine(line) }
    }
  }

  Process {
    id: actionProc
    onRunningChanged: if (!running) Qt.callLater(root.next)
  }

  Process { id: osdProc }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.barGlyph
    active: root.band === 2
    labelText: root.showLabel && !vertical ? (root.band > 0 ? root.deg(root.st.cpu_t) : (root.st.pct !== undefined ? Commons.I18n.formatNumber(Math.round(root.st.pct)) + "%" : "")) : ""
    tooltipText: strings.t("tooltip")
    onPressed: function(b) {
      if (b === Qt.RightButton) root.togglePercentage()
      else root.toggle()
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Style.space(420))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight)

    content: PanelKeyCatcher {
      anchors.fill: parent
      implicitHeight: column.implicitHeight
      onMoveRequested: function(dx, dy) { root.move(dx, dy) }
      onActivateRequested: root.activate()
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }

      Column {
        id: column
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        spacing: Style.space(14)

        // ---------- Hero ----------
        Item {
          width: parent.width
          implicitHeight: Math.max(heroIcon.implicitHeight, heroLabels.implicitHeight, heroTemp.implicitHeight)

          Text {
            id: heroIcon
            textFormat: Text.PlainText
            text: root.barGlyph
            color: root.bandColor
            font.family: root.fontFamily
            font.pixelSize: Style.font.display
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            Behavior on color { ColorAnimation { duration: Style.duration(200) } }
          }

          Column {
            id: heroLabels
            anchors.left: heroIcon.right
            anchors.leftMargin: Style.heroTitleInset(heroIcon.width)
            anchors.right: heroTemp.left
            anchors.rightMargin: Style.space(10)
            anchors.verticalCenter: parent.verticalCenter
            spacing: Style.space(2)

            Text {
              textFormat: Text.PlainText
              text: root.titleText
              color: root.fg
              font.family: root.fontFamily
              font.pixelSize: Style.font.title
              font.bold: true
              width: parent.width
              elide: Text.ElideRight
            }
            Text {
              textFormat: Text.PlainText
              text: {
                var parts = []
                if (root.chargerText) parts.push(root.chargerText)
                if (root.st.sock_w !== undefined) parts.push(strings.t("apuPower").arg(Commons.I18n.formatNumber(root.st.sock_w, 0)))
                return parts.join(" · ")
              }
              color: root.st.charger_w !== undefined && root.st.charger_w < 100 && root.st.ac ? Commons.Color.warning : root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.bodySmall
              width: parent.width
              elide: Text.ElideRight
            }
            Text {
              textFormat: Text.PlainText
              text: root.statusText.toUpperCase()
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              font.bold: true
              font.letterSpacing: 1.2
              width: parent.width
              elide: Text.ElideRight
            }
          }

          Text {
            id: heroTemp
            textFormat: Text.PlainText
            text: root.deg(root.st.cpu_t)
            color: root.bandColor
            font.family: root.fontFamily
            font.pixelSize: Style.font.displayLarge
            font.bold: true
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            Behavior on color { ColorAnimation { duration: Style.duration(200) } }
          }
        }

        // ---------- Temperatures ----------
        Grid {
          width: parent.width
          columns: 2
          columnSpacing: Style.space(20)
          rowSpacing: Style.space(10)

          Meter { width: (parent.width - parent.columnSpacing) / 2; label: strings.t("cpu"); value: root.deg(root.st.cpu_t); percent: root.st.cpu_t === undefined ? -1 : root.st.cpu_t; tint: root.st.cpu_t >= root.boostCpuC ? Commons.Color.urgent : (root.st.cpu_t >= root.boostCpuC - 5 ? Commons.Color.warning : root.fg) }
          Meter { visible: root.st.vrm_t === undefined && root.st.sys_t !== undefined; width: (parent.width - parent.columnSpacing) / 2; label: strings.t("sysTemp"); value: root.deg(root.st.sys_t); percent: root.st.sys_t === undefined ? -1 : root.st.sys_t / 85 * 100; tint: root.fg }
          Meter { visible: root.st.vrm_t !== undefined; width: (parent.width - parent.columnSpacing) / 2; label: strings.t("vrm"); value: root.deg(root.st.vrm_t); percent: root.st.vrm_t === undefined ? -1 : root.st.vrm_t / 85 * 100; tint: root.st.vrm_t >= 81 ? Commons.Color.urgent : (root.st.vrm_t >= root.boostVrmC ? Commons.Color.warning : root.fg) }
          Meter { visible: root.st.ram_t !== undefined; width: (parent.width - parent.columnSpacing) / 2; label: strings.t("ram"); value: root.st.ram_t ? root.deg(Math.max(root.st.ram_t[0], root.st.ram_t[1])) : "–"; percent: root.st.ram_t ? Math.max(root.st.ram_t[0], root.st.ram_t[1]) / 85 * 100 : -1; tint: root.fg }
          Meter { visible: root.st.bat_t !== undefined; width: (parent.width - parent.columnSpacing) / 2; label: strings.t("batteryTemp"); value: root.deg(root.st.bat_t); percent: root.st.bat_t === undefined ? -1 : root.st.bat_t / 60 * 100; tint: root.fg }
          Meter { visible: root.st.fan_rpm !== undefined; width: (parent.width - parent.columnSpacing) / 2; label: strings.t("cpuFan"); value: root.st.fan_rpm ? Commons.I18n.formatNumber(root.st.fan_rpm[0]) : "–"; percent: root.st.fan_rpm ? root.st.fan_rpm[0] / 66 : -1; tint: root.fg }
          Meter { visible: root.st.fan_rpm !== undefined; width: (parent.width - parent.columnSpacing) / 2; label: strings.t("gpuFan"); value: root.st.fan_rpm ? Commons.I18n.formatNumber(root.st.fan_rpm[1]) : "–"; percent: root.st.fan_rpm ? root.st.fan_rpm[1] / 66 : -1; tint: root.fg }
        }

        PanelSeparator { foreground: root.fg }

        // ---------- Cooling ----------
        Column {
          width: parent.width
          spacing: Style.space(10)

          Item {
            width: parent.width
            implicitHeight: coolingHeader.implicitHeight
            PanelSectionHeader {
              id: coolingHeader
              text: strings.t("cooling")
              foreground: root.fg
              fontFamily: root.fontFamily
            }
            Row {
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              spacing: Style.space(8)
              Text {
                textFormat: Text.PlainText
                text: strings.t("autoBoostLabel").arg(Commons.I18n.formatNumber(root.boostCpuC))
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                anchors.verticalCenter: parent.verticalCenter
              }
              ToggleSwitch {
                checked: root.autoBoost
                trackHeight: Math.round(Style.font.caption * 1.4)
                cursorPad: Style.space(3)
                hasCursor: root.cursorOn("boost", 0)
                foreground: root.fg
                anchors.verticalCenter: parent.verticalCenter
                onHovered: function(h) {
                  if (!h) return
                  root.cursorActive = true
                  root.cursorRow = root.rowIds.indexOf("boost")
                  root.cursorCol = 0
                }
                onToggled: root.toggleAutoBoost()
              }
            }
          }

          Pills {
            ids: ["auto", "full", "custom"]
            labels: [strings.t("fanAuto"), strings.t("fanFull"), strings.t("fanCustom")]
            current: root.fanId
            rowId: "fans"
            onPicked: function(id) { root.setFans(id) }
          }

          Item {
            width: parent.width
            clip: height < dutyRow.implicitHeight
            visible: height > 0
            height: root.fanId === "custom" ? dutyRow.implicitHeight : 0
            opacity: root.fanId === "custom" ? 1 : 0
            Behavior on height { NumberAnimation { duration: Style.duration(140); easing.type: Easing.OutCubic } }
            Behavior on opacity { NumberAnimation { duration: Style.duration(140); easing.type: Easing.OutCubic } }

            Row {
              id: dutyRow
              width: parent.width
              spacing: Style.space(10)
              PanelSlider {
                id: dutySlider
                bar: root.bar
                width: parent.width - dutyText.implicitWidth - parent.spacing
                minimum: 40
                maximum: 165
                step: 5
                integer: true
                value: Model.clampManualDuty(Model.fanDuty(root.st))
                onMoved: function(v) { root.previewDuty(v) }
              }
              Text {
                id: dutyText
                textFormat: Text.PlainText
                text: strings.t("duty").arg(Commons.I18n.formatNumber(Model.fanDuty(root.st)))
                color: root.cursorOn("duty", 0) ? root.fg : root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.bodySmall
                anchors.verticalCenter: parent.verticalCenter
              }
            }
          }
        }

        PanelSeparator { foreground: root.fg }

        // ---------- Battery ----------
        Column {
          width: parent.width
          spacing: Style.space(10)

          PanelSectionHeader {
            text: strings.t("battery")
            foreground: root.fg
            fontFamily: root.fontFamily
          }

          Item {
            width: parent.width
            implicitHeight: Style.space(14)

            Rectangle {
              id: batTrack
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              height: Style.space(8)
              radius: height / 2
              color: Util.alpha(root.fg, 0.12)
            }
            Rectangle {
              anchors.left: batTrack.left
              anchors.verticalCenter: batTrack.verticalCenter
              height: batTrack.height
              radius: height / 2
              color: root.fg
              width: Math.max(height, batTrack.width * Model.clamp(root.st.pct === undefined ? 0 : root.st.pct, 0, 100) / 100)
              Behavior on width { NumberAnimation { duration: Style.duration(320); easing.type: Easing.OutCubic } }
              SequentialAnimation on opacity {
                running: root.opened && root.charging && !Style.reduceMotion
                loops: Animation.Infinite
                alwaysRunToEnd: true
                NumberAnimation { from: 1.0; to: 0.55; duration: Style.duration(950); easing.type: Easing.InOutSine }
                NumberAnimation { from: 0.55; to: 1.0; duration: Style.duration(950); easing.type: Easing.InOutSine }
              }
            }
            Rectangle {
              visible: Model.chargeLimitFraction(root.st) > 0
              width: Math.max(2, Style.space(2))
              height: batTrack.height + Style.space(4)
              radius: 1
              color: root.fg
              opacity: 0.65
              x: Math.round(batTrack.width * Model.chargeLimitFraction(root.st)) - width / 2
              anchors.verticalCenter: batTrack.verticalCenter
            }
          }

          Row {
            width: parent.width
            spacing: Style.space(20)
            Column {
              width: (parent.width - parent.spacing) / 2
              spacing: Style.spacing.labelGap
              InfoPair { label: strings.t("health"); value: root.st.health === undefined ? "–" : Commons.I18n.formatNumber(root.st.health, 0) + "%" }
              InfoPair { label: " "; value: root.st.cycles === undefined ? "–" : strings.tn("cycles", root.st.cycles).arg(Commons.I18n.formatNumber(root.st.cycles)) }
            }
            Column {
              width: (parent.width - parent.spacing) / 2
              spacing: Style.spacing.labelGap
              InfoPair {
                label: root.st.pct === undefined ? "–" : Commons.I18n.formatNumber(root.st.pct, 0) + "%"
                value: root.st.power_w === undefined ? "–" : (root.st.power_w > 0 ? "+" : "") + Commons.I18n.formatNumber(root.st.power_w, 1) + " W"
              }
              InfoPair {
                label: root.st.rem_wh === undefined ? "–" : Commons.I18n.formatNumber(root.st.rem_wh, 1) + " / " + Commons.I18n.formatNumber(root.st.full_wh, 1) + " Wh"
                value: root.st.eta ? strings.t("eta").arg(Model.sanitizeText(root.st.eta)) : ""
              }
            }
          }

          Pills {
            ids: ["desk", "lifespan", "balanced", "full"]
            labels: [strings.t("chargeDesk"), strings.t("chargeLifespan"), strings.t("chargeBalanced"), strings.t("chargeFull")]
            current: root.chargeId
            rowId: "charge"
            onPicked: function(id) { root.setCharge(id) }
          }
        }

        PanelSeparator { foreground: root.fg }

        // ---------- Power ----------
        Column {
          width: parent.width
          spacing: Style.space(10)
          PanelSectionHeader {
            text: strings.t("powerProfile")
            foreground: root.fg
            fontFamily: root.fontFamily
          }
          Pills {
            ids: ["silent", "default", "perf"]
            labels: [strings.t("powerSilent"), strings.t("powerDefault"), strings.t("powerPerf")]
            current: root.powerIdNow
            rowId: "power"
            onPicked: function(id) { root.setPower(id) }
          }
        }

        PanelSeparator { foreground: root.fg }

        // ---------- Lighting ----------
        Column {
          width: parent.width
          spacing: Style.space(10)
          PanelSectionHeader {
            text: strings.t("lighting")
            foreground: root.fg
            fontFamily: root.fontFamily
          }
          Pills {
            ids: ["off", "low", "medium", "high"]
            labels: [strings.t("kbdOff"), strings.t("kbdLow"), strings.t("kbdMedium"), strings.t("kbdHigh")]
            current: root.kbdIdNow
            rowId: "kbd"
            caption: Model.hasLowAutoOff(root.st) ? strings.t("kbdLabelAutoOff") : strings.t("kbdLabel")
            onPicked: function(id) { root.setKbd(id) }
          }
          Pills {
            ids: ["auto", "dim", "bright", "breath"]
            labels: [strings.t("ledAuto"), strings.t("ledDim"), strings.t("ledBright"), strings.t("ledBreath")]
            current: root.ledIdNow
            rowId: "led"
            caption: strings.t("ledLabel")
            onPicked: function(id) { root.setLed(id) }
          }
        }

        Text {
          textFormat: Text.PlainText
          text: strings.t("footer")
          color: root.dim
          opacity: 0.7
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          width: parent.width
          elide: Text.ElideRight
        }
      }
    }
  }

  // A row of choices; the active one is filled, the keyboard cursor outlines one.
  component Pills: Column {
    id: pills
    property var ids: []
    property var labels: []
    property string current: ""
    property string rowId: ""
    property string caption: ""
    signal picked(string id)

    width: parent.width
    spacing: Style.space(4)

    Text {
      visible: pills.caption !== ""
      textFormat: Text.PlainText
      text: pills.caption
      color: root.dim
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
    }

    Row {
      id: pillRow
      width: parent.width
      spacing: Style.space(6)
      readonly property real cell: (width - spacing * (pills.ids.length - 1)) / Math.max(1, pills.ids.length)

      Repeater {
        model: pills.ids
        Button {
          required property var modelData
          required property int index
          width: pillRow.cell
          text: pills.labels[index]
          fontSize: Style.font.bodySmall
          foreground: root.fg
          fontFamily: root.fontFamily
          horizontalPadding: Style.spacing.controlPaddingX
          verticalPadding: Style.spacing.controlPaddingY + Style.space(2)
          bordered: true
          active: pills.current === modelData
          hasCursor: root.cursorOn(pills.rowId, index)
          onClicked: pills.picked(String(modelData))
          onHovered: function(h) {
            if (!h) return
            root.cursorActive = true
            root.cursorRow = root.rowIds.indexOf(pills.rowId)
            root.cursorCol = index
          }
        }
      }
    }
  }

  component Meter: Item {
    property string label: ""
    property string value: ""
    property real percent: -1
    property color tint: root.fg

    implicitHeight: head.implicitHeight + (percent >= 0 ? Style.space(6) + Style.space(5) : 0)

    Item {
      id: head
      width: parent.width
      implicitHeight: Math.max(labelText.implicitHeight, valueText.implicitHeight)
      Text {
        id: labelText
        textFormat: Text.PlainText
        text: label
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        anchors.left: parent.left
        anchors.right: valueText.left
        anchors.rightMargin: Style.space(6)
        elide: Text.ElideRight
      }
      Text {
        id: valueText
        textFormat: Text.PlainText
        text: value
        color: tint
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        font.bold: true
        anchors.right: parent.right
      }
    }

    Rectangle {
      visible: percent >= 0
      y: head.height + Style.space(6)
      width: parent.width
      height: Style.space(5)
      radius: height / 2
      color: Util.alpha(root.fg, 0.12)
      Rectangle {
        height: parent.height
        radius: height / 2
        color: tint
        width: Math.max(parent.height, parent.width * Model.clamp(percent, 0, 100) / 100)
        Behavior on width { NumberAnimation { duration: Style.duration(320); easing.type: Easing.OutCubic } }
        Behavior on color { ColorAnimation { duration: Style.duration(200) } }
      }
    }
  }

  component InfoPair: Row {
    property string label: ""
    property string value: ""
    width: parent.width
    spacing: Style.space(8)
    Text {
      textFormat: Text.PlainText
      text: label
      color: root.dim
      font.family: root.fontFamily
      font.pixelSize: Style.font.bodySmall
    }
    Item { width: Math.max(0, parent.width - parent.children[0].implicitWidth - parent.children[2].implicitWidth - parent.spacing * 2); height: 1 }
    Text {
      textFormat: Text.PlainText
      text: value
      color: root.fg
      font.family: root.fontFamily
      font.pixelSize: Style.font.bodySmall
    }
  }
}
