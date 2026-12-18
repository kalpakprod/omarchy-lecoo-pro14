# Lenovo Lecoo Pro 14 for Omarchy

Bar widget and keyboard-driven panel for the **Lenovo Lecoo Pro 14** (board N155A, also N155C / N155D) on [Omarchy](https://omarchy.org). It drives the laptop through [Lecoo Control Center](https://github.com/LaVashikk/Lecoo-Control-Center) and reads standard Linux sensors; nothing else runs in the background.

<img src="preview.png" alt="The Lecoo Pro 14 panel" width="360">

## What it does

- **Charge limit**: 40–50 %, 55–60 %, 70–80 % or 100 %, with the limit marked on the battery bar, plus health, cycles, Wh and time left.
- **Fans**: Auto, Full or Manual (duty 40–165, step 5). Turbo (220) is left out on purpose: it wears the bearings.
- **Fan guard**: stays in Auto normally and engages Full only on sustained overheating — CPU ≥ 95 °C for 6 s (on N155A also power zone ≥ 78 °C for 4 s; immediate on emergency CPU ≥ 99 °C or power zone ≥ 81 °C) — returning to Auto after 8 s below 87 °C / 74 °C. One switch in the panel; thresholds are settings. Never overrides an explicit Manual or Full choice.
- **Live temperatures**: reads straight from the daemon's local IPC socket on a persistent connection (zero extra `daemon_state.bin` disk writes) — CPU, power zone (VRM, N155A), memory (SPD hubs), battery, both fan speeds, charger wattage (a 95 W reading means the charger is limited by a hub), package power.
- **Header**: model with board code, e.g. `Lenovo Lecoo Pro 14 (N155A)`, charger wattage and live `APU` package power (PPT, not the TDP ceiling).
- **Power profile** (Silent / Default / Performance), **keyboard backlight**, **rear LED ring**.
- Full keyboard control (`j/k/h/l`, arrows, Enter, Esc), on-screen toasts for the hotkeys below.

Keyboard backlight on N155A/N155C: the EC turns **Low** off after 30 s without a key press on the built-in keyboard; **Med** and **High** stay on.

Sensors a board does not have are simply not shown.

## Requirements

- Omarchy with the shell plugin system.
- Lecoo Control Center **0.6.0 or newer**, installed and its daemon running (`lecoo-ctrl info` must answer). N155A, N155C, N155D and N161A boards are supported by it; the power-zone, battery-temperature and charger readings are N155A only.
- `python3` (ships with Omarchy).

## Install

```bash
omarchy plugin add https://github.com/kalpakprod/omarchy-lecoo-pro14.git --enable
```

Remove:

```bash
omarchy plugin remove kalpakprod.lecoo-pro14
```

The plugin changes nothing outside Lecoo Control Center's own settings and its own entry in `shell.json`.

## Hotkeys (optional)

Add to `~/.config/hypr/bindings.lua`:

```lua
o.bind("SUPER + ALT + P", "Lecoo panel",  "omarchy-shell kalpakprod.lecoo-pro14 toggle")
o.bind("SUPER + ALT + B", "Lecoo charge limit (55-60% / 100%)", "omarchy-shell kalpakprod.lecoo-pro14 toggleCharge")
o.bind("SUPER + ALT + C", "Lecoo fans (Auto / Full)", "omarchy-shell kalpakprod.lecoo-pro14 toggleFans")
```

IPC methods (`omarchy-shell kalpakprod.lecoo-pro14 <method>`): `open`, `close`, `toggle`, `toggleCharge`, `toggleFans`, `cyclePower`, `toggleAutoBoost`.

## Settings

Panel switch, or **Setup → Plugins**: `autoBoost` (on), `autoBoostCpuC` (90), `autoBoostVrmC` (76), `showLabel` (off). Right-click on the bar icon toggles the label.

## Tests

`python3 tests/test_lecoo_plugin.py` (needs `node`).

License: MIT.

---

## По-русски

Виджет и панель для ноутбука **Lecoo Pro 14** (плата N155A, также N155C / N155D) в Omarchy. Работает через [Lecoo Control Center](https://github.com/LaVashikk/Lecoo-Control-Center) 0.6.0 и выше и стандартные датчики Linux, своих служб не ставит.

- Порог заряда 40–50 / 55–60 / 70–80 / 100 %, здоровье батареи и циклы.
- Вентиляторы: «Авто», «Максимум», вручную (до 165). Режима «турбо» нет, он изнашивает подшипники.
- Защита вентиляторов: с 90 °C на процессоре (на N155A ещё с 76 °C на силовой части) обороты уходят на максимум и возвращаются через 30 секунд ниже 80 / 71 °C. Включается одним переключателем в панели, пока ноутбук холодный, вентиляторы не трогает.
- Температуры процессора, силовой части, памяти и батареи, обороты, мощность зарядки (95 Вт значит, что зарядку режет хаб).
- Шапка: модель с кодом платы и текущая мощность процессора (APU, не паспортный TDP).
- Подсветка клавиатуры на N155A/N155C: уровень «Слабо» контроллер гасит через 30 с без нажатий, «Средне» и «Ярко» горят постоянно.
- Профиль питания, подсветка клавиатуры, кольцо кнопки питания.

Установка:

```bash
omarchy plugin add https://github.com/kalpakprod/omarchy-lecoo-pro14.git --enable
```

Горячие клавиши добавляются так же, как выше.
