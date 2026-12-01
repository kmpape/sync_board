"""Holds one LED channel in a fixed state so its drive chain can be probed.
Bring-up/debug only. Needs the debug firmware's setLedRaw command.

    uv run python scratch/probe_channel.py 4 on 120    # held on at 0.34 V (~0.27 A)
    uv run python scratch/probe_channel.py 5 cal 120   # calibrate, then held off
    uv run python scratch/probe_channel.py 5 off 120   # enabled, channel held off

Prints the channel's current every 2 s. Ctrl-C ends early; the channel is
switched off and the board disabled either way.
"""

import sys
import time

from syncboard import CommandError, SyncBoard

ch, mode, secs = int(sys.argv[1]), sys.argv[2], float(sys.argv[3])


def current_ma(sb):
    v = sum(float(sb._t.request("readAdc", ch, 1)[0]) for _ in range(10)) / 10
    return (v - 0.300) / 0.15 * 1e3


with SyncBoard.connect() as sb:
    sb.initialise(led_board=True)
    try:
        sb._t.request("setLedRaw", ch, 0.0)  # current feedback, DAC 0, off
        time.sleep(1)
        print(f"ch{ch} off before test: {current_ma(sb):6.0f} mA", flush=True)
        if mode == "cal":
            try:
                sb.leds.calibrate(channel=ch, max_current_a=0.1)
                print("calibrate OK; channel now off with DAC 0", flush=True)
            except CommandError as exc:
                print(f"calibrate failed: {exc}", flush=True)
        elif mode == "off":
            print("board enabled, channel held off with DAC 0", flush=True)
        else:
            sb._t.request("setLedRaw", ch, 0.34)
            sb._t.request("switchLed", ch, 1)
            print("channel on, setpoint 0.34 V (~0.27 A)", flush=True)
        t_end = time.time() + secs
        while time.time() < t_end:
            print(f"{time.strftime('%H:%M:%S')}  {current_ma(sb):6.0f} mA", flush=True)
            time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        sb._t.request("switchLed", ch, 0)
        sb._t.request("setLedRaw", ch, 0.0)
        sb._t.request("disable")
        print("channel off, board disabled", flush=True)
