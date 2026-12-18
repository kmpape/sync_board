"""Minimal LED on/off GUI for optics alignment (what optics_alignment.py does).

Run with ``uv run python scratch/optics_alignment_gui.py``. Closing the
window turns the LEDs off, disables the system and closes the port.

"On", "Pulse", "Hold" and "Calibrate" enable the system first if it is
disabled; "Disable" puts every output into a safe state until the next of
those.

"Hold" keeps the LED on at any level by re-issuing a timed pulse every 10 s
(the firmware refuses an untimed "On" above 30 % of the calibrated range,
and a timed pulse above 10 s). Expect a ~100 ms blink at each re-issue.
"Off" stops it.

Firmware warnings (e.g. a calibration truncated by the over-current trip)
are shown in the status line as well as on the terminal.

The two plots on the right show the last 10 s of the LED current sense (A)
and the optical monitor (photodiode, mV) for the active channel: the one last
switched on, pulsed, held or calibrated (the spinbox channel until then).
They keep reading after "Off", so you can see the light go. A background
thread reads both with ``sb.leds.measure`` (each point is a 50-read average
per signal, ~100 ms, so ~8 points/s), and buttons wait for the read in
progress. Readings pause while a calibration runs or the system is disabled.

``measure`` needs the channel calibrated (it subtracts the zero references
found then). On an uncalibrated channel the current plot stays empty and the
optical plot falls back to ``measure_photodiode`` (generic 0.3 V dark offset
instead), so its level shifts a little once you calibrate. The ADC clips at
about 3000 mV.
"""
import collections
import logging
import math
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

from syncboard import BoardDisabled, CommandError, FeedbackMode, SyncBoard

PLOT_WINDOW_S = 10.0
REDRAW_MS = 50


