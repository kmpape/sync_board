"""Holds one LED channel on at a fixed raw setpoint so it can be probed with a
DMM, and plots that channel's photodiode readout live while it is on.
Bring-up/debug only: use a current-limiting power resistor, not an LED
(with a resistor the photodiode just shows its dark level).

There is no raw-setpoint command, so this relies on a failed calibration
leaving the channel's DAC at the end of the phase-1 sweep (0.35 V, i.e.
~0.33 A requested above VL = 0.300 V). If calibration succeeds instead, the
DAC is reset to 0 and holding the channel on does nothing useful.

    uv run --group plot python scratch/hold_channel.py 2 [window_s]

Close the plot window (or press Ctrl+C) to switch the channel off.
"""

import collections
import sys
import threading
import time

import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation

from syncboard import CommandError, SyncBoard, SyncBoardError

channel = int(sys.argv[1]) if len(sys.argv) > 1 else 2
WINDOW_S = float(sys.argv[2]) if len(sys.argv) > 2 else 60.0


class Reader(threading.Thread):
    """Reads the photodiode as fast as the link allows into a deque of (t, mV)."""

    def __init__(self, sb: SyncBoard):
        super().__init__(daemon=True)
        self.sb = sb
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.t0 = time.monotonic()
        self.data = collections.deque()
        self.error = ""

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                mv = self.sb.leds.measure_photodiode(channel)
                error = ""
            except SyncBoardError as exc:
                mv, error = float("nan"), str(exc)
                self.stop.wait(0.5)
            t = time.monotonic() - self.t0
            with self.lock:
                self.data.append((t, mv))
                while self.data and self.data[0][0] < t - WINDOW_S:
                    self.data.popleft()
                if error and error != self.error:
                    print(f"  [{t:7.1f} s] photodiode: {error}")
                self.error = error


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
    try:
        print(f"\nChannel {channel} held on, setpoint 0.35 V. Measure with a DMM:")
        print("  across the load resistor          : ~VLedA (about 6 V) if current flows")
        print("  Sw2 pin 2 (DAC) / Opa2 pin 3      : 0.35 V")
        print("  Opa1 pin 1 / M1 gate              : near 5 V (loop can't reach 0.33 A into 115 ohm)")
        print("  Opa3 pin 5 (CurrentSense)         : 0.300 V + 0.15 V/A x I  (115 ohm: ~0.308 V)")
        print("  Opa3 pin 8 to pin 1 (shunt, at IC): 3 mohm x I  (115 ohm: ~0.16 mV)")
        print("\nClose the plot window to switch off.")

        reader = Reader(sb)
        fig, ax = plt.subplots(figsize=(9, 4.5))
        fig.canvas.manager.set_window_title(f"Channel {channel} photodiode")
        (line,) = ax.plot([], [], ".-", ms=3, lw=1)
        ax.set_xlabel("Time since on (s)")
        ax.set_ylabel("Photodiode (mV, less 0.3 V offset)")
        ax.grid(True, alpha=0.3)
        fig.tight_layout()

        def update(_frame):
            with reader.lock:
                points = list(reader.data)
                error = reader.error
            line.set_data([p[0] for p in points], [p[1] for p in points])
            good = [v for _, v in points if v == v]  # drop NaNs
            if error:
                title = f"error: {error}"
            elif good:
                recent = good[-20:]
                mean = sum(recent) / len(recent)
                title = (f"latest {good[-1]:.1f} mV   mean of last {len(recent)} {mean:.1f} mV"
                         f"   range {min(good):.1f} to {max(good):.1f} mV")
            else:
                title = "waiting for readings..."
            ax.set_title(title, fontsize=9, loc="right")
            ax.relim()
            ax.autoscale_view(scalex=False)
            t_now = time.monotonic() - reader.t0
            ax.set_xlim(max(0.0, t_now - WINDOW_S), max(t_now, 10.0))
            return (line,)

        anim = FuncAnimation(fig, update, interval=200, cache_frame_data=False)  # noqa: F841
        reader.start()
        try:
            plt.show()
        except KeyboardInterrupt:
            pass
        reader.stop.set()
        reader.join(timeout=5)
    finally:
        sb.leds.off(channel)
        print(f"Channel {channel} off.")
