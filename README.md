<!-- Written by Claude, guided by Chris. -->

# Grundfos pumps for Home Assistant

A Home Assistant integration for Grundfos pumps with a CIM 500 Modbus TCP
module (or a CIM 200 behind a Modbus TCP gateway): MAGNA3 and MAGNA3-D
circulators, E-pumps with MGE motors and CUE drives. It reads the pump, and
can change the pump's own stored control mode and setpoint.

It follows Home Assistant's Modbus integration pattern: the device model lives
in the [grundfos-modbus](https://github.com/cwm12345/grundfos-modbus) library,
the integration is written in core's layout under `core/`, and
`scripts/vendor.py` builds the HACS version in `custom_components/` with the
library vendored in.

Requires Home Assistant 2026.10 or newer (the `modbus` integration's shared
connections and modbus-connection 4.12+).

Tested on one MAGNA3 40-80 F with a CIM 500.

## Before you start: the CIM 500

- Its rotary switch must be at **1 (Modbus TCP)**. Out of the box it's at 0
  (PROFINET), where the IP fields can't be edited. Changing the switch resets
  the module's network settings to the factory address, 192.168.1.100.
- The module has **two IP addresses**: its web server (Network Settings page)
  and its Modbus TCP address (Real Time Ethernet Protocol page, which only
  shows editable fields once the switch is at 1). This integration needs the
  **Modbus TCP** one.
- The module is powered by the pump. If the pump's supply is switched by a
  zone relay, the module, and every entity here, is unavailable whenever the
  pump is off. That's expected; it isn't a fault. Set the integration up while
  the pump is running.

## Installation

**With HACS** (recommended, so you're told about updates):

1. In Home Assistant, open **HACS**, then the **⋮** menu (top right) →
   **Custom repositories**.
2. Repository: `https://github.com/cwm12345/ha-grundfos`, type:
   **Integration**. Click **Add**.
3. Search HACS for **Grundfos**, open it and click **Download**.
4. Restart Home Assistant.

**Manually:** copy the `custom_components/grundfos` folder from this
repository into your Home Assistant `config/custom_components/` folder (create
`custom_components` if it doesn't exist), then restart Home Assistant.

You don't need to install the `grundfos-modbus` library separately; a copy is
included in `custom_components/grundfos`.

## Setup

With the pump running, go to Settings → Devices & services → Add integration →
Grundfos, then give:

- the module's Modbus TCP address and port (502);
- the unit ID (a CIM 500 ignores it; leave it at 1).

The device is named for the product the module reports, e.g. "MAGNA3".

## Entities

- **Sensors:** liquid temperature, flow, head, power, energy, speed, relative
  performance, control mode, operating mode, alarm and warning (decoded).
  Diagnostics: setpoints, process feedback, control source, flow estimation,
  electronics temperature, motor current, DC-link voltage, motor frequency,
  specific energy, operating and powered hours, starts, pumped volume, raw
  alarm and warning codes.
- **Only when the pump supplies them:** inlet/outlet/remote pressures, remote
  flow, remote and ambient temperatures, motor values, and the heat meter
  (heat power, heat energy, supply/return difference), which needs a second
  temperature sensor on the pump.
- **Binary sensors:** running, started, alarm, warning, and diagnostics for
  remote control, at max/min speed, at max power, low-flow stop and the
  CopyToLocal flag.
- **Stored setting:** a select for the pump's own control mode (constant flow,
  constant pressure, proportional pressure) and a number for its setpoint,
  plus diagnostics for a pending change, the last store result and the last
  CopyToLocal flag clear. See below.

## Changing the pump's stored setting

The **Stored control mode** select and **Stored setpoint** number change the
pump's *own* setting: the one it runs after every power-up, as if set on its
panel. They don't take the pump into remote control and leave it there.

- **Changes wait for the pump.** If the pump is off (a zone relay switches its
  supply, say), the change is queued and stored at the next power-up. If it's
  on, it's stored a few seconds later, so a mode and a setpoint changed
  together go in as one. The queue survives a restart. **Setting change
  pending** is on until it's done.
- **How it's stored:** the profile's CopyToLocal sequence. The integration
  writes the mode and setpoint, takes the pump into remote and checks it
  runs them, copies them to the pump's own setting on the switch back to
  local, then checks the pump reads them back. It takes about half a minute.
- **What it won't do:** touch a pump that's in remote (something else is
  driving it over Modbus), or write with the Modbus watchdog on. Those, and
  any check that fails, leave the change queued and set **Last store result**.
  It's tried again at the next power-up, and every 10 minutes while the pump
  stays on.
- **On/off stays as it is.** The copy includes on/off, so the store sends the
  pump's own: a running pump stays running and a stopped one is stored
  stopped.
- **Straight after a store** it clears the CopyToLocal flag a MAGNA3 can
  leave latched (**CopyToLocal flag clear**), retrying the same way if it
  doesn't clear. While that flag is set, the pump's next switch back from
  remote would store whatever the bus had set.
- **At the next power-up**, for a pump that loses power, it checks the stored
  setting survived (a repair issue if it didn't). It doesn't re-store it, so
  it won't fight someone changing the pump at its panel.
- **Setpoints are per mode.** The setpoint is a percentage of the setpoint
  range (for a MAGNA3: of head in the pressure modes, of flow in constant
  flow), so the same head is a different percentage in each mode. Changing the
  mode brings back the setpoint last seen or chosen for that mode.
- **Failures are errors.** None of this should fail, so a store, check or
  flag clear that does logs an error, raises a repair issue and turns on
  **Stored setting problem**, until a later try works. A store or clear cut
  off once (the pump can lose power part way) is only a warning; a second
  cut-off in a row is a problem. An open problem is raised again after a
  restart.
- A MAGNA3 reports a stored constant pressure as constant head; the select
  shows it as constant pressure.

Flip the mode on a schedule, for example to compare two settings:

```yaml
automation:
  - alias: "Pump: alternate stored mode"
    triggers:
      - trigger: time
        at: "17:00:00"
    actions:
      - action: select.select_option
        target:
          entity_id: select.magna3_stored_control_mode
        data:
          option: >-
            {{ 'constant_flow' if (now().date() - as_datetime('2026-12-01').date()).days // 3 % 2
               else 'constant_pressure' }}
```

To be told when something fails, notify on **Stored setting problem**:

```yaml
automation:
  - alias: "Pump: stored setting problem"
    triggers:
      - trigger: state
        entity_id: binary_sensor.magna3_stored_setting_problem
        to: "on"
    actions:
      - action: notify.notify
        data:
          message: >-
            {{ state_attr(trigger.entity_id, 'key') }}
            ({{ state_attr(trigger.entity_id, 'outcome') }}):
            {{ state_attr(trigger.entity_id, 'details') }}
```

## Up front

This was built for one installation and is shared as a starting point. I'm
not planning to be a long-term maintainer; fork freely.

## License

[Unlicense](LICENSE): public domain.
