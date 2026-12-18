"""Disco routine for the LEDs on the LED board.

Loops a set of beat-synced patterns across the attached channels: wave
(staggered breathing), chase, bounce, pairs, sparkle, build (a chase that
doubles its speed every bar) and strobe (ending on a one-beat hit).

Every flash is a firmware-timed pulse (switchLedTimed), so no LED is left on
without a timer, and each goes off by itself even if this script stalls.
Leaving the script, Ctrl-C included, turns everything off and disables the
board.

    uv run python scratch/disco.py                    # channels 1 2 7 8, 120 BPM
    uv run python scratch/disco.py --bpm 128 --peak 0.5
    uv run python scratch/disco.py --sections wave chase bounce --loops 1
    uv run python scratch/disco.py --dry-run          # no board: draws the lights here

The channels must already be calibrated (calibrateLed). Any that aren't are
skipped. --channels sets the order the chases run in, so list them in
physical order. Strobe, sparkle and the end of build flash at 8-16 Hz at
120 BPM: leave them out with --sections if anyone nearby is photosensitive.
"""

import argparse
import math
import random
import time

from syncboard import BoardDisabled, CommandError, SyncBoard

MIN_LEVEL = 0.01   # just above turn-on: the bottom of a breath, never level 0
UPDATE_S = 0.02    # level update period while breathing (50 Hz)
GLYPHS = " ░▒▓█"   # --show / --dry-run display, by level relative to --peak


class Rig:
    """The LEDs on a beat clock. Patterns call flash() or hold() and then
    wait() for the next step. The clock is absolute, so request latency does
    not make the beat drift."""

    def __init__(self, leds, channels, bpm, peak, show=False):
        self.leds = leds
        self.layout = list(channels)     # fixed, for the display
        self.channels = list(channels)   # still working
        self.beat_s = 60.0 / bpm
        self.peak = peak
        self.show = show
        self.section = ""
        self._level = {}                 # last level sent, per channel
        self._lit_until = {}             # perf_counter time each pulse ends
        self._next = time.perf_counter()

    def wait(self, beats):
        """Sleeps until `beats` after the previous step."""
        self._next += beats * self.beat_s
        while True:
            now = time.perf_counter()
            if self.show:
                self._draw(now)
            left = self._next - now
            if left <= 0:
                break
            time.sleep(min(left, UPDATE_S) if self.show else left)
        if -left > self.beat_s:
            # More than a beat behind (a USB hiccup): restart the clock
            # rather than rush through the missed steps.
            self._next = time.perf_counter()

    def set_level(self, ch, level):
        level = round(min(max(level, MIN_LEVEL), 1.0), 3)
        if ch in self.channels and self._level.get(ch) != level:
            if self._send(ch, self.leds.set_level, level):
                self._level[ch] = level

    def flash(self, chans, level, beats):
        """Pulses `chans` at `level` for `beats`."""
        chans = list(chans)
        for ch in chans:
            self.set_level(ch, level)
        self._pulse(chans, beats * self.beat_s)

    def hold(self, chans, beats):
        """Keeps `chans` lit for the next `beats`, restarting any timer.
        The pulse outlasts the beats by 0.25 s so the light doesn't drop out
        before the next hold(); all_off() ends it."""
        chans = [ch for ch in chans if ch in self.channels]
        for ch in chans:
            self._send(ch, self.leds.off)
        self._pulse(chans, beats * self.beat_s + 0.25)

    def all_off(self):
        self.leds.all_off()
        self._lit_until.clear()

    def _pulse(self, chans, seconds):
        for ch in chans:
            if ch in self.channels and self._send(ch, self.leds.pulse, seconds * 1000.0):
                self._lit_until[ch] = time.perf_counter() + seconds

    def _send(self, ch, fn, *args):
        """Sends one LED command. A channel that refuses one is dropped from
        the show, and the rest carry on."""
        try:
            fn(ch, *args)
            return True
        except BoardDisabled:
            raise
        except CommandError as exc:
            print(f"\nLED {ch}: {exc}; dropping it from the show")
            self.channels.remove(ch)
            if not self.channels:
                raise SystemExit("No LEDs left.")
            return False

    def _draw(self, now):
        cells = []
        for ch in self.layout:
            lit = ch in self.channels and now < self._lit_until.get(ch, 0.0)
            v = self._level.get(ch, 0.0) / self.peak if lit else 0.0
            glyph = GLYPHS[min(len(GLYPHS) - 1, math.ceil(v * (len(GLYPHS) - 1)))]
            cells.append(f"{ch} {glyph * 4}")
        print(f"\r  {self.section:<8} " + "  ".join(cells), end="", flush=True)


# ---- Patterns: each takes the rig and a length in bars (4 beats) ----------

def wave(rig, bars):
    """Every LED breathes once a bar, each a quarter-cycle behind the last."""
    steps = max(1, round(4 * rig.beat_s / UPDATE_S))
    for _ in range(bars):
        for k in range(steps):
            chs = rig.channels
            for i, ch in enumerate(list(chs)):
                phase = k / steps - i / len(chs)
                rig.set_level(ch, rig.peak * 0.5 * (1.0 - math.cos(2.0 * math.pi * phase)))
            if k == 0:
                rig.hold(chs, 4)
            rig.wait(4 / steps)
    rig.all_off()


def chase(rig, bars, step=0.5, gate=0.6):
    """One LED at a time, round the ring, on the eighths."""
    for i in range(round(bars * 4 / step)):
        chs = rig.channels
        rig.flash([chs[i % len(chs)]], rig.peak, step * gate)
        rig.wait(step)