def main():
    with SyncBoard.connect() as sb:  # auto-discovers the port
        sb.initialise(led_board=True)

        root = tk.Tk()
        root.title("LED alignment")
        ch = tk.IntVar(value=5)
        level = tk.DoubleVar(value=0.05)
        feedback = tk.StringVar(value="CURRENT")
        pulse_ms = tk.DoubleVar(value=100)
        max_current = tk.DoubleVar(value=5.0)
        status = tk.StringVar()
        system = tk.StringVar()
        hold_job = [None]  # pending root.after() id while "Hold" is active
        redraw_job = [None]  # pending root.after() id of the next plot redraw
        # Shared with the reader thread; data_lock guards the deques and plot_ch.
        data_lock = threading.Lock()
        plot_ch = [ch.get()]  # channel the plots are showing
        current_samples = collections.deque()  # (time.monotonic(), A)
        optical_samples = collections.deque()  # (time.monotonic(), mV)
        uncalibrated = set()  # channels measure() refused; read with measure_photodiode
        reader_note = [""]  # why the reader is paused, shown in the plot titles
        stop_reader = threading.Event()

        pending_status = collections.deque()  # messages logged off the Tk thread

        class StatusHandler(logging.Handler):
            def emit(self, record):
                if threading.current_thread() is threading.main_thread():
                    status.set(record.getMessage())
                else:  # the reader thread; redraw() shows it
                    pending_status.append(record.getMessage())

        logging.basicConfig(level=logging.WARNING)  # firmware warnings on the terminal
        logging.getLogger("syncboard").addHandler(StatusHandler(logging.WARNING))

        def show_system():
            system.set("System: " + ("enabled" if sb.status().enabled else "DISABLED"))

        def ensure_enabled():
            if not sb.status().enabled:
                sb.enable()

        def stop_hold():
            if hold_job[0] is not None:
                root.after_cancel(hold_job[0])
                hold_job[0] = None

        HOLD_PULSE_MS = 9900
        HOLD_PERIOD_MS = 10000

        def hold_tick(channel):
            try:
                sb.leds.pulse(channel, HOLD_PULSE_MS)
                hold_job[0] = root.after(HOLD_PERIOD_MS, hold_tick, channel)
            except Exception as e:
                hold_job[0] = None
                status.set(f"ERROR (hold stopped): {e}")

        def show_channel(channel):
            with data_lock:
                plot_ch[0] = channel
                current_samples.clear()
                optical_samples.clear()

        def run(what):
            if what in ("on", "pulse", "hold", "calibrate") and ch.get() != plot_ch[0]:
                show_channel(ch.get())
            try:
                mode = FeedbackMode[feedback.get()]
                if what == "off":
                    stop_hold()
                    sb.leds.off(ch.get())
                    status.set(f"LED {ch.get()} off")
                elif what == "hold":
                    stop_hold()
                    ensure_enabled()
                    sb.leds.set_level(ch.get(), level.get(), mode)
                    hold_tick(ch.get())
                    status.set(f"LED {ch.get()} held on at {level.get():g} (re-pulsed every 10 s)")
                elif what == "on":
                    ensure_enabled()
                    sb.leds.set_level(ch.get(), level.get(), mode)
                    sb.leds.on(ch.get())
                    status.set(f"LED {ch.get()} on at {level.get():g}")
                elif what == "pulse":
                    ensure_enabled()
                    sb.leds.set_level(ch.get(), level.get(), mode)
                    sb.leds.pulse(ch.get(), pulse_ms.get())
                    status.set(f"LED {ch.get()} pulsed {pulse_ms.get():g} ms at {level.get():g}")
                elif what == "calibrate":
                    stop_hold()
                    ensure_enabled()
                    status.set(f"Calibrating LED {ch.get()} to {max_current.get():g} A ...")
                    root.update_idletasks()  # blocks for a few seconds and flashes the LED
                    sb.leds.calibrate(ch.get(), max_current.get())
                    uncalibrated.discard(ch.get())
                    show_channel(ch.get())  # the zero references just changed
                    status.set(f"LED {ch.get()} calibrated: level 1.0 = 95 % of {max_current.get():g} A")
                elif what == "disable":
                    stop_hold()
                    sb.disable()
                    status.set("System disabled (all outputs safe)")
            except Exception as e:  # e.g. the firmware refusing on() above 30 %
                status.set(f"ERROR: {e}")
            try:
                show_system()
            except Exception as e:
                system.set(f"System: unknown ({e})")

        rows = [("Channel", ttk.Spinbox(root, from_=1, to=8, textvariable=ch, width=6)),
                ("Level (0..1)", ttk.Entry(root, textvariable=level, width=8)),
                ("Feedback", ttk.Combobox(root, textvariable=feedback, width=8, state="readonly",
                                          values=[m.name for m in FeedbackMode])),
                ("Pulse ms", ttk.Entry(root, textvariable=pulse_ms, width=8)),
                ("Max current A", ttk.Entry(root, textvariable=max_current, width=8))]
        for r, (label, widget) in enumerate(rows):
            ttk.Label(root, text=label).grid(row=r, column=0, sticky="w", padx=8, pady=3)
            widget.grid(row=r, column=1, sticky="w", padx=8)
        buttons = ttk.Frame(root)
        buttons.grid(row=len(rows), column=0, columnspan=2, pady=(8, 2))
        for text, what in [("On", "on"), ("Off", "off"), ("Pulse", "pulse"), ("Hold", "hold")]:
            ttk.Button(buttons, text=text, command=lambda w=what: run(w)).pack(side="left", padx=4)
        system_buttons = ttk.Frame(root)
        system_buttons.grid(row=len(rows) + 1, column=0, columnspan=2, pady=(2, 8))
        ttk.Button(system_buttons, text="Calibrate (max A)",
                   command=lambda: run("calibrate")).pack(side="left", padx=4)
        ttk.Button(system_buttons, text="Disable system",
                   command=lambda: run("disable")).pack(side="left", padx=4)
        ttk.Label(root, textvariable=system).grid(row=len(rows) + 2, column=0, columnspan=2, padx=8)
        ttk.Label(root, textvariable=status).grid(row=len(rows) + 3, column=0, columnspan=2, padx=8, pady=(0, 8))
        plots = ttk.Frame(root)
        # Spans the control rows plus a spare stretchy row, so the controls
        # stay at the top while the plots take up any extra height.
        plots.grid(row=0, column=2, rowspan=len(rows) + 5, padx=(4, 8), pady=8, sticky="nsew")
        root.columnconfigure(2, weight=1)
        root.rowconfigure(len(rows) + 4, weight=1)
        plots.columnconfigure(0, weight=1)

        def plot_title(name, uncal_text=None):
            def title():
                if reader_note[0]:
                    return f"{name}, LED {plot_ch[0]} ({reader_note[0]})"
                if plot_ch[0] in uncalibrated:
                    return f"{name}, LED {plot_ch[0]} ({uncal_text})"
                return f"{name}, LED {plot_ch[0]}"
            return title

        charts = [StripChart(plots, current_samples, data_lock, "{:.3f} A", min_span=0.05,
                             color="#c0392b",
                             title=plot_title("LED current", "not calibrated: no reading")),
                  StripChart(plots, optical_samples, data_lock, "{:.1f} mV", min_span=5.0,
                             color="#1f6fb4",
                             title=plot_title("Optical monitor", "not calibrated: 0.3 V offset"))]
        for r, chart in enumerate(charts):
            chart.canvas.grid(row=r, column=0, sticky="nsew", pady=(0, 6))
            plots.rowconfigure(r, weight=1)

        def reader():
            """Reads the active channel until stop_reader is set (own thread).

            Makes no Tk calls: the redraw loop picks up samples and reader_note.
            """
            while not stop_reader.is_set():
                c = plot_ch[0]
                try:
                    amps = None
                    if c in uncalibrated:
                        mv = sb.leds.measure_photodiode(c)
                    else:
                        try:
                            m = sb.leds.measure(c)
                        except CommandError as e:
                            if isinstance(e, BoardDisabled) or "not calibrated" not in str(e):
                                raise
                            uncalibrated.add(c)
                            continue
                        amps, mv = m.current_a, m.optical_mv
                    now = time.monotonic()
                    with data_lock:
                        if c == plot_ch[0]:  # not switched while reading
                            if amps is not None:
                                current_samples.append((now, amps))
                            optical_samples.append((now, mv))
                            for d in (current_samples, optical_samples):
                                while d and d[0][0] < now - PLOT_WINDOW_S:
                                    d.popleft()
                    reader_note[0] = ""
                    stop_reader.wait(0.01)  # let a button's request in
                except BoardDisabled:
                    reader_note[0] = "paused: system disabled"
                    stop_reader.wait(0.5)
                except Exception as e:
                    reader_note[0] = f"read failed: {e}"
                    stop_reader.wait(0.5)

        def redraw():
            while pending_status:
                status.set(pending_status.popleft())
            for chart in charts:
                chart.draw()
            redraw_job[0] = root.after(REDRAW_MS, redraw)

        def on_close():
            stop_hold()
            stop_reader.set()
            if redraw_job[0] is not None:
                root.after_cancel(redraw_job[0])
                redraw_job[0] = None
            root.destroy()

        root.protocol("WM_DELETE_WINDOW", on_close)
        show_system()
        reader_thread = threading.Thread(target=reader, name="led-monitor", daemon=True)
        reader_thread.start()
        redraw()

        try:
            root.mainloop()
        finally:
            stop_reader.set()
            reader_thread.join(timeout=10)  # finishes the read in progress
            sb.leds.all_off()  # then the context manager disables and closes


