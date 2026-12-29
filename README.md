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
`$1/ping` or `$2/status`. Ctrl-X discards a mistyped line.

`$` is reserved: it always starts a new line, discarding any partial one, so
no argument may contain it. Lines that are not requests (our own output
echoed back by a terminal, junk) never run.

### The board turns itself off when its host goes

The board only stays enabled while a host is demonstrably connected
(`src/Host.h`). It runs the normal disable teardown, and records why, when:

- **the port closes** (DTR drops): the program exited, crashed or was
  killed, the terminal closed. This happens at once, ~20 ms after the
  process dies;
- **no request arrives within the lease**, 5 s by default (`lease/<ms>`,
  0.25–600 s): the program froze, or the cable is out with the Teensy
  powered from the board (R4-3);
- **a hold expires**, unless the program that enabled the board is still
  connected (below).

A command's own run time never counts against the lease, and `enable` is
refused while nothing has the port open. The Python client pings the board
from a background thread whenever it has been idle for a second, so an idle
program (in `input()`, a notebook between cells) keeps it on.

To keep the board enabled with no program connected, hold it: `hold/<ms>`
(1 s–12 h; a hold over 5 min logs a warning). Every hold expires, and the
board then turns off unless the program that enabled it is still connected
(for that program the rules above apply again). `hold/0`, `disable` or a
new driver session (other than an observing one) end it sooner. From a
terminal:

```
$1/lease/600000   then  $2/enable   stays on while you send a request at least
                                    every 10 min; off at once when the terminal closes
$1/hold/3600000   then  $2/enable   stays on for 1 h with nothing connected
printf '$1/hold/600000\n$2/enable\n' > /dev/ttyACM0      the same, one-shot
```

A driver starts with `hello/<nonce>/<lease_ms>/<mode>`: mode 0 takes over
(turning off a board some other session left enabled), 1 adopts it, 2 only
observes. The reply says what the board was doing: see
`syncboard.Hello`. After a hello that takes over or adopts (or once an
observing session enables the board), tags must increase, so a replayed
request cannot run.

From the shell, `python -m syncboard status` shows the board's state
without changing it, `python -m syncboard off` turns it off (even if held),
and `python -m syncboard hold SECONDS` holds it (`hold 0` ends a hold). If
a program has the port open, they name it without touching the board:
closing that program turns the board off, unless it set a hold.
`python -m syncboard reset` resets the board's USB link (below).

### Command reference

Unless noted, commands reply with a bare `ok`. Most require an enabled
system; `attachLed`, `attachMagnet`, `attachScreener` and `setupGpio`
require a *disabled* one. Channels: DO/DI 1–4, ADC/DAC/LED 1–8 (DAC 0 =
all), GPIO by label (13, 25–32), switches 1–16 (0 = all off), Hall sensors
0–2; screener switches 1–7 (0 = all off), RF ADC 1–8, RTDs 1–8, ADS124S08
inputs 0–11 (12 = AINCOM).

| Command | Arguments | Ok reply values |
|---|---|---|
| `hello` | nonce (1–20 digits)[, leaseMs[, mode 0 take over / 1 adopt / 2 observe]] | `syncboard`, version, nonce, uptime ms, enabled, lease ms, hold left ms, off count, last off reason, its age ms, previous owner 0 none / 1 this nonce / 2 other, output lines dropped, partial lines discarded, replays dropped |
| `ka` | — | enabled, off count, last off reason (keepalive) |
| `lease` | [ms 250–600000] | lease ms |
| `hold` | ms (0 = release, 1000–43200000) | hold left ms |
| `ping` | — | `syncboard`, version, uptime ms |
| `status` | — | enabled, ledAttached, magnetAttached, syncMode, screenerAttached, lease ms, hold left ms, off count, last off reason, its age ms |
| `activity` | — | active-signal bitmask, imaging running |
| `enable` / `disable` | — | — (enable waits until the heartbeat has been off 2.5 s, see below; disable also ends a hold) |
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
| `calibrateLed` | channel, maxCurrentA | level-0 setpoint V, level-1 setpoint V, full-scale A, optical OK 0/1, count, then setpoint V / current A / optical mV per sweep point (blocks seconds; stores to EEPROM; firmware before 2.4.0 returns nothing) |
| `setLedLevel` | channel, level 0–1, feedback 0=current 1=optical | — |
| `switchLed` | channel, on | — (refused untimed > 30 % level) |
| `switchLedTimed` | channel, ms | — (≤ 30 min) |
| `disableLeds` | — | — |
| `measureLed` | channel | current A, optical mV |
| `measurePhotodiode` | channel | mV |
| `getLedSetup` | channel | level, current A, optical mV, max A |
| `setupMagnet` | — | — (re-run after every enable; parks both current setpoints, DAC2/DAC3, at zero current) |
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
bitmask for a conductor. Last-off reasons match `syncboard.OffReason`:
0 none since boot, 1 disable, 2 lease, 3 port closed, 4 takeover, 5 image
sequence timeout, 6 hold expired.

Disabling stops the heartbeat. The SyncBoard's watchdog (STWD100NY, timeout
1.12–2.24 s) only drops HB to the attached boards once it times out, so
`enable` waits until the heartbeat has been off for 2.5 s: the boards always
see the drop between a disable and the next enable. `disable` itself returns
at once.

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
the port. The board would turn itself off at the close anyway, and does so
however the program ends (an exception, Ctrl-C, a kill, a crash), so
`sb.close(disable=False)` just closes faster. To leave the board on after
the program ends, use `sb.close(hold_s=...)`, or `sb.hold(seconds)`, which
leaving the `with` block keeps. (`initialise()` and `disable()` end a
hold.)

`SyncBoard.connect()` opens the port exclusively: a second program gets
`syncboard.PortBusy` naming the one that has it, and a second connect in the
same program (a notebook re-running its connect cell) takes the port over.
It starts from a disabled board, turning off one that something else left
on; pass `recover="keep"` to adopt it as it is. `lease_s` sets the lease
(the keepalive paces itself to it), and `keepalive=False` makes a control
loop's own requests the only thing keeping the board on. A command that
needs an enabled system raises `syncboard.BoardDisabled`, whose message
says why the board is off. If the USB link drops, requests raise
`syncboard.LinkError`; the keepalive reconnects by itself (finding the
board by serial number, under a new device name if need be), or call
`sb.reconnect()`. Linux drops DTR when it re-probes the port, so unless it
was held the board is off afterwards: re-run `initialise`.

The USB link can also wedge: the firmware keeps running, but nothing gets
through, not even a reboot request, until the USB device is reset (seen
once, after USB-reset stress tests). So when the board does not answer a
connect within `timeout_s`, connect resets its USB device once, as
`usbreset 16c0:0483` does, and tries again; so does a reconnect (the
keepalive's too) whose board does not answer, and `python -m syncboard
status`, `off` and `hold`. `usb_reset=False` turns this off for the
connection. If a running program's requests keep timing out,
`sb.reconnect(usb_reset=True)` resets the link and resumes, and `python -m
syncboard reset` does it from a shell. No replug is needed, but the board
turns off (unless held), and the reset needs write access to the USB device
node, which the Teensy udev rule (`MODE:="0666"` for 16c0:04xx) gives. Only
a SyncBoard's Teensy (16C0:0483) that no other process has open is ever
reset; otherwise the timeout says why.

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
