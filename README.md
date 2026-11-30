# SyncBoard

Firmware (Teensy 4.1) and Python client for the microscope "SyncBoard": LED
illumination, magnet control, camera-synchronised imaging, timed analog/digital
signal sequences, and general bench IO.

## Repository layout

```
src/            firmware (PlatformIO, Arduino framework)
syncboard/      Python client package
tests/          unit tests for the client (no hardware needed)
hwtest/         interactive hardware checkout scripts (bench + scope)
docs/bringup/   per-board bench bring-up procedures
schematics/     board schematics (Altium .SchDoc)
hardware/       Altium schematics + PCB (SyncBoard, ScreenerMobo)
```

## Firmware

Build and flash with [PlatformIO](https://platformio.org/) (`pipx install
platformio` or `uv tool install platformio`):

```sh
pio run              # compile
pio run -t upload    # flash the connected Teensy
```

Firmware modules:

| Module        | Responsibility |
|---------------|----------------|
| `Protocol`    | serial line protocol: parsing, replies, faults, logging |
| `main.cpp`    | command table + dispatch, main loop |
| `System`      | enable/disable orchestration, soft reset |
| `Io`          | GPIOs, digital in/out, ADC/DAC access, 12 V switches, bus bring-up |
| `Chips`       | register-level drivers (PCA9685, ADS7828, AD5668, AD5669) |
| `Leds`        | LED board: calibration, levels, timed switching, measurement |
| `Magnet`      | magnet board: current/field control, Hall sensors, calibration |
| `Screener`    | screener board (Expansion 2): power switches, rail enables, RF detectors, RTDs, sensor ADC |
| `FieldSensor` | FieldSensor flex on the screener's Con_S: fluxgate, Hall sensor (powered per reading) |
| `AirSensor`   | AirSensor board on the screener's Con_S: humidity/temperature sensor (powered per reading) |
| `Signals`     | timed sequences (AWG output, ADC recording, conductor/slave sync) |
| `Imaging`     | camera-synchronised image sequences |
| `Calibration` | versioned EEPROM storage for LED calibrations |

## Wire protocol (v2)

One ASCII line per message, `\n`-terminated, `/`-separated fields:

```
request : $<tag>/<command>[/<arg>...]        e.g.  $17/setDac/3/1.25
reply   : $<tag>/ok[/<value>...]             e.g.  $17/ok
          $<tag>/err/<message>               e.g.  $17/err/system is disabled...
async   : $0/log/<text>                      informational; never a reply
```

Every request gets exactly one reply, echoing the host-chosen positive
integer `tag`. Booleans are `0`/`1`; floats accept any C-parseable form.
Argument semantics are documented on the handlers in `src/main.cpp` and in
the subsystem headers.

The protocol is debuggable by hand: connect a serial monitor and type
`$1/ping` or `$2/status`.

### Command reference

Unless noted, commands reply with a bare `ok`. Most require an enabled
system; `attachLed`, `attachMagnet`, `attachScreener` and `setupGpio`
require a *disabled* one. Channels: DO/DI 1–4, ADC/DAC/LED 1–8 (DAC 0 =
all), GPIO by label (13, 25–32), switches 1–16 (0 = all off), Hall sensors
0–2; screener switches 1–7 (0 = all off), RF ADC 1–8, RTDs 1–8, ADS124S08
inputs 0–11 (12 = AINCOM).

| Command | Arguments | Ok reply values |
|---|---|---|
| `ping` | — | `syncboard`, version, uptime ms |
| `status` | — | enabled, ledAttached, magnetAttached, syncMode, screenerAttached |
| `activity` | — | active-signal bitmask, imaging running |
| `enable` / `disable` | — | — (disable blocks ~1 s) |
| `resetConfig` | — | — |
| `factoryReset` | — | — (erases EEPROM/calibrations) |
| `attachLed` / `attachMagnet` / `attachScreener` | present | — |
| `scanI2c` | — | count, addresses… |
| `readDi` | channel | 0/1 |
| `writeDo` | channel, high | — |
| `pulseDo` | channel, ms | — (≤ 60 s) |
| `setupGpio` | label, enabled, isInput | — (applied at next enable) |
| `writeGpio` / `readGpio` | label [, high] | — / 0/1 |
| `readAdc` | channel [, adcId 0=sync 1=LED 2=magnet] | volts |
| `setDac` | channel, volts | — (0–3.3 V) |
| `setSwitch` | channel, duty 0–1 | — |
| `calibrateLed` | channel, maxCurrentA | — (blocks seconds; stores to EEPROM) |
| `setLedLevel` | channel, level 0–1, feedback 0=current 1=optical | — |
| `switchLed` | channel, on | — (refused untimed > 30 % level) |
| `switchLedTimed` | channel, ms | — (≤ 30 min) |
| `disableLeds` | — | — |
| `measureLed` | channel | current A, optical mV |
| `measurePhotodiode` | channel | mV |
| `getLedSetup` | channel | level, current A, optical mV, max A |
| `setupMagnet` | — | — (re-run after every enable) |
| `enableMagnet` | on | — |
| `selectMagnetOutput` | nc | — |
| `calibrateMagnet` | — | — (blocks seconds; drives the coil) |
| `calibrateHall` | hallId | — |
| `setMagnetCurrent` | nc, value | — (calibrated units) |
| `setMagnetField` | nc, mT | — (needs Hall calibration) |
| `readHall` | hallId | mT |
| `readMagnetAdc` | channel | volts |
| `setMagnetDac` | channel, volts | — (raw; bring-up use) |
| `setupScreener` | — | PCA9685, ADS7828, ADS124S08 found (0/1 each; re-run after every enable) |
| `setScreenerSwitch` | channel, duty 0–1 | — (~200 Hz PWM) |
| `setScreenerEnable` | which 0 rf, 1 rf spare, 2 fluxgate, 3 sensors; on | — |
| `setScreenerPwm` | channel 1–16 (0 = all, off only), duty | — (raw; bring-up use) |
| `setScreenerRfSwitch` | on | — (GPIO31) |
| `readScreenerRf` | channel | volts (0–1.8 V) |
| `readScreenerAdc` | ainp, ainn, ref 0 RTD/1 Hall/2 internal, gain 1–128 | code, Vin/Vref (blocks ~80 ms) |
| `readScreenerRtd` | channel[, polarity] | ohms: chopped mean of 6 (blocks ~1.1 s), or one conversion at that polarity (~190 ms); powers the sensors rail for the reading |
| `readScreenerSupply` | 0 AVDD / 1 DVDD | volts |
| `readFieldFluxgate` | count 1–16[, settleMs] | count × fluxgate VOUT − REFOUT volts; powers the fluxgate rail for the reading (default settle 500 ms) |
| `readFieldHall` | count 1–16[, settleMs] | count × Hall output / supply ratio; powers the sensors rail (default settle 20 ms) |
| `readFieldSupply` | [settleMs] | the flex 5 V at the Hall sensor, volts |
| `readAirHumidity` | reference 0 flex supply / 1 offset[, settleMs] | RH, T outputs: fractions of the supply (0) or volts from 2V5_Offset (1); powers the sensors rail (default settle 300 ms) |
| `setupSignal` | index, mode, option, repeat, isSlave | — (invalidates loaded data) |
| `loadSignal` | index, n, value₀, delayMs₀, … | — (negative delay ends sequence) |
| `loadSignalUniform` | index, n, intervalMs | — |
| `startSignal` / `stopSignal` | index | — |
| `readSignal` | index | n, values… |
| `readCameraInputs` | — | trigger-ready, reading, led1..4 (0/1 each) |
| `setSyncMode` | mode 0–2, ledByCamera | — |
| `setupImaging` | 4 × (active, led, exposureMs) | — |
| `startImaging` | numFrames | — (sanity-checked against config) |

Signal `mode` values match `syncboard.SignalMode` (documented in
`src/Signals.h`); `option` is the target channel/pin/sensor, or the slave
bitmask for a conductor.

## Python client

Requires Python ≥ 3.11 and pyserial. Install with `pip install -e .` (or use
`uv run` inside the repo).

What is installed on a particular microscope (today: the rated current of
each LED, which `leds.calibrate` ramps to) lives outside the package in
`microscope.toml`. The client looks for it at `$SYNCBOARD_CONFIG`, then in
the current working directory (the repo root is git-ignored for this), then
at `~/.config/syncboard/microscope.toml`; a path can also be passed as
`SyncBoard.connect(config=path)`. Copy
[`docs/microscope.example.toml`](docs/microscope.example.toml) and edit it.
Without a file the client still works, but `calibrate` needs its max
current passed explicitly.

Minimal example — flash an LED and read a voltage:

```python
from syncboard import SyncBoard

with SyncBoard.connect() as sb:        # port auto-discovered by USB id
    sb.initialise(led_board=True)      # attach boards + enable the system

    sb.leds.calibrate(2)               # once per installed LED (stored in EEPROM)
    sb.leds.set_level(2, 0.10)         # 10% of the calibrated maximum
    sb.leds.pulse(2, duration_ms=50)

    volts = sb.io.read_adc(3)
# leaving the block disables the system and closes the port
```

More of the surface:

```python
from syncboard import SyncBoard, SignalMode, Frame

with SyncBoard.connect() as sb:
    sb.initialise(led_board=True, magnet_board=True)

    # Bench IO
    sb.io.write_do(1, True)
    sb.io.set_dac(2, 1.65)

    # Magnet (calibrate once per session, then set fields via Hall feedback)
    sb.magnet.calibrate()
    sb.magnet.calibrate_hall(0)
    sb.magnet.enable()
    sb.magnet.set_field(1.5)           # mT

    # Record 500 ADC samples at 2 ms spacing (one call, blocks until done)
    trace = sb.signals.record(SignalMode.ADC, channel=3, n_samples=500, interval_ms=2.0)

    # A repeating 100 Hz square wave on DAC 1
    sb.signals.configure(0, SignalMode.DAC, option=1, repeat=True)
    sb.signals.load(0, values=[3.0, 0.0], delays_ms=[5, 5])
    sb.signals.start(0)

    # Screener board in Expansion 2 (initialise(..., screener_board=True))
    #   sb.screener.set_switch(3, 1.0)                 # power switch 3 on
    #   sb.screener.set_enable(ScreenerEnable.SENSORS) # hold the sensors rail on (displays)
    #   ohms = sb.screener.read_rtd(1)                 # 4-wire, ratiometric, chopped
    #   celsius = pt1000_celsius(ohms)
    #   mt = sb.screener.field_sensor.read_fluxgate_mt()  # fluxgate on only for the reading
    #   air = sb.screener.air_sensor.read_humidity()      # AirReading(relative_humidity, ...)

    # A two-frame image sequence, host-triggered (sync mode 1)
    sb.imaging.set_sync_mode(1)
    sb.imaging.configure([Frame(led=2, exposure_ms=10), Frame(led=4, exposure_ms=10)])
    sb.imaging.start()
    sb.imaging.wait(timeout=2.0)   # blocks until the sequence completes
```

Errors reported by the firmware raise `syncboard.CommandError` with the
firmware's explanation. Asynchronous firmware output (warnings from the
signal engine, calibration notes) is emitted on the `"syncboard"` logger.

**Enable logging to see firmware messages.** Without logging configured,
Python prints firmware WARNINGs/ERRORs bare to stderr and silently drops
INFO-level output — which is where the useful detail lives (calibration
slopes, sequence timings, the boot banner). Put this at the top of your
script:

```python
import logging
logging.basicConfig(level=logging.INFO)
```

or, to see only the SyncBoard's messages without turning on INFO globally:

```python
log = logging.getLogger("syncboard")
log.setLevel(logging.INFO)
log.addHandler(logging.StreamHandler())
```


Leaving the `with` block disables the system (all outputs safe) and closes
the port; pass `sb.close(disable=False)` to skip that.

Run the unit tests with `uv run --group dev pytest` (no hardware needed).

## Hardware checkout

For bench verification after flashing or hardware changes, with a scope and
voltmeter at hand:

```sh
python hwtest/checkout.py                  # core sections (IO, DAC/ADC, signals...)
python hwtest/checkout.py --led 1          # also test LED channel 1
python hwtest/checkout.py --magnet         # also test the magnet board
python hwtest/checkout.py --sections do,dac
python hwtest/led_board.py                 # LED board through a SyncBoard (see docs/bringup)
python hwtest/screener_leds.py             # screener board: light its five top-edge indicators
python hwtest/screener_board.py            # screener board: interactive test menu
```

The scripts drive each subsystem, tell you what to probe and what to
expect, and print a pass/fail summary.

### Bringing up a newly built board

For a freshly soldered board, work up to the full checkout in stages
following the per-board guides in [`docs/bringup/`](docs/bringup/):

- [`docs/bringup/syncboard.md`](docs/bringup/syncboard.md) — SyncBoard
- [`docs/bringup/led-board.md`](docs/bringup/led-board.md) — LED board
- [`docs/bringup/screener-board.md`](docs/bringup/screener-board.md) — screener board
- [`docs/bringup/sensor-boards.md`](docs/bringup/sensor-boards.md) — AirSensor and FieldSensor

## Migrating from v1 (pre-rewrite)

The 2024/25 firmware and client (`$cmd/arg#%` protocol, `SyncBoardController`
class) were rewritten together in 2026; see git history on `master` for the
old code. Not wire- or API-compatible: flash the firmware and update client
code in the same step. Notable behavioural changes:

- Every command now succeeds or fails explicitly; Python raises on failure.
- LED calibrations are stored in a new EEPROM layout — **recalibrate each
  LED once after first flashing** (`sb.leds.calibrate(...)`). Firmware 2.2.2
  changed the layout again (it stores the measured full-scale current), so
  calibrations from earlier builds load as uncalibrated.
- The unimplemented filter-wheel/DMD/"other" flags of `setupImageSequence`
  and the GPIO PWM/analog modes were dropped.
- The magnet enable/select GPIO lines are (re)configured by `setupMagnet`
  after each system enable, not only at attach time.
- Wavelength→LED-channel mappings (e.g. 450 nm = channel 5) and the
  per-channel rated currents (the `calibrate` default) are microscope
  configuration and no longer live in this package: see the TOML file
  described under [Python client](#python-client).