class StripChart:
    """A scrolling plot of the last PLOT_WINDOW_S seconds of (time, value) samples."""

    def __init__(self, parent, samples, lock, fmt, min_span, color, title):
        self.samples, self.lock, self.fmt = samples, lock, fmt
        self.min_span, self.color, self.title = min_span, color, title
        self.small = tkfont.nametofont("TkDefaultFont")
        self.big = tkfont.Font(family=self.small.cget("family"), size=16, weight="bold")
        # Margins around the plot area, from the fonts so labels fit at any DPI.
        self.left = self.small.measure("-0.000") + 8
        self.right = self.small.measure("now") // 2 + 6
        self.top = self.big.metrics("linespace") + 6
        self.bottom = self.small.metrics("linespace") + 10
        self.canvas = tk.Canvas(parent, width=540, height=220, bg="white", highlightthickness=0)
        self.canvas.bind("<Configure>", lambda _e: self.draw())

    @staticmethod
    def nice_step(span):
        raw = span / 5
        mag = 10 ** math.floor(math.log10(raw))
        return next(m * mag for m in (1, 2, 5, 10) if m * mag >= raw)

    def draw(self):
        cv, small = self.canvas, self.small
        with self.lock:
            samples = list(self.samples)
        cv.delete("all")
        x0, y0 = self.left, self.top
        x1 = max(cv.winfo_width() - self.right, x0 + 10)
        y1 = max(cv.winfo_height() - self.bottom, y0 + 10)
        now = time.monotonic()
        fresh = samples and now - samples[-1][0] < 1.0  # stale while reads are paused
        latest = self.fmt.format(samples[-1][1]) if fresh else "--"
        cv.create_text(x0, y0 - 4, anchor="sw", text=self.title(), font=small)
        cv.create_text(x1, y0 - 2, anchor="se", text=latest, font=self.big, fill=self.color)
        if samples:
            vals = [v for _, v in samples]
            lo, hi = min(vals), max(vals)
            half = max(hi - lo, self.min_span) * 0.55
            lo, hi = (lo + hi) / 2 - half, (lo + hi) / 2 + half
        else:
            lo, hi = 0.0, 10 * self.min_span

        def y_of(v):
            return y1 - (v - lo) / (hi - lo) * (y1 - y0)

        step = self.nice_step(hi - lo)
        for k in range(math.ceil(lo / step), math.floor(hi / step) + 1):
            y = y_of(k * step)
            cv.create_line(x0, y, x1, y, fill="#e6e6e6")
            cv.create_text(x0 - 4, y, anchor="e", text=f"{k * step:g}", font=small)
        for sec in range(0, int(PLOT_WINDOW_S) + 1, 2):
            x = x1 - sec / PLOT_WINDOW_S * (x1 - x0)
            cv.create_text(x, y1 + 4, anchor="n", text=f"-{sec} s" if sec else "now", font=small)
        cv.create_rectangle(x0, y0, x1, y1, outline="#999")
        pts = []
        for t, v in samples:
            pts += [x1 - (now - t) / PLOT_WINDOW_S * (x1 - x0), y_of(v)]
        if len(pts) >= 4:
            cv.create_line(*pts, fill=self.color, width=2)

if __name__ == "__main__":
    main()
