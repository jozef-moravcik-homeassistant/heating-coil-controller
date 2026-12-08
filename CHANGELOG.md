# Heating Coil Controller

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/jozef-moravcik-homeassistant/heating-coil-controller)](https://github.com/jozef-moravcik-homeassistant/heating-coil-controller/releases)
[![License](https://img.shields.io/github/license/jozef-moravcik-homeassistant/heating-coil-controller.svg)](LICENSE)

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
