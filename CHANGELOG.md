# Heating Coil Controller

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/jozef-moravcik-homeassistant/heating-coil-controller)](https://github.com/jozef-moravcik-homeassistant/heating-coil-controller/releases)
[![License](https://img.shields.io/github/license/jozef-moravcik-homeassistant/heating-coil-controller.svg)](LICENSE)

## v1.0.3

### Changed
- More accurate linearization of the SSR phase-angle control. The model now also describes the knee of the real power curve at about 60 % power: `P(s) = s − a·sin(2πs)/(2π) − b·sin(3πs)/(3π) + d·[T(s) − sin(πs)] − c·sin(πs)/π`. Its constants come from smart meter measurements in 5 % steps on three coils (7.5 kW and 8.5 kW); with an individually set Linearity correction the real power of all three stayed within 2 % of the ideal line
- **Linearity correction (%)** now raises (positive values) or lowers (negative values) the power over the whole range instead of changing the strength of the S-curve. Effective range −85 … +35. The default 0 stays. **If you have set a value other than 0, set it again** – the same number now has a different effect

## v1.0.2

### Changed
- **Zero power point** renamed to **Minimum power point (%)** – the stored value is taken over automatically after the update
- At **0 % power** the DAC output is now always **0** (the coil is really off), regardless of the Minimum power point. Power 1 % = Minimum power point (starting power), 100 % = Maximum power point
- Grid export status (STRATEGY 1 and 2) and battery charging enablement state (STRATEGY 1): a `sensor` or a `binary_sensor` can be selected (charging state also an `input_boolean`); the state `on`, `1` or `true` (any letter case) means ON
- **Gamma** replaced by **Linearity correction (%)** (−100 … +100, default 0): linearization of the SSR phase-angle control `P(s) = s − a·sin(2πs)/2π`, independent of the coil power. With 0 the output is already linear for a typical coil (internal offset measured on 7.3 kW and 9 kW coils); the parameter only fine-tunes it. The old Gamma value is not taken over (different meaning) – the Linearity correction starts at 0
- A coil held at 0 % by the Safety Fuse or by day-only mode at night no longer reserves part of the total power limit

### Fixed
- STRATEGY 1/2: the fast reduction after a solar drop was undone by a recalculation triggered by another coil, and did not reach the Slaves of a Master
- After switching a coil ON, the strategy could start from the power from before it was switched OFF instead of 0 %
- After switching Automatic power control back ON from manual mode, the strategy started from the manual power (e.g. 100 %) instead of 0 %; it is now also applied immediately

## v1.0.1 – Initial release

First production release of the Heating Coil Controller integration.

### Features
- Control of any number of heating coils through Modbus DAC modules (0–10 V / 4–20 mA analog output driving an SSR power controller)
- Modbus connection via an existing Home Assistant Modbus hub, USB (RTU), TCP or UDP (including RTU over TCP/UDP)
- DAC modules defined in `dac.yaml` – built-in AMVOL08, DAC4i4-20 and DAC Huikongdianzi 4i4-20, plus your own DAC modules; your own definitions are kept when the integration is updated
- Adjacent DAC outputs written in one Modbus packet (command 0x10) when the DAC supports it
- Power control strategies: STRATEGY 1 (PV + battery + grid), STRATEGY 2 (PV + grid, no battery), solar radiation sensor, PV power, grid power flow, battery power flow, and manual control
- Using only the power above the export limit
- Virtual coils and Master / Slave groups
- Total power limit (overload protection) – never exceeded, not even for a moment: decreases are always written before increases
- Safety fuse against overheating, day-only mode and safe state on shutdown
- Output power curve (zero point, maximum point, gamma)
- Diagnostics and Modbus error code sensor
- Translations: English, Czech, German, Spanish, French, Polish, Romanian, Slovak, Ukrainian
