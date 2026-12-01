"""Holds one LED channel on at a fixed raw setpoint so it can be probed with a
DMM. Bring-up/debug only: use a current-limiting power resistor, not an LED.

There is no raw-setpoint command, so this relies on a failed calibration
leaving the channel's DAC at the end of the phase-1 sweep (0.35 V, i.e.
~0.33 A requested above VL = 0.300 V). If calibration succeeds instead, the
DAC is reset to 0 and holding the channel on does nothing useful.

    uv run python scratch/hold_channel.py 2
"""

import sys

from syncboard import CommandError, SyncBoard

channel = int(sys.argv[1]) if len(sys.argv) > 1 else 2

with SyncBoard.connect() as sb:
    sb.initialise(led_board=True)

    try:
        sb.leds.calibrate(channel=channel, max_current_a=0.05)
        print(f"Calibration of channel {channel} succeeded, so its DAC is back at 0 V;"
              " this channel's sense path is working. Nothing to hold.")
        sys.exit(0)
    except CommandError as exc:
        print(f"Calibration failed as expected: {exc}")

    sb.leds.on(channel)  # level is 0, so the untimed-on guard allows this
    print(f"\nChannel {channel} held on, setpoint 0.35 V. Measure with a DMM:")
    print("  across the load resistor          : ~VLedA (about 6 V) if current flows")
    print("  Sw2 pin 2 (DAC) / Opa2 pin 3      : 0.35 V")
    print("  Opa1 pin 1 / M1 gate              : near 5 V (loop can't reach 0.33 A into 115 ohm)")
    print("  Opa3 pin 5 (CurrentSense)         : 0.300 V + 0.15 V/A x I  (115 ohm: ~0.308 V)")
    print("  Opa3 pin 8 to pin 1 (shunt, at IC): 3 mohm x I  (115 ohm: ~0.16 mV)")
    try:
        input("\nPress Enter to switch off...")
    finally:
        sb.leds.off(channel)
