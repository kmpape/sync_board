# Magnet board bring-up

Bring-up notes for the magnet board (Altium project in
`hardware/MagnetBoard/`). It drives the electromagnet coil from an OPA549
power op-amp in a closed current loop, and reads the coil current, the coil
voltage, three Hall sensors and three INA inputs. Driver: `src/Magnet.{h,cpp}`,
Python `sb.magnet`.

The first board was brought up on 2026-12-28/29. It now works apart from the
open items at the end. Every fault found on it is listed under
[Faults found on the first build](#faults-found-on-the-first-build), with the
symptom that gave it away.

You need the board's own supply on its power jack, a working SyncBoard, a coil
on the Magnet connector, a multimeter and a scope.

## How the board works

**Connection.** The board's H1 connects to SyncBoard H2. The cable mirrors the
signal rows: SyncBoard H2 pin n meets magnet H1 pin 31 − n (pins 11–20), and
pins 1–10 are GND on both.

| Signal | SyncBoard | Magnet H1 | Use |
|--------|-----------|-----------|-----|
| d29_E (GPIO29, Teensy 16) | H2-11 via J1-20 (1-2) | 20 | magnet Enable |
| d30_E (GPIO30, Teensy 17) | H2-13 via J1-21 (1-2) | 18 | output select, low = NC (DAC3), high = NO (DAC2) |
| HB | H2-14 | 17 | heartbeat |
| SCL0 / SDA0 | H2-15 / H2-17 | 16 / 14 | I2C: ADC 0x4A, DAC 0x54 |
| 3V3 | H2-12 | 19 | not used (R_3V3 is NC) |

GPIO29/30 are unshifted 3.3 V lines. J1-20 and J1-21 must be on 1-2 (the
expansion side), not toward Ain0/Ain1.

**Power.** The jack (VIn) feeds the Vreg1 switcher (6V5), then two ADM7150
LDOs: 5V (VReg2) and 3V3In (VReg3, the ADC and DAC digital supply). The
ADR4533 (Ref1, fed from 5V) makes 3V3Ref. That is the ADC reference, the DAC
VREFIN (both through 0 Ω links R13-3/R13-2), the INA296 REF1, and the source
of the 2.5V buffer (Opa4: 3V3Ref × 10k/13.3k = 2.48 V). The ±24 V rails are
two UWE-24/5 bricks (PSU1, PSU2). They switch on with Enable = d29_E AND HB
(AND1), which also drives the OPA549 enable. GND and GNDN (power ground) join
at JG1. LED2 and LED3 show +24 V and −24 V.

**Current loop.** The setpoint comes from DAC3 (NC) or DAC2 (NO). J3 and J2
each pick the raw DAC (2-3, as fitted) or an RC-filtered copy (1-2). Sw1
(TS5A3160, IN = d30_E) passes one of them to the integrator (Opa3), which
compares it with the current monitor and drives the OPA549. The output then
runs through the relay (DAC1 through the DGD0211 gate driver; DAC1 = 0 V
closes it), the coil, and the 25 mΩ shunt R4-1 to GNDN. The INA296A2 (gain 20,
REF = 3V3Ref/2) reads the shunt: 1.65 V at 0 A, 0.5 V/A.

**ADC channels** (ADS7828, `sb.magnet.read_adc(ch)`):

| ch | Signal |
|----|--------|
| 1 | VCurrent, the INA296 current monitor |
| 2 | VCoil: coil node through R14 24k, with R8-3 1k to the 2.5V buffer (scale unexplained, see open items) |
| 3–5 | Hall1–3 signal through 10k, 20k to GND (×2/3) |
| 6–8 | H2-3, H2-2, H2-1 MAX4208 INA outputs |

The Hall connectors are pin 1 = +5 V, pin 2 = GND, pin 3 = signal.

## Bring-up order

Each step only drives what the one before it has proven.

1. **Passive** (Enable off, `sb.initialise(magnet_board=True)` then
   `read_adc`): check the I2C scan and all eight channels against the
   known-good values below. A Hall input with nothing connected should read
   about 40 mV. Full scale there means the ADC or the 5 V side is wrong.
2. **Relay**: toggle DAC1 between 0 and 3.3 V. You should hear it, and ch2
   moves by about 20 mV.
3. **Small coil currents**:
   - Close the relay, park DAC2 and DAC3 near zero current (about 1.63 V) and
     Enable for a few seconds.
   - Step DAC3 by ±20–50 mV and read ch1, aborting if it moves more than
     ~0.15 V from zero.
   - Watch LED3: it must stay steady. Dim or flashing means the −24 V brick
     is in hiccup.
   - The current must go both ways.
4. **Select**: under NC the current follows DAC3 only; under NO it follows
   DAC2 only.
5. **Calibration**: `sb.magnet.calibrate()`, then
   `sb.magnet.calibrate_hall(id)` with a sensor near the magnet. The
   calibration is held in RAM only, so a reboot or reflash loses it.

## Known-good values (first board, 2026-12-29)

These were measured with the coil connected.

**Enable off:**

| Reading | Value |
|---------|-------|
| I2C scan | 0x08, 0x40, 0x48, 0x4A, 0x54, 0x60, 0x70 (0x08 not identified, see open items) |
| ch1 | 1.68–1.695 V (only an idle state; zero current reads ~1.65 V once enabled) |
| ch2 | 2.24–2.28 V |
| Hall inputs, nothing connected | ~0.042 V |
| ch6 / ch7 / ch8 | 0.032 / 0.032 / 0.050 V |

**Enabled:**

| Reading | Value |
|---------|-------|
| Zero-current reference (relay open) | 1.649–1.662 V |
| ch1 jump at turn-on | 47–67 mV |
| DAC3 = 1.68 V | ch1 1.717 V (about +134 mA), repeatable within 1 mV |
| Calibration: 0 A at | DAC 1.623–1.630 V (NC and NO) |
| Calibration: slope | 1.06–1.29 monitor V per DAC V, about 2.1–2.6 A/V (±10% run to run, see open items) |

`set_current` takes monitor volts, not amps: 1 unit ≈ 2 A.

**Hall sensors.** One sensor was moved between the three connectors and
placed arbitrarily near the magnet. Each channel sat at 0.68–0.69 V at zero
current and responded about −80 to −105 mV/A, depending on placement. Noise
was ~4–5 mV RMS per reading.

## Faults found on the first build

1. **ADC1 (ADS7828E-Q1) damaged.**
   - *Symptom:* pin 1 measured 1.66 V but read 2.01 V. Pin 2 measured 2.44 V
     but read 3.02 V. All Hall channels read full scale. Pin 1 was also an
     open joint.
   - *Check:* the same driver code read the SyncBoard's ADC correctly
     (DAC1 → ADC1 loopback within 9 mV), which ruled out software.
   - *Fix:* replaced the chip.
2. **TVS5 fitted backwards.**
   - *Background:* the schematic shows a bidirectional part, marked not
     fitted. A unidirectional 24 V TVS was fitted. Its band (cathode) must
     face GNDN, because −24 V is the more negative node.
   - *Symptom:* fitted the other way it conducts forward. The −24 V brick
     hiccups (LED3 dim and flashing with Enable on) and the current can't go
     below zero.
   - *Fix:* flipped it. If TVS4 is fitted, its band goes to +24 V.
3. **SyncBoard H2 pin 13 open joint** (pad at 3.3 V, leg not).
   - *Symptom:* output select stuck on NC. Calibration failed on the NO
     output with "0 A at −2.97 V is implausible".
   - *Fix:* reflowed.
4. **Hall sensor cable shorted 5 V to GND.** It pulls down the board's 5 V
   rail, which also feeds the reference, the INA296 and the op-amps, so every
   reading goes wrong at once:
   - empty Hall inputs read 1.2 V and 3.3 V;
   - ch1 read 3.04 V at zero current;
   - the Hall channel swung rail to rail.

   *Fix:* repaired the cable. If several unrelated channels go wrong
   together, unplug the Hall sensors first.
5. **Firmware.** The AD5669R powers up at 0 V, which on DAC2/DAC3 commands
   full negative current. Fixed in fw 2.4.1: `setupMagnet` parks both
   setpoints at zero current before powering the DAC.

## Hazards

- The OPA549 tab is at −24 V. On this board heatsink1's surface doesn't
  conduct, but fit an insulating pad and a shoulder washer anyway: a scratch
  would put −24 V on the heatsink.
- TVS1 on the coil node is an SM15T24CA: standoff 20.5 V, breakdown
  22.8–25.2 V. With the relay closed and no coil, the loop drives the OPA549
  to its rail and TVS1 could take the 3 A current limit. Don't enable with
  the relay closed and no coil.
- Calibrate before using `set_current`. Uncalibrated, the parked setpoint is
  the design's 1.65 V, about +70 mA on this board.

## Open items

- **VCoil (ch2) scale.** At zero current ch2 reads 2.24 V, and it changes
  about 0.7 V/A. The 24k/1k divider to 2.48 V predicts 2.38 V and about
  0.19 V/A for a 4.8 Ω coil. Either the divider or the 2.5V net differs from
  the schematic, or the coil resistance is not what we assumed. Measure the
  2.5V net, ch2's pin and the coil voltage at a held current.
- **Current calibration precision.** `calibrateOutput` sweeps only 30 mV
  (1.64–1.67 V) against ~6 mV of monitor noise, so the slope scatters ±10%
  between runs. The Hall calibration inherits that error. Widening the sweep,
  e.g. to 1.58–1.70 V (about −0.2 to +0.35 A), should tighten it.
- **Hall transfer constants.** The firmware assumes 6 mV/G and 2.515 V at
  zero field (1.6766 V at the ADC). The sensor used here sits at ~1.0 V, so
  `read_hall` shows about −25 mT that is offset, not field. The constants need
  the sensor's datasheet.
- **0x08 on the I2C scan.** Probably the unpowered screener's ISO1640.
  Rescan with the screener unplugged to confirm.
- **Empty Hall inputs read ~42 mV, not 0 V.** That is more than the ADC's
  offset spec (±3 LSB, about 2.4 mV) but harmless.
