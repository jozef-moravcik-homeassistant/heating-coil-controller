# 🔥 Heating Coil Controller - PV Surplus Heating for Home Assistant

[![Version](https://img.shields.io/badge/version-1.0.1-blue.svg)](https://github.com/jozef-moravcik-homeassistant/heating-coil-controller/releases)
[![HACS](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

---

## 📋 Introduction

**Heating Coil Controller** is a Home Assistant custom integration for **manual and automatic power control of electric heating coils** (immersion heaters in hot-water tanks, buffer tanks and boilers).

Its main purpose is to turn **surplus energy from a photovoltaic (PV) system into heat**. The integration continuously watches the power flow to/from the grid, to/from the battery and the solar radiation, and smoothly adjusts the power of one or more heating coils so that they consume exactly the energy that would otherwise be wasted - exported for nothing, or not produced at all because the inverter had to curtail its production.

The coil power is set through an analog output (0-10 V or 4-20 mA) of a **Modbus DAC module**, which drives a power controller (e.g. a phase-angle thyristor controller / SSR power regulator) of the heating coil.

### ✨ Key Features

- ☀️ **Automatic PV surplus control** - the coil power follows the available PV surplus in small or large steps
- 🔋 **Battery-aware strategy** - the battery always has priority, the coil uses only what the battery does not need
- 📤 **"Only use power above the export limit"** - uses only the PV power that can neither be consumed nor exported (power that the inverter would otherwise curtail)
- 🖐️ **Manual / automatic switch** - in manual mode the power is set directly by a slider, changes are applied immediately
- 🔀 **Several control strategies** - from simple single-sensor control to an advanced multi-scenario strategy
- 🧩 **Flexible infrastructure** - unlimited number of heating coils, several Modbus DAC modules, USB / TCP / UDP / existing Modbus hub connections, RTU over TCP/UDP
- 👥 **Virtual coils and Master/Slave groups** - control a whole team of physical coils as one coil
- ⚖️ **Total power limit** - overload protection of the electrical installation, the available power is shared between the coils
- 🌡️ **Safety Fuse** - thermal protection against overheating, with a fail-safe if the temperature sensor fails
- 🌙 **Day-only mode** - the coil may be allowed to run only between sunrise and sunset
- 📈 **Output power curve** - zero point, maximum point and gamma correction to linearize your power controller
- 🛟 **Safe state** - the DAC output is set to 0 % when Home Assistant stops or the device is removed
- 🩺 **Diagnostics** - Modbus error code sensor and downloadable diagnostics

---

## 📑 Table of Contents

1. [How It Works](#-how-it-works)
2. [Supported Infrastructure](#-supported-infrastructure)
3. [Installation](#-installation)
4. [Configuration](#-configuration)
   - [General Device](#general-device)
   - [Modbus Node Device](#modbus-node-device)
   - [Heating Coil Device](#heating-coil-device)
5. [Manual and Automatic Power Control](#-manual-and-automatic-power-control)
6. [Power Control Strategies](#-power-control-strategies)
   - [STRATEGY 1 - PV + Battery + Grid](#strategy-1---pv--battery--grid)
   - [STRATEGY 2 - PV + Grid (no battery)](#strategy-2---pv--grid-no-battery)
   - [Single-source strategies](#single-source-strategies)
7. [Using Only the Power Above the Export Limit](#-using-only-the-power-above-the-export-limit)
8. [Virtual Coils and Master / Slave Groups](#-virtual-coils-and-master--slave-groups)
9. [Total Power Limit](#-total-power-limit)
10. [Safety Functions](#-safety-functions)
11. [Output Power Curve](#-output-power-curve)
12. [Entities and Services](#-entities-and-services)
13. [Parameter Tuning Guide](#-parameter-tuning-guide)
14. [Troubleshooting](#-troubleshooting)
15. [Support](#-support)

---

## 💡 How It Works

Every heating coil runs its own **control cycle**. The cycle is repeated every *Input entity state retrieval interval* (default **5 s**) and immediately whenever you change something important (ON/OFF switch, Max. Power, automatic/manual switch).

```
   Input sensors                      Heating Coil control cycle                          Hardware
 ─────────────────     ┌──────────────────────────────────────────────────────┐
  Grid power meter ──▶ │ 1. Power control strategy  → requested power [%]     │
  Battery power    ──▶ │ 2. Max. Power              → upper limit [%]         │
  Battery SOC      ──▶ │ 3. Total power limit       → share of the total [kW] │
  Export status    ──▶ │ 4. Day-only mode           → 0 % at night            │
  Solar radiation  ──▶ │ 5. Safety Fuse             → 0 % when overheated     │
  Temperature      ──▶ │ 6. Output power curve      → DAC value [%]           │ ──▶ Modbus DAC ──▶ Power ──▶ Heating
                       └──────────────────────────────────────────────────────┘     (0-10 V /       controller    coil
                                                                                       4-20 mA)
```

1. The **strategy** calculates the requested power of the coil in percent of its nominal power.
2. **Max. Power** (a slider entity) is the upper limit - in automatic mode it caps the strategy, in manual mode it *is* the requested power.
3. The **total power limit** of all coils (General device) can reduce the power when several coils together would overload the installation.
4. **Day-only mode** and the **Safety Fuse** can force the output to 0 %.
5. The **output power curve** converts the power to the value of the analog output, which is written to the DAC via Modbus.

The DAC is written only when the value changes (plus a periodic refresh every 60 s, in case the DAC was restarted). If a write fails, it is repeated in the next cycle.

<!-- IMAGE: overview diagram / dashboard with coils -->

---

## 🧩 Supported Infrastructure

The integration uses **three types of devices**. You can combine them to describe almost any installation.

| Device | Count | Purpose |
|--------|-------|---------|
| 🏠 **General** | exactly **1** | Global settings: total power limit for all coils, total power sensor, "Turn ON/OFF all" buttons |
| 🔌 **Modbus Node** | **1 or more** | One Modbus DAC module (analog output module) and the connection to it |
| 🔥 **Heating Coil** | **unlimited** | One heating coil (physical) or a group of coils (virtual), its control strategy and safety settings |

Each physical Heating Coil is assigned to **one Modbus Node** and to **one analog output port** of that node. Several coils can share one Modbus Node (one DAC module has several outputs), and you can have several Modbus Nodes (several DAC modules, or modules on different buses).

### Example 1 - one boiler, one coil

```
 Home Assistant ──USB/RS485──▶ Modbus Node 1 (DAC, ID 1) ── port 1 ──▶ Heating Coil 1 (3 kW)
```

### Example 2 - several coils on one DAC module

```
                                                  ┌─ port 1 ──▶ Heating Coil 1 (3 kW, hot water tank)
 Home Assistant ──TCP──▶ Modbus Node 1 (DAC) ─────┼─ port 2 ──▶ Heating Coil 2 (6 kW, buffer tank)
                                                  └─ port 3 ──▶ Heating Coil 3 (6 kW, buffer tank)
```

### Example 3 - several DAC modules / several buses

```
 Home Assistant ──USB/RS485──▶ Modbus Node 1 (DAC, ID 3) ─┬─ port 1 ──▶ Heating Coil 1
                                                          └─ port 2 ──▶ Heating Coil 2
                ──TCP (RS485 gateway)──▶ Modbus Node 2 (DAC, ID 1) ─── port 1 ──▶ Heating Coil 3
                ──HA Modbus hub "HUB1"──▶ Modbus Node 3 (DAC, ID 5) ── port 1 ──▶ Heating Coil 4
```

### Example 4 - a team of coils controlled as one (virtual coil)

```
                         ┌──▶ Heating Coil 1 (Slave, 3 kW) ── Modbus Node 1, port 1
 Heating Coil 4          ├──▶ Heating Coil 2 (Slave, 3 kW) ── Modbus Node 1, port 2
 (VIRTUAL, Master, 9 kW) └──▶ Heating Coil 3 (Slave, 3 kW) ── Modbus Node 1, port 3
 STRATEGY 1
```

See [Virtual Coils and Master / Slave Groups](#-virtual-coils-and-master--slave-groups).

### Modbus connection types

| Connection | Description |
|------------|-------------|
| **USB Port** | USB/RS485 converter connected directly to the Home Assistant host (Modbus RTU) |
| **TCP Server** | Modbus TCP device or an Ethernet/RS485 gateway |
| **UDP Server** | Modbus UDP device or gateway |
| **Existing Modbus Node** | A hub of the Home Assistant **Modbus** integration (defined in YAML). Useful when the same RS485 bus is also used by other Modbus devices in HA. |

For TCP and UDP you can enable **RTU over TCP/UDP** - see [RTU over TCP/UDP](#rtu-over-tcpudp).

### Supported DAC modules

| DAC type | Outputs | Signal |
|----------|---------|--------|
| **AMVOL08** | 8 × | 0-10 V |
| **DACI4_I4-20** | 4 × | 4-20 mA |

The analog output is written with Modbus function **06 (Write Single Register)** to register `port ID - 1`.

---

## 🔧 Installation

> ℹ️ **Requirements:** Home Assistant **2026.3.0** or newer.

### Via Marketplace (Recommended)

1. Open **Marketplace** (HACS) in your Home Assistant
2. Search **Heating Coil Controller** and click the **Download** button
#### If you can't find Heating Coil Controller in Marketplace, follow next steps ####
3. Click the **3 dots** menu in the top right corner in **Marketplace**
4. Select **Custom repositories**
5. Add repository URL: `https://github.com/jozef-moravcik-homeassistant/heating-coil-controller`
6. Category: **Integration**
7. Click **Download**
8. Restart Home Assistant

### Manual Installation

1. Download the latest release from [GitHub](https://github.com/jozef-moravcik-homeassistant/heating-coil-controller/releases)
2. Copy the `heating_coil_controller` folder to your `custom_components` directory:
   ```
   config/
   └── custom_components/
       └── heating_coil_controller/
           ├── __init__.py
           ├── manifest.json
           ├── config_flow.py
           └── ...
   ```
3. Restart Home Assistant

### Adding Devices

1. Go to **Settings** → **Devices & Services**
2. Click **+ Add Integration** and search for **Heating Coil Controller**
3. Select the **device type**. The recommended order is:
   1. **General** (offered automatically when it does not exist yet)
   2. **Modbus Node** - one for every DAC module
   3. **Heating Coil** - one for every coil (and one for every virtual coil)

Devices are named automatically: `General`, `Modbus Node 1`, `Modbus Node 2`, ..., `Heating Coil 1`, `Heating Coil 2`, ...

All parameters can be changed later with the **Configure** button of the device.

<!-- IMAGE: device type selection -->

---

## 🧰 Configuration

### General Device

| Parameter | Default | Description |
|-----------|---------|-------------|
| **Total power limit for all coils (overload protection) [kW]** | 10.0 | Maximum total power of all physical heating coils together. `0` = no limit. See [Total Power Limit](#-total-power-limit). |

### Modbus Node Device

**Basic settings**

| Parameter | Default | Description |
|-----------|---------|-------------|
| **Device ID** | 1 | Modbus address (slave ID) of the DAC module (1-254) |
| **DAC Type** | AMVOL08 | Type of the DAC module - determines the conversion of 0-100 % to the register value |
| **Connection Type** | Existing Modbus Node | USB Port, TCP Server, UDP Server or Existing Modbus Node |

**USB Port (serial)**

| Parameter | Default | Description |
|-----------|---------|-------------|
| **USB Port** | - | Serial port, e.g. `/dev/ttyUSB0` or `/dev/serial/by-id/...` (recommended - the name does not change after a reboot) |
| **Baud Rate / Data Size / Stop Bits / Parity** | 9600 / 8 / 1 / None | Must match the settings of the DAC module |
| **Delay in seconds** | 0 | Waiting time after the port is opened, before the first message (for devices that need time to initialize) |
| **Message Wait in milliseconds** | 50 | Pause between two Modbus messages on the bus |
| **Timeout in seconds** | 1 | How long to wait for the response of the DAC (decimal values allowed, e.g. `0.3`) |

**TCP Server / UDP Server**

| Parameter | Default | Description |
|-----------|---------|-------------|
| **IP Address / Hostname** | - | Address of the Modbus device or gateway |
| **Port** | 502 | Modbus port |
| **Message Wait in milliseconds** | 50 | Pause between two Modbus messages |
| **Timeout in seconds** | 1 | Response timeout (decimal values allowed) |
| **RTU over TCP/UDP** | OFF | See below |

#### RTU over TCP/UDP

Many Ethernet/RS485 gateways can either **convert** Modbus TCP to Modbus RTU themselves, or work in a **transparent** mode where they just forward bytes. The setting in the integration must be the *opposite* of the gateway's conversion setting:

| Gateway "Modbus TCP ⇄ RTU conversion" | Integration "RTU over TCP/UDP" | Result |
|---|---|---|
| ON (gateway converts) | **OFF** - integration sends Modbus TCP | ✅ works |
| OFF (transparent mode) | **ON** - integration sends RTU frames | ✅ works |
| ON | ON | ❌ |
| OFF | OFF | ❌ |

**Existing Modbus Node**

| Parameter | Description |
|-----------|-------------|
| **Modbus Node** | A hub of the Home Assistant Modbus integration (the `name:` of the hub in your Modbus YAML). The list shows all available hubs. The DAC is written through the `modbus.write_register` action of that hub. |

> 💡 A serial port can be opened by only one program at a time. If the same USB converter is also used by a hub of the Modbus integration, use **Existing Modbus Node** instead of **USB Port**.

<!-- IMAGE: Modbus Node configuration -->

### Heating Coil Device

The configuration of a Heating Coil consists of several steps. Virtual coils skip the Modbus, power curve and Safety Fuse steps.

**1. Basic settings**

| Parameter | Default | Description |
|-----------|---------|-------------|
| **Heating Coil Power [kW]** | 5.0 | Nominal power of the coil (0-20 kW). Used to convert % to kW and by the strategies. |
| **Virtual heating coil (group)** | OFF | ON = a virtual coil (group of Slave coils), see [Virtual Coils](#-virtual-coils-and-master--slave-groups) |

**2. Modbus Device Settings** *(physical coils only)*

| Parameter | Default | Description |
|-----------|---------|-------------|
| **Port ID of analog output** | 1 | Number of the analog output of the DAC module (1-32) |
| **Modbus Node device** | - | The Modbus Node (DAC module) the coil is connected to |

**3. Output power curve** *(physical coils only)* - see [Output Power Curve](#-output-power-curve)

| Parameter | Default | Description |
|-----------|---------|-------------|
| **Zero power point [%]** | 0 | Analog output at 0 % power |
| **Maximum power point [%]** | 100 | Analog output at 100 % power |
| **Gamma [%]** | 0 | Shape of the curve (-50 ... +50) |

**4. Safety Fuse** *(physical coils only)* - see [Safety Fuse](#safety-fuse)

| Parameter | Default | Description |
|-----------|---------|-------------|
| **Entity of Temperature sensor** | - - - | Temperature sensor of the tank / boiler. `- - -` = Safety Fuse disabled. |
| **Maximum allowed temperature [°C]** | 75 | Above this temperature the coil is switched to 0 % (30-90 °C) |

**5. Power control strategy**

| Parameter | Default | Description |
|-----------|---------|-------------|
| **Power control strategy** | MANUAL CONTROL | See [Power Control Strategies](#-power-control-strategies) |
| **Select MASTER Heating Coil** | DISABLED | Makes this coil a Slave of another coil (not shown for virtual coils). A Slave has no own strategy. |
| **Allow use of the heating coil only during the day** | OFF | Day-only mode (based on `sun.sun`) |
| **Input entity state retrieval interval [sec.]** | 5 | How often the control cycle runs (1-30 s) |

**6. Strategy parameters** - the following steps depend on the selected strategy and are described in the next chapters.

<!-- IMAGE: Heating Coil configuration -->

---

## 🤖 Manual and Automatic Power Control

Every Heating Coil has these control entities:

| Entity | Meaning |
|--------|---------|
| **ON/OFF** (`switch`) | Master switch of the coil. OFF = output 0 %. Turning ON starts the automatic control from 0 %. |
| **Automatic power control** (`switch`) | ON = the configured strategy controls the power. OFF = manual control. |
| **Max. Power** (`number`, 0-100 %) | In **automatic** mode: the upper limit of the power. In **manual** mode: the requested power. |
| **Only use power above the export limit** (`switch`) | Selects which grid offset the strategy uses - see [Using Only the Power Above the Export Limit](#-using-only-the-power-above-the-export-limit) |

### Automatic mode

*Automatic power control* = **ON** and a strategy other than MANUAL CONTROL is configured.

- The strategy calculates the requested power in every control cycle and changes it step by step (ramp up / ramp down).
- **Max. Power** works as a ceiling. Example: strategy wants 80 %, Max. Power is 50 % → the coil runs at 50 %.
- The power is changed only in the rhythm of the control cycle, so the system has time to react to every step.

### Manual mode

*Automatic power control* = **OFF** (or the strategy MANUAL CONTROL is configured).

- The coil runs exactly at the power set by **Max. Power**.
- Every change of Max. Power, of the ON/OFF switch and of the Automatic power control switch is written to the DAC **immediately** - without waiting for the next control cycle.
- The total power limit, day-only mode and the Safety Fuse still apply.

> ⚠️ **Max. Power is 0 % after the installation.** Set it to the required value (e.g. 100 %), otherwise the coil will not heat even in automatic mode.

### Turning all coils ON / OFF

The **General** device provides the buttons **Turn ON all** / **Turn OFF all** and the actions `heating_coil_controller.turn_on_all` / `heating_coil_controller.turn_off_all`. They switch the ON/OFF switches of all coils.

---

## 🧠 Power Control Strategies

| Strategy | Inputs | Best for |
|----------|--------|----------|
| **MANUAL CONTROL** | - | Fixed power set by Max. Power |
| **STRATEGY 1** | grid meter, export status, battery power, battery charging state, SOC, battery charge current & voltage, solar radiation | PV systems **with a battery** (recommended) |
| **STRATEGY 2** | grid meter, export status, solar radiation | PV systems **without a battery** |
| **Control by Solar Power Sensor** | solar radiation sensor | Simple systems, power follows the sun |
| **Control by Photovoltaic Power** | PV production sensor | Simple systems, power follows the PV production |
| **Control by Power Flow to/from Grid** | grid meter | Keeps the grid power flow at a set point |
| **Control by Power Flow to/from Battery** | battery power | Keeps the battery power flow at a set point |

### Sign conventions

| Sensor | Positive value | Negative value |
|--------|----------------|----------------|
| **Grid power** (electricity meter) | **export** to the grid | **import** from the grid |
| **Battery power** (STRATEGY 1) | battery **discharging** | battery **charging** |

All power sensors can be in **W** or **kW** - select the unit in the configuration. If your sensor uses the opposite sign, create a template sensor with an inverted value.

### Common building blocks

Both advanced strategies use the same principles:

- **Dead zone and offset** - the target of the controlled power flow is the **offset**. The **dead zone** is a band around the offset (`offset ± dead zone / 2`) in which the coil power is not changed. This prevents oscillation.
- **Ramp steps** - the coil power is changed in percent of its nominal power. A **slow step** is used for small deviations, a **fast step** for large ones (the deviation is larger than the **fast threshold**).
- **Step cap** - a fast step UP is used only if the power of the step (in W) is not larger than the actually available surplus. Otherwise the slow step is used. This prevents overshooting.
- **Probing** - when all signals are inside their dead zones, the strategy cannot know whether more PV power is available (the inverter produces only what is consumed). In this case it makes a slow step UP. If the step was too much, the grid/battery signal immediately pulls the power back down.
- **Fast reaction to a solar drop** - if a solar radiation sensor is configured, its drop (e.g. a cloud) reduces the coil power **immediately**, without waiting for the control cycle. A drop larger than the *solar sensor fast ramp-down threshold* uses the fast step, a smaller one the slow step. *Power attenuation by solar radiation sensor [%]* scales this reaction (100 % = full step, 0 % = no reaction).
- **Safe fallback** - if a mandatory input sensor is unavailable (e.g. right after a restart, or when the inverter is offline), the strategy sets the coil to **0 %** and the sensor problem is written to the log once.

---

### STRATEGY 1 - PV + Battery + Grid

STRATEGY 1 is designed for PV systems with a battery. Its rule is simple: **the battery always has priority** - the coil gets only the power the battery does not need, and the coil never discharges the battery.

#### Scenarios

The strategy selects one of four scenarios in every cycle:

| Scenario | Export status | Battery is charging* | Battery signal | Grid signal | Probing |
|----------|---------------|----------------------|----------------|-------------|---------|
| **1** | OFF | yes | UP and DOWN | ignored | yes |
| **2** | ON | yes | UP and DOWN | UP (DOWN only with *Only use power above the export limit*) | no |
| **3** | OFF | no | DOWN only | UP and DOWN | yes |
| **4** | ON | no | DOWN only | UP and DOWN | yes |

\* "Battery is charging" = *Battery Charging Enablement State* is `on` **and** SOC < 100 % **and** no charge stall was detected.

- **Export status** - a binary entity (on/off) of your system that says whether export to the grid is currently allowed/active.
- If the battery wants to go **DOWN** and the grid wants to go **UP** at the same time, the grid is ignored (battery priority).

#### Battery target (offset)

While the battery is charging, the strategy keeps the battery charging power at the **battery offset** (e.g. 1000 W of charging). The coil takes everything above it.

- *Offset [W]* is entered as a **positive number** = the required charging power.
- If **Battery Maximum Charge Current [A]** and **Battery Voltage [V]** are configured, the offset is automatically reduced to what the battery can really take: `charge current × voltage − dead zone / 2`. If the optional **Additional charge current limiter in inverter [A]** is configured, the lower of the two currents is used. So if the battery can charge only with 800 W at the moment, the coil does not wait for 1000 W that will never come. If these inputs are temporarily unavailable, the last valid value is kept.
- When the battery is **not** charging (SOC 100 % or charging disabled), the target is **0 W** and the wider **Dead zone width when not charging** is used, because a full battery often discharges a little (self-consumption, BMS balancing).

#### Grid target

The grid offset is the required grid power flow (positive = export). With the default **Offset = 100 W** the strategy keeps a small export, so that nothing is imported. With *Only use power above the export limit* = ON, **Offset for Export limit** is used instead - see [the next chapter](#-using-only-the-power-above-the-export-limit).

#### Speed of reaction

| Parameter | Default | Meaning |
|-----------|---------|---------|
| Ramp Up Fast / Slow Power Step [%] | 1 / 1 | Step UP for a large / small surplus |
| Ramp Down Fast / Slow Power Step [%] | 25 / 1 | Step DOWN for a large / small deficit |
| Grid Power change threshold for Fast Ramp Up / Down [W] | 4000 / 4000 | Export above / deficit below the dead zone that triggers the fast step |
| Battery power change threshold for Fast Ramp Up / Down [W] | 4000 / 4000 | Charging power / discharging above the dead zone that triggers the fast step |
| Solar sensor value decrease threshold for Fast Ramp Down [W] | 300 | Solar drop that triggers the fast step DOWN |

Additional built-in behavior:

- **Battery almost full** - when SOC ≥ 97 %, the threshold for the fast step UP from the battery is lowered to 300 W, so that the coil takes over the power quickly when the battery stops charging abruptly.
- **Grace after probing** - for 6 s after a probing step, a *slow* DOWN correction from the grid is suppressed, so that the inverter has time to increase its production. Fast DOWN corrections and all battery corrections are never suppressed.

#### Battery charge stall detection

Some batteries (BMS) block charging although charging is enabled and SOC < 100 %. The strategy would then wait for the battery forever. If the battery power stays within **± Charge stall detection threshold [W]** (default 50 W) for **Charge stall detection duration [sec.]** (default 180 s), the battery is treated as "not charging" (scenario 3/4) until it starts charging again. The state is shown by the **Battery Charging Stalled** binary sensor.

#### STRATEGY 1 inputs

| Parameter | Required | Description |
|-----------|----------|-------------|
| Grid Export Status Entity | ✅ | on/off entity: export to the grid allowed/active |
| Power Grid Entity / Unit | ✅ | Grid power meter (positive = export) |
| Dead zone width [W] / Offset [W] / Offset for Export limit [W] | ✅ | Grid control band (defaults 300 / 100 / 9000) |
| Entity of Battery Charging Enablement State | ✅ | on/off entity: battery charging enabled |
| Entity of Battery State of Charge (SOC) | ✅ | SOC in % |
| Battery Maximum Charge Current [A] | ➖ | Current charging current limit of the battery (BMS) |
| Additional charge current limiter in inverter [A] | ➖ | Optional additional limit set in the inverter |
| Battery Voltage [V] | ➖ | Battery voltage (for the charge power calculation) |
| Battery Power Entity / Unit | ✅ | Battery power (negative = charging) |
| Dead zone width [W] / Dead zone when not charging [W] / Offset [W] | ✅ | Battery control band (defaults 300 / 500 / 1000) |
| Charge stall detection threshold [W] / duration [sec.] | ✅ | See above (defaults 50 / 180) |
| Solar Radiation Sensor / Unit / Maximum value / Attenuation | ➖ | Fast reaction to a solar drop |

<!-- IMAGE: STRATEGY 1 configuration -->

---

### STRATEGY 2 - PV + Grid (no battery)

STRATEGY 2 is a simplified version of STRATEGY 1 for systems **without a battery**. It uses only the grid power meter, the export status and (optionally) a solar radiation sensor.

| Scenario | Export status | Grid signal | Probing |
|----------|---------------|-------------|---------|
| **A** | OFF | DOWN only (import → reduce the power) | yes - the only way to find out how much PV power is available |
| **B** | ON | UP (export → increase) and DOWN (import → reduce) | no |

The parameters (dead zone, offset, offset for export limit, fast/slow steps, fast thresholds, solar fast ramp-down) have the same meaning as in STRATEGY 1. If the export status or the grid sensor is unavailable, the coil is set to 0 %.

<!-- IMAGE: STRATEGY 2 configuration -->

---

### Single-source strategies

These strategies use only one input. They are simple, but they do not know anything about the battery or the real surplus, so use them only for simple installations.

| Strategy | Target power |
|----------|--------------|
| **Control by Solar Power Sensor** | `(100 − attenuation) + attenuation × solar radiation %`, where solar radiation % = value / *Maximum solar radiation value* |
| **Control by Photovoltaic Power** | `PV power % × PV power ratio`, where PV power % = value / *Maximum photovoltaic power* |
| **Control by Power Flow to/from Grid** | Keeps the grid power at *Offset ± Dead zone / 2*: export above the band → UP, import below the band → DOWN |
| **Control by Power Flow to/from Battery** | Keeps the battery power at *Offset ± Dead zone / 2*: charging above the band → DOWN, discharging below the band → UP |

The power moves towards the target by **Ramp Up/Down Power Step [%]** every **Ramp Up/Down Power Cycle [s]**.

> ⚠️ If the input sensor of a single-source strategy is unavailable, the strategy does not limit the power (the coil runs at Max. Power). Prefer STRATEGY 1 or STRATEGY 2 for unattended operation.

---

## 📤 Using Only the Power Above the Export Limit

In many countries the export to the grid is **limited** (e.g. to 10 kW) by the distribution company or by the inverter settings. When the PV production is higher than *self-consumption + battery charging + export limit*, the inverter must **curtail** its production - this energy is lost.

The switch **Only use power above the export limit** lets the coil use **only this otherwise lost energy**, while the full export (which you are paid for) is preserved.

How it works:

- With the switch **OFF**, the strategy keeps the grid flow at **Offset** (default 100 W of export) - the coil takes **all** the surplus, nothing is exported.
- With the switch **ON**, the strategy keeps the grid flow at **Offset for Export limit** (default 9000 W of export). The coil starts to heat only when the export would exceed this value - i.e. it consumes only the power that **can neither be consumed in the house nor exported**.
- In STRATEGY 1, scenario 2, the grid DOWN correction is enabled in this mode, so that the export never drops below the set limit because of the coil.

Example with an export limit of 10 kW:

```
 PV production           17 kW
 House consumption     −  2 kW
 Battery charging      −  3 kW
 ─────────────────────────────
 Available surplus       12 kW
 Export (target)       −  9.7 kW   ← Offset for Export limit = 9700 W
 ─────────────────────────────
 Heating coil             2.3 kW   ← energy that would otherwise be curtailed
```

> 💡 Set **Offset for Export limit** a little below your real export limit (e.g. limit 10 000 W → offset 9 700 W) and the **Dead zone** so that `offset + dead zone / 2` is still below the limit. Then the inverter never reaches its limit and never curtails.

You can switch this mode by an automation - for example ON when the electricity export price is good, OFF when it is negative or low (see the [OKTE integration](https://github.com/jozef-moravcik-homeassistant/okte) for Slovak market prices).

---

## 👥 Virtual Coils and Master / Slave Groups

### Master / Slave

Any Heating Coil can be the **Master** of other coils. A coil becomes a **Slave** by selecting a Master in *Select MASTER Heating Coil*.

- A **Slave** has no own strategy (it is switched to MANUAL CONTROL automatically). Its power is the **requested power of its Master**, limited by the Slave's own **Max. Power**.
- The Master's **ON/OFF**, **Automatic power control**, **Max. Power** and **day-only mode** are copied to all its Slaves.
- Each Slave keeps its own Modbus output, power curve and Safety Fuse - so an overheated Slave goes to 0 % while the others keep running.

### Virtual coil

A **virtual heating coil** is a Heating Coil without any hardware. It is used as the **Master of a team of physical coils** that should work together as one large coil - for example three 3 kW coils in one buffer tank, or three coils on three phases.

- It has **no Modbus output**, no power curve and no Safety Fuse.
- Its nominal power is automatically the **sum of the powers of its Slaves**, and its output power [kW] is the sum of the real output powers of the Slaves.
- You configure **one strategy** on the virtual coil, and all Slaves follow it with the same percentage.
- The virtual coil is not counted in the total power sensor and in the total power limit - only the physical coils are.

Why not use one strategy per coil? Several independent strategies on the same PV surplus would "fight" for it - each of them would see the change caused by the others and react to it. A virtual Master with one strategy controls the whole team consistently.

```
 1. Create Heating Coil 1, 2, 3   (physical, MANUAL CONTROL, Master = Heating Coil 4)
 2. Create Heating Coil 4         (Virtual heating coil = ON, STRATEGY 1)
```

> 💡 The Master must exist before you can select it, so you can also create the virtual coil first and then assign it as the Master in the configuration of the physical coils.

---

## 📊 Total Power Limit

The **General** device defines the **Total power limit for all coils [kW]** (default 10 kW, `0` = disabled). It protects the electrical installation (main breaker) when several coils run at the same time.

If the requested power of all physical coils together exceeds the limit, the available power is shared by **progressive filling**: coils that request less get everything they want, and the rest of the capacity is shared equally by the others. The total power of all coils is shown by the **Total Power** sensor of the General device.

---

## 🚨 Safety Functions

### Safety Fuse

When a **temperature sensor** is configured for a physical coil:

- Temperature **≥ Maximum allowed temperature** → the coil is switched to 0 % and the **Safety Fuse** binary sensor turns ON (`Overheated`).
- The fuse is released when the temperature drops **2 °C** below the limit (fixed hysteresis).
- **Fail-safe:** if the temperature sensor is unavailable for more than **5 minutes**, the fuse is activated - the coil does not heat "blindly".

> ⚠️ The Safety Fuse is a software function. It does not replace the mechanical safety thermostat of the boiler or tank.

### Day-only mode

*Allow use of the heating coil only during the day* = ON → when the sun is below the horizon (`sun.sun`), the coil is set to 0 %.

### Safe state

When Home Assistant stops, or when a Heating Coil device is unloaded or removed, its analog output is set to **0 %**.

---

## 📈 Output Power Curve

Power controllers are rarely linear, and many of them do not start at 0 V / 4 mA. The power curve maps the requested power (0-100 %) to the analog output (0-100 % of the DAC range):

```
 DAC output = Zero power point + curve(power) × (Maximum power point − Zero power point)
```

| Parameter | Use |
|-----------|-----|
| **Zero power point [%]** | DAC value at 0 % power. Set it to the point where the controller just starts to heat (e.g. 10 % if the controller does nothing below 1 V). |
| **Maximum power point [%]** | DAC value at 100 % power. Set it to the point where the controller reaches full power (e.g. 90 % if it is fully open at 9 V). |
| **Gamma [%]** | Shape of the curve (−50 ... +50). `0` = linear. Positive values raise the middle of the curve (at 50 % power the output is `50 % × (1 + gamma / 100)` of the range), negative values lower it. Use it to compensate a non-linear controller. |

Example: Zero = 10, Maximum = 90, Gamma = 0 → 0 % power = 1.0 V, 50 % = 5.0 V, 100 % = 9.0 V (with a 0-10 V output).

- When the coil is **ON** and the requested power is 0 % (e.g. no surplus, Safety Fuse, night in day-only mode), the output is exactly the **Zero power point**.
- When the coil is switched **OFF** (and in the safe state), the output is set to the **minimum of the DAC range** (0 V / lowest current), regardless of the curve.

---

## 📋 Entities and Services

### Heating Coil

| Entity | Type | Description |
|--------|------|-------------|
| **ON/OFF** | switch | Coil ON/OFF |
| **Automatic power control** | switch | Automatic (ON) / manual (OFF) control |
| **Only use power above the export limit** | switch | Use **Offset for Export limit** instead of **Offset** |
| **Max. Power** | number | 0-100 %; ceiling (automatic) or power (manual) |
| **Output Power [%]** | sensor | Current output power in % |
| **Output Power [kW]** | sensor | Current output power in kW |
| **Safety Fuse** | binary_sensor | `Overheated` / `Normal` (physical coils only) |
| **Battery Charging Stalled** | binary_sensor | `Stalled` / `Normal` (STRATEGY 1) |

Example entity IDs of a new installation: `switch.heating_coil_1_enable`, `switch.heating_coil_1_automatic_power_control`, `number.heating_coil_1_max_power`, `sensor.heating_coil_1_output_power_kw`.

### General

| Entity | Type | Description |
|--------|------|-------------|
| **Total Power** | sensor | Total output power of all physical coils [kW] |
| **Turn ON all** / **Turn OFF all** | button | Switches all coils ON / OFF |

### Modbus Node

| Entity | Type | Description |
|--------|------|-------------|
| **Error Code** | sensor (diagnostic) | Result of the last Modbus communication: `0` = OK, `1` = port could not be opened / not connected, `2` = communication error (no or invalid response), `128` = unknown error. Values can be combined (e.g. `3`). |

### Actions (services)

| Action | Description |
|--------|-------------|
| `heating_coil_controller.turn_on_all` | Turns all heating coils ON |
| `heating_coil_controller.turn_off_all` | Turns all heating coils OFF |

### Example card

```yaml
type: entities
title: Heating Coil 1
entities:
  - entity: switch.heating_coil_1_enable
  - entity: switch.heating_coil_1_automatic_power_control
  - entity: switch.heating_coil_1_only_use_power_above_the_export_limit
  - entity: number.heating_coil_1_max_power
  - type: divider
  - entity: sensor.heating_coil_1_output_power_percent
  - entity: sensor.heating_coil_1_output_power_kw
  - entity: binary_sensor.heating_coil_1_safety_fuse
  - entity: binary_sensor.heating_coil_1_battery_charging_stalled
```

### Example automation - avoid heating when the export price is good

```yaml
automation:
  - alias: "Heating coil - only curtailed energy when export pays"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.okte_current_price
        above: 50
      - trigger: numeric_state
        entity_id: sensor.okte_current_price
        below: 50
    actions:
      - action: >-
          {{ 'switch.turn_on' if states('sensor.okte_current_price') | float(0) > 50 else 'switch.turn_off' }}
        target:
          entity_id: switch.heating_coil_1_only_use_power_above_the_export_limit
```

<!-- IMAGE: dashboard card -->

---

## 🎯 Parameter Tuning Guide

Start with the defaults, watch the behavior for a sunny day and then adjust step by step.

1. **Check the sensors first.** Verify the sign of the grid and battery power sensors (see [Sign conventions](#sign-conventions)) and the units (W / kW). A wrong sign makes the strategy work in the opposite direction.
2. **Set the nominal coil power correctly.** It is used to convert steps from % to W (step cap) and for the total power limit.
3. **Set Max. Power** to 100 % (or lower, if the coil should never run at full power).
4. **Control interval.** 3-5 s is a good start. The interval must be longer than the reaction time of your inverter and your meter readings - otherwise the strategy reacts to its own previous step before it is visible on the meter.
5. **Dead zone.** It must be larger than the normal fluctuation of the measured value. If the coil power oscillates up and down although the conditions are stable, **increase the dead zone**. If too much power is left unused, decrease it.
6. **Grid offset.** A small positive offset (100-300 W) keeps a small export and avoids buying energy from the grid when the house consumption changes suddenly.
7. **Steps.** Small slow steps (1 %) give a smooth, precise control. A large **fast step DOWN** (e.g. 25 %) reacts quickly to a sudden deficit (a cloud, a big appliance turned on). Increase the **fast step UP** carefully - the step cap protects you, but large steps up make the control less stable.
8. **Fast thresholds.** The fast step is used when the deviation is larger than the threshold. Lower thresholds = faster but more aggressive reaction.
9. **Battery offset (STRATEGY 1).** It is the charging power the battery should always get before the coil. A larger offset = the battery is charged faster, the coil gets less. Configure the charge current and voltage entities if your battery limits its charging current - otherwise the coil may wait for a charging power the battery cannot take.
10. **Battery dead zone when not charging.** If the coil power drops although the battery is full and nothing changed, the full battery probably discharges a little - increase this value.
11. **Solar sensor (optional).** It gives the fastest reaction to clouds. Use *Power attenuation* to reduce its influence if the coil reacts too strongly.
12. **Export limit mode.** Set *Offset for Export limit* slightly below your real export limit (see [the example](#-using-only-the-power-above-the-export-limit)).

> 💡 Enable debug logging to see every decision of the strategy:
> ```yaml
> logger:
>   logs:
>     custom_components.heating_coil_controller: debug
> ```

---

## 🩺 Troubleshooting

| Problem | What to check |
|---------|---------------|
| The coil does not heat | Is the coil **ON**? Is **Max. Power** > 0? Is the **Safety Fuse** active? Is it night with day-only mode? Is the Modbus **Error Code** `0`? In automatic mode - are all required strategy sensors available (otherwise the strategy sets 0 %)? |
| Error Code `1` | The port cannot be opened. A serial port can be used by one program only - is it also used by a hub of the Modbus integration? Use **Existing Modbus Node** in that case. |
| Error Code `2` | The DAC does not answer correctly: check the Device ID, baud rate, parity, wiring (A/B), RTU over TCP/UDP setting of the gateway, and the timeout. |
| Communication works on bare metal but not in a VM | USB pass-through in a virtual machine (e.g. Proxmox) may deliver the received bytes late with some USB/RS485 converters. Try another converter, pass through the whole USB controller, or use a TCP gateway. |
| The power oscillates | Increase the dead zone, reduce the steps, or make the control interval longer. |
| The coil heats from the battery | Check the sign of the battery power sensor (negative = charging) and the battery offset. |

When reporting a problem, please download the **diagnostics**: **Settings** → **Devices & Services** → **Heating Coil Controller** → device → **⋮** → **Download diagnostics**. The network address of the Modbus gateway is removed from the file.

---

## 💬 Support

### 📧 Contact & Links

- **GitHub Repository**: [https://github.com/jozef-moravcik-homeassistant/heating-coil-controller](https://github.com/jozef-moravcik-homeassistant/heating-coil-controller)
- **Issues & Bug Reports**: [GitHub Issues](https://github.com/jozef-moravcik-homeassistant/heating-coil-controller/issues)
- **Author**: Jozef Moravcik
- **Email**: jozef.moravcik@moravcik.eu

### 🐛 Reporting Issues

When reporting issues, please include:
1. Home Assistant version
2. Heating Coil Controller version
3. Diagnostics file of the affected device(s)
4. Relevant log entries from **Settings** → **System** → **Logs** (ideally with debug logging enabled)
5. A description of your installation (inverter, battery, DAC module, connection type)

### ⭐ Support Me

If you find this integration useful, please consider:
- ⭐ **Star the repository** on GitHub
- 🐛 **Report bugs** or suggest features
- 📝 **Share your configuration** with the community

---

## 📜 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

---

<div align="center">

**[⬆ Back to Top](#-heating-coil-controller---pv-surplus-heating-for-home-assistant)**

Made with ❤️ for the Home Assistant community

</div>
