"""Asks for the photodiode to be uncovered/covered in turn and compares the
optical readback, to separate light from electrical pickup. Debug only.

    .venv/bin/python scratch/pd_cover_test.py 2 [rounds]

Needs the channel calibrated. CURRENT mode at levels 0.1 and 0.2 (0.6 s
pulses), then OPTICAL at 0.2 (30 ms pulses, as a blocked photodiode could
drive the LED to its limit). All pulses are timed by the firmware. Results
are also written to scratch/pd_cover_ch<N>.json.
"""

import json
import pathlib
import statistics as st
import sys
import time

from syncboard import FeedbackMode as F
from syncboard import SyncBoard

ch = int(sys.argv[1])
rounds = int(sys.argv[2]) if len(sys.argv) > 2 else 2


def read(sb, seconds):
    """Mean of raw ADC reads (mV); does not move the readback switch."""
    v, t0 = [], time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        v.append(float(sb._t.request("readAdc", ch, 1)[0]) * 1000)
    return st.fmean(v)


def point(sb, mode, level, ms):
    """(LED current in A, optical rise above LED-off in mV)"""
    rise = []
    for optical in (False, True):
        sb.disable()
        sb.initialise(led_board=True)  # readback = current on every channel
        if optical:
            sb.leds.measure_photodiode(ch)  # readback = optical, stays there
        dark = read(sb, 0.4)
        sb.leds.set_level(ch, level, mode)
        sb.leds.pulse(ch, ms)
        rise.append(read(sb, ms / 1000 - 0.003) - dark)
        sb.leds.off(ch)
        time.sleep(0.1)
    return rise[0] / 150, rise[1]


TESTS = [(F.CURRENT, 0.1, 600), (F.CURRENT, 0.2, 600), (F.OPTICAL, 0.2, 30)]
results = []
with SyncBoard.connect() as sb:
    sb.initialise(led_board=True)
    # A readback stuck on the current sense calibrates "optical" as 150 mV/A.
    # OPTICAL levels then ask for far too much light (7 A seen at level 0.2).
    sb.leds.set_level(ch, 0.01, F.CURRENT)
    cal = sb.leds.get_setup(ch)
    if abs(cal.optical_mv / cal.current_a - 150) < 15:
        print("Optical calibration looks like the current sense (150 mV/A): "
              "skipping the OPTICAL pulses.")
        TESTS = [t for t in TESTS if t[0] is not F.OPTICAL]
    try:
        for r in range(rounds):
            for state in ("UNCOVERED", "COVERED"):
                input(f"\n>>> Round {r + 1}/{rounds}: photodiode {state}, then press Enter... ")
                for mode, level, ms in TESTS:
                    amps, mv = point(sb, mode, level, ms)
                    results.append(dict(round=r + 1, state=state, mode=mode.name,
                                        level=level, amps=amps, optical_mv=mv))
                    print(f"  {mode.name:7s} {level:.1f}: {amps:6.3f} A, optical +{mv:5.1f} mV",
                          flush=True)
    finally:
        sb.leds.all_off()
        sb.disable()
        out = pathlib.Path(__file__).with_name(f"pd_cover_ch{ch}.json")
        out.write_text(json.dumps(results, indent=1))
        print(f"\nLED off, board disabled. Saved {out}")
