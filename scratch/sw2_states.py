"""Steps one LED channel's Sw2 through its states so its COM pins can be
checked with a DMM. Bring-up/debug only; stock firmware.

    uv run python scratch/sw2_states.py 6

Each step waits for Enter. The board is disabled at the end, or on Ctrl-C.
"""

import sys

from syncboard import CommandError, SyncBoard

ch = int(sys.argv[1]) if len(sys.argv) > 1 else 6

with SyncBoard.connect() as sb:
    sb.initialise(led_board=True)  # channel off, DAC 0, current feedback
    try:
        input(f"\nA) ch{ch} OFF, DAC 0 V (Enable low).\n"
              "   Expect: pin 10 = pin 9 (~0.28 V), pin 2 = 0 V, pin 6 = pin 7 (~0.30 V)."
              "  Enter for next...")
        try:
            sb.leds.calibrate(channel=ch, max_current_a=0.1)
            print("Calibration succeeded, so this channel works; nothing to test.")
            sys.exit(0)
        except CommandError:
            pass  # expected: leaves the DAC at 0.35 V with the channel off
        input(f"\nB) ch{ch} OFF, DAC 0.35 V.\n"
              "   Expect: pin 2 = 0.35 V, but pin 10 still = pin 9 (~0.28 V)."
              "  Enter for next...")
        sb.leds.on(ch)
        input(f"\nC) ch{ch} ON, DAC 0.35 V (Enable high).\n"
              "   Expect: pin 10 = pin 2 (0.35 V), pin 6 = pin 7 (~0.30 V)."
              "  Enter to finish...")
    except KeyboardInterrupt:
        pass
    finally:
        try:
            sb.leds.off(ch)
        except Exception:
            pass
        sb._t.request("disable")
        print("channel off, board disabled")
