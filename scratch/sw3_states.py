"""Steps one LED channel's readback switch Sw3 (signal DB) through its states
so its pins can be checked with a DMM. Bring-up/debug only; stock firmware.

    uv run python scratch/sw3_states.py 1      # the suspect channel
    uv run python scratch/sw3_states.py 2      # a good channel, for comparison

Sw3 (LEDDrive1.SchDoc): 1 NO = OpticalSense, 2 GND, 3 NC = CurrentSense,
4 COM = ADC, 5 V+ = 5V, 6 IN = DB. DB1..DB8 come from PCA9685 (PWM1, 0x50)
pins 15..22 (LED8..LED15), 3V3 logic, outputs enabled only while HB is up.

Needs the channel calibrated (step C runs the LED in current mode at level
0.1). Each step waits for Enter. The LED is turned off and the board
disabled at the end, or on Ctrl-C.
"""

import statistics as st
import sys

from syncboard import FeedbackMode, SyncBoard

ch = int(sys.argv[1]) if len(sys.argv) > 1 else 1
LEVEL = 0.1  # ~0.47 A on a 5 A calibration: CurrentSense rises ~70 mV


def adc_mv(sb):
    """Readback in mV above 0.3 V. Also drives DB high (optical side)."""
    return st.fmean(sb.leds.measure_photodiode(ch) for _ in range(20))


with SyncBoard.connect() as sb:
    sb.initialise(led_board=True)  # enable resets every DB low, DAC 0, LED off
    try:
        sb.leds.set_level(ch, LEVEL, FeedbackMode.CURRENT)  # DAC only, LED stays off
        input(f"\nA) DB{ch} LOW (readback = current), LED off.\n"
              f"   Expect: Sw3-{ch} pin 6 (IN) ~0 V, pin 5 = 5 V, pin 2 = 0 V,\n"
              f"   PCA9685 pin {14 + ch} ~0 V. Enter for next...")
        print(f"   readback now {adc_mv(sb):+.1f} mV (this read switched DB{ch} high)")
        input(f"\nB) DB{ch} HIGH (readback = optical), LED off.\n"
              f"   Expect: PCA9685 pin {14 + ch} ~3.3 V and Sw3-{ch} pin 6 ~3.3 V.\n"
              f"   Pins 1, 3, 4 all ~0.30 V here (no current, no light). Enter for next...")
        sb.leds.on(ch)
        print(f"   LED on at level {LEVEL}; readback {adc_mv(sb):+.1f} mV "
              f"(a stuck switch shows ~+70 mV, a working one ~0)")
        input(f"\nC) DB{ch} HIGH, LED ON (~0.47 A).\n"
              f"   Expect: pin 3 (NC, CurrentSense) ~0.37 V, pin 1 (NO, OpticalSense) ~0.30 V,\n"
              f"   pin 4 (COM) = pin 1. If pin 4 = pin 3 the switch is not switching.\n"
              f"   Enter to finish...")
    except KeyboardInterrupt:
        pass
    finally:
        try:
            sb.leds.off(ch)
        except Exception:
            pass
        sb._t.request("disable")
        print("LED off, board disabled")