def bounce(rig, bars, step=0.5, gate=0.6):
    """Back and forth along the row: 1 2 7 8 7 2 1 ..."""
    for i in range(round(bars * 4 / step)):
        chs = rig.channels
        path = chs + chs[-2:0:-1]
        rig.flash([path[i % len(path)]], rig.peak, step * gate)
        rig.wait(step)


def pairs(rig, bars):
    """Alternate LEDs swap on every beat, accented on the downbeat."""
    for beat in range(bars * 4):
        group = rig.channels[beat % 2::2]
        rig.flash(group, rig.peak if beat % 4 == 0 else 0.5 * rig.peak, 0.5)
        rig.wait(1)


def sparkle(rig, bars, step=0.25):
    """A random LED at a random brightness on every sixteenth."""
    last = None
    for _ in range(round(bars * 4 / step)):
        ch = random.choice([c for c in rig.channels if c != last] or rig.channels)
        rig.flash([ch], rig.peak * random.uniform(0.3, 1.0), step * 0.5)
        last = ch
        rig.wait(step)


def build(rig, bars):
    """A chase that doubles its speed every bar."""
    step = 0.5
    for _ in range(bars):
        chase(rig, 1, step=step)
        step /= 2


def strobe(rig, bars, step=0.25, flash_s=0.02):
    """Everything together on the sixteenths, then a one-beat hit."""
    for _ in range(round(bars * 4 / step)):
        rig.flash(rig.channels, rig.peak, flash_s / rig.beat_s)
        rig.wait(step)
    rig.flash(rig.channels, rig.peak, 1)
    rig.wait(2)


SET = [(wave, 2), (chase, 4), (bounce, 4), (pairs, 4), (sparkle, 4), (build, 3), (strobe, 2)]


class FakeLeds:
    """Stands in for sb.leds in --dry-run, refusing a pulse on a channel
    whose timer is still running, as the firmware does."""

    def __init__(self):
        self._until = {}

    def set_level(self, ch, level):
        pass

    def pulse(self, ch, duration_ms):
        now = time.perf_counter()
        if self._until.get(ch, 0.0) > now:
            raise CommandError("switchLedTimed", f"LED {ch} is already on a timer")
        self._until[ch] = now + duration_ms / 1000.0

    def off(self, ch):
        self._until.pop(ch, None)

    def all_off(self):
        self._until.clear()


def preflight(leds, channels, peak):
    """Returns the channels that are calibrated, and prints their currents."""
    ready = []
    for ch in channels:
        try:
            leds.set_level(ch, MIN_LEVEL)
            full_a = leds.get_setup(ch).max_current_a
        except BoardDisabled:
            raise
        except CommandError as exc:
            print(f"LED {ch}: skipped ({exc.message})")
            continue
        print(f"LED {ch}: full scale {full_a * 1e3:.0f} mA, peak {peak * full_a * 1e3:.0f} mA")
        ready.append(ch)
    return ready


def run(rig, sections, loops):
    n = 0
    while loops == 0 or n < loops:
        for fn, bars in sections:
            rig.section = fn.__name__
            if not rig.show:
                print(f"{fn.__name__} ({bars} bars)")
            fn(rig, bars)
        n += 1


def main():
    names = [fn.__name__ for fn, _ in SET]
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--channels", type=int, nargs="+", default=[3, 4, 6, 8],
                   help="LED channels in physical order (default: 3 4 6 8)")
    p.add_argument("--bpm", type=float, default=120.0, help="tempo, 60-200 (default: 120)")
    p.add_argument("--peak", type=float, default=0.3,
                   help="brightest level, 0-1 of each LED's calibrated range (default: 0.3)")
    p.add_argument("--sections", nargs="+", choices=names, default=names,
                   help="sections to play, in set order (default: all)")
    p.add_argument("--loops", type=int, default=0,
                   help="times through the set; 0 runs until Ctrl-C (default: 0)")
    p.add_argument("--show", action="store_true", help="draw the lights in the terminal too")
    p.add_argument("--dry-run", action="store_true", help="no board; just draw the lights")
    args = p.parse_args()

    if not 60.0 <= args.bpm <= 200.0:
        p.error("--bpm must be 60-200")  # keeps every pulse well inside the firmware's 10 s cap
    if not 0.0 < args.peak <= 1.0:
        p.error("--peak must be in (0, 1]")
    if len(set(args.channels)) != len(args.channels) or not all(1 <= c <= 8 for c in args.channels):
        p.error("--channels must be distinct, each 1-8")
    sections = [(fn, bars) for fn, bars in SET if fn.__name__ in args.sections]

    if args.dry_run:
        rig = Rig(FakeLeds(), args.channels, args.bpm, args.peak, show=True)
        try:
            run(rig, sections, args.loops)
        except KeyboardInterrupt:
            pass
        print()
        return

    with SyncBoard.connect() as sb:          # leaving the block disables the board
        sb.initialise(led_board=True)
        channels = preflight(sb.leds, args.channels, args.peak)
        if not channels:
            raise SystemExit("No calibrated LEDs among the channels given.")
        rig = Rig(sb.leds, channels, args.bpm, args.peak, show=args.show)
        try:
            run(rig, sections, args.loops)
        except KeyboardInterrupt:
            pass
        finally:
            if args.show:
                print()
            sb.leds.all_off()
            print("Lights off.")


if __name__ == "__main__":
    main()
