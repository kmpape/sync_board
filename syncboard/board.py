"""High-level SyncBoard API.

Typical use::

    from syncboard import SyncBoard

    with SyncBoard.connect() as sb:          # auto-discovers the port
        sb.initialise(led_board=True)        # attach boards + enable
        sb.leds.set_level(5, 0.1)
        sb.leds.pulse(5, duration_ms=50)

All methods are synchronous: they return (or raise) once the firmware has
executed the command. Firmware-side rejections raise
:class:`syncboard.CommandError` with the firmware's explanation.

The board only stays enabled while this program is connected: it turns
itself off when the port closes (the program exits or dies, however that
happens), or when no request arrives within the lease (5 s by default; a
background thread pings while the program is idle, so only a frozen process
lets it lapse). To keep it on with no program connected, use
:meth:`SyncBoard.hold`.
"""

from __future__ import annotations

import logging
import math
import os
import statistics
import time
import warnings
from dataclasses import dataclass
from enum import IntEnum
from typing import Sequence

from syncboard.config import ConfigError, MicroscopeConfig, load_config
from syncboard.protocol import (
    Hello,
    LinkError,
    OffReason,
    PrevOwner,
    ProtocolError,
    SyncBoardError,
)
from syncboard.transport import Transport

logger = logging.getLogger("syncboard")

# Wire values shared with the firmware (src/Signals.h).
class SignalMode(IntEnum):
    ADC = 0            # record SyncBoard ADC channel <option>
    DAC = 1            # write SyncBoard DAC channel <option>
    MAG_DAC = 3        # write magnet-board DAC channel <option>
    MAG_ADC = 4        # record magnet-board ADC channel <option>
    MAG_HALL_READ = 5  # record Hall sensor <option> in mT
    MAG_CURRENT = 6    # set magnet current (option 1 = NC output)
    MAG_FIELD = 7      # set magnet field in mT via Hall calibration
    DO = 8             # write digital output <option 1..4>
    CONDUCTOR = 9      # advance slave signals in bitmask <option>
    LED = 10           # switch LED <option> (low power only)
    LED_TIMED = 11     # pulse LED <option> for <value> ms
    DO_TIMED = 12      # pulse digital output <option> for <value> ms
    GPIO_WRITE = 13    # write GPIO labelled <option>


class FeedbackMode(IntEnum):
    CURRENT = 0
    OPTICAL = 1


# Wire values shared with the firmware (src/Screener.h).
class ScreenerEnable(IntEnum):
    RF = 0          # AD8318 detectors on RF inputs 1-3 (Con1-Con3)
    RF_SPARE = 1    # AD8318 detector on the spare RF input (Con4)
    FLUXGATE = 2    # 3.3 V fluxgate supply on the sensor flex
    SENSORS = 3     # 5 V flex-sensor and LED-display rails, RTD multiplexers


class ScreenerRef(IntEnum):
    RTD = 0         # REFP0/REFN0: voltage across the 4.7 kOhm RTD reference
    HALL = 1        # AIN6/AIN7: the Hall sensor's conditioned excitation
    INTERNAL = 2    # 2.5 V internal reference


# Wire values shared with the firmware (src/AirSensor.h).
class AirReference(IntEnum):
    FLEX_SUPPLY = 0  # ratiometric to the flex 5 V as the FieldSensor senses it
    OFFSET = 1       # against 2V5_Offset, assuming the nominal supply (no FieldSensor needed)


@dataclass(frozen=True)
class Status:
    enabled: bool
    led_board_attached: bool
    magnet_board_attached: bool
    sync_mode: int
    screener_board_attached: bool
    lease_ms: int = 0              # the board turns off this long after a request
    hold_left_ms: int = 0          # stays on with no host for this long (0 = no hold)
    off_count: int = 0             # off transitions since boot
    last_off: OffReason = OffReason.NONE
    last_off_age_ms: int = 0


@dataclass(frozen=True)
class LedMeasurement:
    current_a: float
    optical_mv: float


@dataclass(frozen=True)
class LedSetup:
    level: float
    current_a: float       # current at the present level
    optical_mv: float      # optical monitor voltage at the present level
    max_current_a: float   # current at level 1.0


@dataclass(frozen=True)
class LedCalibration:
    """The sweep an LED calibration measured, under current feedback.

    The points are a fine sweep around turn-on, then the ramp to the max
    current. Readings have the LED-off level subtracted. Levels 0..1 map
    linearly onto setpoints ``turn_on_v``..``level_one_v``; points beyond
    that range (past an over-current trip, say) are included.
    """

    channel: int
    turn_on_v: float              # setpoint of level 0
    level_one_v: float            # setpoint of level 1.0
    full_scale_a: float           # current measured at level 1.0
    optical_ok: bool              # False: no response, optical feedback disabled
    setpoint_v: tuple[float, ...]
    current_a: tuple[float, ...]
    optical_mv: tuple[float, ...]


@dataclass(frozen=True)
class CameraInputs:
    """Raw state of the camera interface input lines."""

    trigger_ready: bool
    reading: bool
    led: tuple[bool, bool, bool, bool]  # per-frame LED gating lines 1..4


@dataclass(frozen=True)
class ScreenerChips:
    """Which chips answered at screener-board setup. Each is optional: the
    methods that need a missing one raise, the rest keep working."""

    pca9685: bool     # switches, enables, RTD mux + polarity
    ads7828: bool     # RF detector ADC
    ads124s08: bool   # SPI ADC: RTDs, Hall, fluxgate, humidity


@dataclass(frozen=True)
class AirReading:
    """One reading of the AirSensor's SHT40I humidity and temperature sensor."""

    relative_humidity: float  # %RH, not clipped to 0..100
    temperature_c: float
    rh_fraction: float        # the RH and T outputs as fractions of the
    t_fraction: float         # sensor's supply (0.1..0.9 in range)


@dataclass(frozen=True)
class AdcReading:
    """One screener-board ADS124S08 conversion."""

    code: int      # raw signed 24-bit result
    ratio: float   # V_in / V_ref, -1..1


@dataclass(frozen=True)
class Frame:
    """One frame of an image sequence.

    ``exposure_ms = 0`` means the frame is ended by the camera's LED gating
    signal and is only meaningful with ``led_by_camera=True``; otherwise the
    frame would end immediately.
    """

    led: int = 0             # LED channel lit during the frame; 0 = none
    exposure_ms: float = 0.0


class SyncBoard:
    """Owns the transport and exposes the board through per-subsystem APIs:
    :attr:`leds`, :attr:`magnet`, :attr:`screener`, :attr:`signals`,
    :attr:`io`, :attr:`imaging`.
    """

    ENABLE_TIMEOUT_S = 5.0  # enable waits up to 2.5 s for the heartbeat to have been off
    #: Holds longer than this warn: the board stays on with nothing connected.
    HOLD_WARN_S = 5 * 60
    MAX_HOLD_S = 12 * 3600
    _RECOVER_MODES = {"disable": 0, "keep": 1, "observe": 2}

    def __init__(self, transport: Transport,
                 config: MicroscopeConfig | None = None):
        self._t = transport
        #: What is installed on this microscope (see syncboard.config).
        self.config = config if config is not None else MicroscopeConfig()
        self.leds = LedApi(transport, self.config)
        self.magnet = MagnetApi(transport)
        self.screener = ScreenerApi(transport)
        self.signals = SignalApi(transport)
        self.io = IoApi(transport)
        self.imaging = ImagingApi(transport)
        #: The board's hello reply at connect (None for a bare transport).
        self.session: Hello | None = None
        self._hold_until = 0.0

    # A hold this program set; kept on the transport, which re-arms it after
    # a reconnect.
    @property
    def _hold_until(self) -> float:
        return getattr(self._t, "hold_until", 0.0)

    @_hold_until.setter
    def _hold_until(self, deadline: float) -> None:
        self._t.hold_until = deadline

    @classmethod
    def connect(cls, port: str | None = None,
                config: str | os.PathLike | MicroscopeConfig | None = None,
                *, recover: str = "disable", lease_s: float = 5.0,
                keepalive: bool = True, timeout_s: float = 10.0,
                usb_reset: bool = True,
                ) -> "SyncBoard":
        """Opens the board (auto-discovering the port if none is given) and
        starts a session with it.

        ``config`` is the microscope configuration: a loaded
        :class:`~syncboard.config.MicroscopeConfig`, a path to the TOML
        file, or None to use ``$SYNCBOARD_CONFIG`` /
        ``~/.config/syncboard/microscope.toml`` (missing file = empty
        configuration).

        The port is opened exclusively: a second program gets
        :class:`~syncboard.PortBusy` naming the one that has it. A second
        connect in the same program takes the first one's port over.

        ``recover`` says what to do with a board something else left
        enabled (a hold, or a terminal): ``"disable"`` turns it off, so
        connect always starts from a disabled board; ``"keep"`` adopts it as
        it is; ``"observe"`` changes nothing (see :attr:`session`).

        ``lease_s`` (0.25..600) is how long the board stays enabled without
        a request. ``keepalive`` pings it from a background thread whenever
        the program has been idle for a fifth of that (at most 1 s), so the
        lease only runs out if the process freezes. Pass ``keepalive=False``
        for a control loop whose own requests must keep the board on: it
        then turns off if the loop stalls for longer than the lease.

        ``timeout_s`` covers a board still busy with a command from an
        earlier program (up to ~7 s). If the board has not answered by then,
        its USB link may be wedged: with ``usb_reset``, connect resets the
        USB device once (as ``usbreset 16c0:0483`` does, no replug needed)
        and tries again, and so does every later :meth:`reconnect`. Only a
        SyncBoard's Teensy that no other process has open is reset.
        """
        if not isinstance(config, MicroscopeConfig):
            config = load_config(config)
        try:
            mode = cls._RECOVER_MODES[recover]
        except KeyError:
            raise ValueError(f"recover must be one of {sorted(cls._RECOVER_MODES)}, "
                             f"not {recover!r}") from None
        transport = Transport(port)
        try:
            transport.auto_usb_reset = usb_reset
            try:
                hello = transport.handshake(lease_s, mode=mode, timeout=timeout_s)
            except LinkError:
                if not transport.handed_over or transport.usb_reset_tried:
                    raise
                # The earlier connection's port had died (a replug): open afresh.
                transport.close()
                transport = Transport(port)
                transport.auto_usb_reset = usb_reset
                hello = transport.handshake(lease_s, mode=mode, timeout=timeout_s)
            if mode == 2 and hello.lease_ms != round(lease_s * 1000):
                # Observe keeps the board's state, but the lease is this
                # connection's (opening the port reset it to the default).
                transport.request("lease", round(lease_s * 1000))
                transport.set_lease_s(lease_s)
            board = cls(transport, config)
            board.session = hello
            _log_previous_state(hello, recover)
            if keepalive:
                transport.start_keepalive()
        except BaseException:
            transport.close()
            raise
        return board

    def __enter__(self) -> "SyncBoard":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self, disable: bool = True, hold_s: float | None = None) -> None:
        """Closes the port. The board turns itself off when the port closes,
        so ``disable`` only makes that explicit (and waits for it). A hold
        set with :meth:`hold` is kept, and ``hold_s`` sets one, which keeps
        the board enabled for that long with no program connected
        (``hold_s=0`` ends a hold instead)."""
        if hold_s:
            self._check_hold_s(hold_s)  # before anything changes
        try:
            if hold_s:
                self.hold(hold_s)
            else:
                if hold_s == 0:
                    self.release_hold()
                if disable and not self._still_held():
                    self.disable()
        except Exception:
            logger.warning("could not %s the system while closing",
                           "hold" if hold_s is not None else "disable", exc_info=True)
        finally:
            self._t.close()

    def reconnect(self, force: bool = False, usb_reset: bool = False) -> Hello:
        """Reopens a lost link (after a USB reset, or when the board
        re-enumerated, possibly on another path) and resumes the session.
        The keepalive tries this once by itself. If requests keep timing out
        although nothing else is wrong, the USB link may have wedged:
        ``usb_reset`` resets the USB device first (no replug needed). A
        reconnect whose board does not answer resets it too, once, unless
        connect had ``usb_reset=False``.

        Returns the board's hello. A board that was held is still enabled
        and carries on (a hold set with :meth:`hold` is re-armed for the time
        it had left). Otherwise it turned itself off when the link went
        (Linux drops DTR when it re-probes the port; ``hello.last_off`` says
        why) and needs :meth:`initialise` again. Does nothing while the link
        works, unless ``force``, which closes the port first: the board then
        turns off unless held.
        """
        old = self._t.session
        hello = self._t.reconnect(force=force, usb_reset=usb_reset)
        if old is not None and hello.uptime_ms < old.uptime_ms:
            logger.warning("the board rebooted; its state is lost (re-run initialise)")
        elif hello is not old and hello.prev_owner != PrevOwner.THIS_SESSION:
            logger.warning("the board turned itself off while the link was down: %s",
                           hello.last_off.describe())
        self.session = hello
        return hello

    def hold(self, seconds: float) -> None:
        """Keeps the board enabled (or allows enabling it) for up to
        ``seconds`` (1 s..12 h) with no program connected, e.g. between
        scripts: :meth:`close` and leaving a ``with`` block keep it. The
        hold always expires, and the board then turns off unless this
        program is still connected. Calling hold again re-arms it;
        :meth:`release_hold`, :meth:`disable` (so also :meth:`initialise`),
        :meth:`reset_config` or a new connect (other than
        ``recover="observe"``) end it."""
        self._check_hold_s(seconds)
        if seconds > self.HOLD_WARN_S:
            warnings.warn(
                f"holding the SyncBoard enabled for {seconds / 60:.0f} min with no program "
                f"connected: is this really wanted? (sb.release_hold() or "
                f"'python -m syncboard off' ends it)", stacklevel=2)
        self._t.request("hold", round(seconds * 1000))
        self._hold_until = time.monotonic() + seconds

    def _check_hold_s(self, seconds: float) -> None:
        if not 1 <= seconds <= self.MAX_HOLD_S:
            raise ValueError(f"a hold lasts 1 s .. 12 h, not {seconds} s "
                             f"(release_hold() ends one)")

    def _still_held(self) -> bool:
        """Whether a hold this program set is still on, asking the board: a
        reset_config or an image sequence timeout ends it, too."""
        if time.monotonic() >= self._hold_until:
            return False
        left_ms = self.status().hold_left_ms
        if left_ms:
            logger.info("leaving the board held for another %.0f s", left_ms / 1000)
        return left_ms > 0

    def release_hold(self) -> None:
        """Ends a hold: the board turns off again when the port closes."""
        self._hold_until = 0.0
        self._t.request("hold", 0)

    def set_lease(self, seconds: float) -> None:
        """How long (0.25..600 s) the board stays enabled without a request;
        the keepalive adapts its pace."""
        self._t.request("lease", round(seconds * 1000))
        self._t.set_lease_s(seconds)

    # -- system --------------------------------------------------------------

    def ping(self) -> str:
        """Returns the firmware version; raises if this is not a SyncBoard."""
        fields = self._t.request("ping")
        if not fields or fields[0] != "syncboard":
            raise ConnectionError(f"device did not identify as a syncboard: {fields}")
        return fields[1]

    def status(self) -> Status:
        fields = self._t.request("status")
        session = ()
        if len(fields) >= 10:
            session = (int(fields[5]), int(fields[6]), int(fields[7]),
                       OffReason(int(fields[8])), int(fields[9]))
        return Status(
            fields[0] == "1",
            fields[1] == "1",
            fields[2] == "1",
            int(fields[3]),
            fields[4] == "1",
            *session,
        )

    def initialise(self, led_board: bool = False, magnet_board: bool = False,
                   screener_board: bool = False) -> None:
        """Convenience bring-up: declare attached boards, enable the system,
        and set up the magnet and screener boards if present. Safe to call
        regardless of the board's current state."""
        self.disable()  # board attachment requires a disabled system
        self.attach_led_board(led_board)
        self.attach_magnet_board(magnet_board)
        self.attach_screener_board(screener_board)
        self.enable()
        if magnet_board:
            self.magnet.setup()
        if screener_board:
            self.screener.setup()

    def enable(self) -> None:
        """Brings up buses, IO and the heartbeat; most commands need this."""
        self._t.request("enable", timeout=self.ENABLE_TIMEOUT_S)

    def disable(self) -> None:
        """Stops all activity and puts every output into a safe state. Also
        ends a hold."""
        self._hold_until = 0.0
        self._t.request("disable", timeout=self.ENABLE_TIMEOUT_S)

    def reset_config(self) -> None:
        """Soft reset of all configuration; leaves the system disabled (and
        ends a hold)."""
        self._hold_until = 0.0
        self._t.request("resetConfig", timeout=self.ENABLE_TIMEOUT_S)

    def factory_reset(self) -> None:
        """Erases the EEPROM, including all LED calibrations."""
        self._t.request("factoryReset")

    def attach_led_board(self, present: bool = True) -> None:
        """Declares the LED expansion board present (system must be disabled)."""
        self._t.request("attachLed", present)

    def attach_magnet_board(self, present: bool = True) -> None:
        """Declares the magnet board present (system must be disabled)."""
        self._t.request("attachMagnet", present)

    def attach_screener_board(self, present: bool = True) -> None:
        """Declares the screener board present in Expansion 2 (system must be
        disabled). It claims GPIO31 for the RF switch."""
        self._t.request("attachScreener", present)

    def scan_i2c(self) -> list[int]:
        """Returns the responding I2C addresses (requires an enabled system)."""
        fields = self._t.request("scanI2c", timeout=10.0)
        return [int(f) for f in fields[1:]]


class LedApi:
    CALIBRATE_TIMEOUT_S = 60.0

    def __init__(self, transport: Transport,
                 config: MicroscopeConfig | None = None):
        self._t = transport
        self._config = config if config is not None else MicroscopeConfig()

    def max_current_a(self, channel: int) -> float:
        """The configured max current for a channel (what calibrate() ramps
        to, so level 1.0 is 95 % of it). Raises :class:`ConfigError` if the
        microscope configuration does not list the channel."""
        led = self._config.led(channel)
        if led is None:
            where = self._config.path or "the microscope config (see docs/microscope.example.toml)"
            raise ConfigError(
                f"LED channel {channel} is not listed in {where}; "
                f"add it there or pass max_current_a explicitly")
        return led.max_current_a

    def calibrate(self, channel: int,
                  max_current_a: float | None = None) -> LedCalibration | None:
        """Sweeps the LED to map levels 0..1 onto [turn-on, max current].

        The max current defaults to the channel's entry in the microscope
        configuration (:meth:`max_current_a`). Use the same value every
        time for a given LED: it defines what each level means in amps,
        and the optical calibration and photodiode gain are built on it.
        Run once per newly connected LED; the result is stored in EEPROM.
        Blocks for a few seconds and flashes the LED.

        Returns the measured sweep, or None from firmware before 2.4.0,
        which calibrates just the same but does not report it.
        """
        if max_current_a is None:
            max_current_a = self.max_current_a(channel)
        fields = self._t.request("calibrateLed", channel, float(max_current_a),
                                 timeout=self.CALIBRATE_TIMEOUT_S)
        if not fields:
            return None
        count = int(fields[4]) if len(fields) > 4 else 0
        if len(fields) != 5 + 3 * count:
            raise ProtocolError(f"calibrateLed sent {len(fields)} fields for {count} points")
        points = [float(f) for f in fields[5:]]
        return LedCalibration(channel, float(fields[0]), float(fields[1]), float(fields[2]),
                              fields[3] == "1", tuple(points[0::3]), tuple(points[1::3]),
                              tuple(points[2::3]))

    def set_level(self, channel: int, level: float,
                  feedback: FeedbackMode = FeedbackMode.CURRENT) -> None:
        """Sets the calibrated intensity (0..1) used when the LED is on."""
        self._t.request("setLedLevel", channel, float(level), int(feedback))

    def on(self, channel: int) -> None:
        """Turns a LED on until further notice (refused above 30% level;
        use :meth:`pulse` for high power)."""
        self._t.request("switchLed", channel, True)

    def off(self, channel: int) -> None:
        self._t.request("switchLed", channel, False)

    def pulse(self, channel: int, duration_ms: float) -> None:
        """Turns a LED on for ``duration_ms`` (timed by the firmware)."""
        self._t.request("switchLedTimed", channel, float(duration_ms))

    def all_off(self) -> None:
        self._t.request("disableLeds")

    def measure(self, channel: int) -> LedMeasurement:
        """Measures LED current and the optical monitor (takes ~100 ms)."""
        fields = self._t.request("measureLed", channel, timeout=5.0)
        return LedMeasurement(float(fields[0]), float(fields[1]))

    def measure_photodiode(self, channel: int) -> float:
        """One-shot photodiode read in mV (uncalibrated)."""
        fields = self._t.request("measurePhotodiode", channel)
        return float(fields[0])

    def get_setup(self, channel: int) -> LedSetup:
        fields = self._t.request("getLedSetup", channel)
        return LedSetup(*(float(f) for f in fields))


class MagnetApi:
    CALIBRATE_TIMEOUT_S = 30.0

    def __init__(self, transport: Transport):
        self._t = transport

    def setup(self) -> None:
        """Probes the board's chips and powers its DAC. Must be re-run after
        every system enable (``SyncBoard.initialise`` does this for you)."""
        self._t.request("setupMagnet")

    def enable(self, on: bool = True) -> None:
        self._t.request("enableMagnet", on)

    def select_output(self, nc: bool = True) -> None:
        """Routes the current through the NC (True) or NO (False) output."""
        self._t.request("selectMagnetOutput", nc)

    def calibrate(self) -> None:
        """Maps DAC volts to coil current for both outputs (takes seconds,
        drives current through the coil)."""
        self._t.request("calibrateMagnet", timeout=self.CALIBRATE_TIMEOUT_S)

    def calibrate_hall(self, hall_id: int) -> None:
        """Maps coil current to the field measured by one Hall sensor."""
        self._t.request("calibrateHall", hall_id, timeout=self.CALIBRATE_TIMEOUT_S)

    def set_current(self, value: float, nc: bool = True) -> None:
        """Sets the coil current in calibrated units (0 = no current)."""
        self._t.request("setMagnetCurrent", nc, float(value))

    def set_field(self, milli_tesla: float, nc: bool = True) -> None:
        """Sets the field via the Hall calibration."""
        self._t.request("setMagnetField", nc, float(milli_tesla))

    def read_hall(self, hall_id: int) -> float:
        """Returns one Hall sensor's field in mT."""
        fields = self._t.request("readHall", hall_id)
        return float(fields[0])

    def read_adc(self, channel: int) -> float:
        """Raw magnet-board ADC read in volts (channel 1..8)."""
        fields = self._t.request("readMagnetAdc", channel)
        return float(fields[0])

    def set_dac(self, channel: int, volts: float) -> None:
        """Raw magnet-board DAC write (bring-up/debug use)."""
        self._t.request("setMagnetDac", channel, float(volts))


class ScreenerApi:
    """The screener board in Expansion 2 (hardware/ScreenerMobo; the control
    map is in src/Screener.h).

    Everything but :meth:`setup` needs the board set up since the last
    enable; ``SyncBoard.initialise(screener_board=True)`` does that. The
    sensor boards on its Con_S cable are :attr:`field_sensor`
    (:class:`FieldSensorApi`) and :attr:`air_sensor` (:class:`AirSensorApi`).
    """

    NUM_SWITCHES = 7
    NUM_RTDS = 8
    AINCOM = 12                    # ADS124S08 input code for AINCOM (0-11 = AIN0-11)
    INTERNAL_REF_V = 2.5
    RTD_REF_OHMS = 4700.0          # reference resistor; RTD full scale is half this (gain 2)

    #: ADS7828 channel -> net on the ScreenerMobo sheet (what drives it).
    RF_CHANNELS: dict[int, str] = {
        1: "RF1_Mag",    # AD8318 on Con1 (bore pickup)
        2: "RF12_Mag",   # AD8302 #1 gain, Con1 vs Con2
        3: "RF12_Ph",    # AD8302 #1 phase, Con1 vs Con2
        4: "RF2_Mag",    # AD8318 on Con2 (forward power)
        5: "RF23_Mag",   # AD8302 #2 gain, Con2 vs Con3
        6: "RF23_Ph",    # AD8302 #2 phase, Con2 vs Con3
        7: "RF3_Mag",    # AD8318 on Con3 (backward power)
        8: "RF4_Mag",    # AD8318 on Con4 (spare; needs ScreenerEnable.RF_SPARE)
    }

    #: PCA9685 channel -> net it drives (channel n is output LED(n-1)).
    PWM_CHANNELS: dict[int, str] = {
        1: "RF_Enable", 2: "RF_Enable2",
        **{2 + n: f"SWEN{n}" for n in range(1, 8)},
        10: "(unconnected)", 11: "FluxgateEnable", 12: "SensorsEnable",
        13: "RTD_Polarity", 14: "MX1", 15: "MX2", 16: "MX3",
    }

    def __init__(self, transport: Transport):
        self._t = transport
        self.field_sensor = FieldSensorApi(transport, self)
        self.air_sensor = AirSensorApi(transport, self)

    def setup(self) -> ScreenerChips:
        """Probes the board's three chips independently, turning every output
        off and resetting the ADS124S08, and reports which answered (the
        firmware also logs a warning per missing chip). Must be re-run after
        every system enable."""
        fields = self._t.request("setupScreener")
        return ScreenerChips(*(f == "1" for f in fields[:3]))

    # -- outputs ---------------------------------------------------------------

    def set_switch(self, channel: int, duty: float = 1.0) -> None:
        """Sets power switch 1..7: 1.0 fully on, 0 off, in between PWM at
        ~200 Hz. The switches are low-side: a load sits between HP-1 pin 1
        (12 V) and pin 2 (VL)."""
        self._t.request("setScreenerSwitch", channel, float(duty))

    def all_switches_off(self) -> None:
        self._t.request("setScreenerSwitch", 0, 0.0)

    def set_enable(self, which: ScreenerEnable, on: bool = True) -> None:
        """Switches a rail or detector enable (see :class:`ScreenerEnable`).

        Readings that need the fluxgate or sensors rail power it themselves
        and switch it off afterwards; a rail switched on here stays on
        through them (for continuous monitoring, or the LED displays).
        """
        self._t.request("setScreenerEnable", int(which), on)

    def set_pwm(self, channel: int, duty: float) -> None:
        """Raw PCA9685 output 1..16 (0 = all, off only), for bring-up; see
        :attr:`PWM_CHANNELS` for what each drives."""
        self._t.request("setScreenerPwm", channel, float(duty))

    def set_rf_switch(self, on: bool) -> None:
        """Drives the RF switch control line (5 V TTL on RFS1)."""
        self._t.request("setScreenerRfSwitch", on)

    def all_off(self) -> None:
        """Every PCA9685 output (switches, enables, RTD mux) and the RF
        switch line low. Attempts both even if one fails (e.g. no PCA9685),
        then re-raises the first error."""
        errors: list[SyncBoardError] = []
        for step in (lambda: self.set_pwm(0, 0.0), lambda: self.set_rf_switch(False)):
            try:
                step()
            except SyncBoardError as exc:
                errors.append(exc)
        if errors:
            raise errors[0]

    # -- inputs ----------------------------------------------------------------

    def read_rf(self, channel: int) -> float:
        """RF detector output in volts (ADS7828 channel 1..8, 0..1.8 V); see
        :attr:`RF_CHANNELS`."""
        return float(self._t.request("readScreenerRf", channel)[0])

    def read_adc(self, ainp: int, ainn: int = AINCOM,
                 ref: ScreenerRef = ScreenerRef.INTERNAL, gain: int = 1) -> AdcReading:
        """One ADS124S08 conversion of AIN<ainp> - AIN<ainn> (0..11, or 12 =
        AINCOM) at gain 1..128; gain 1 bypasses the PGA. Takes ~80 ms."""
        fields = self._t.request("readScreenerAdc", ainp, ainn, int(ref), gain)
        return AdcReading(int(fields[0]), float(fields[1]))

    def read_adc_volts(self, ainp: int, ainn: int = AINCOM, gain: int = 1) -> float:
        """:meth:`read_adc` against the internal reference, in volts."""
        return self.read_adc(ainp, ainn, ScreenerRef.INTERNAL, gain).ratio * self.INTERNAL_REF_V

    RTD_TIMEOUT_S = 5.0  # a chopped reading blocks ~1.1 s in firmware

    def read_rtd(self, channel: int, polarity: int | None = None) -> float:
        """Four-wire resistance in ohms on RTD channel 1..8 (1-6: HRTD
        headers, 7: the FieldSensor, 8: the AirSensor). The RTD muxes run
        from the sensors rail, which the reading powers if it is off.
        Convert with :func:`pt1000_celsius`.

        By default this is the chopped reading: the mean of six conversions
        with the excitation reversed between each, which cancels thermal-EMF
        offsets in the wiring. Takes ~1.1 s.

        For bring-up, ``polarity`` takes one conversion at that level of the
        RTD_Polarity line instead: 0 sends the excitation into the D- wire,
        1 into D+. Readings are sign-corrected, so both should agree; half
        their difference is the wiring offset. Takes ~190 ms.
        """
        args = (channel,) if polarity is None else (channel, bool(polarity))
        return float(self._t.request("readScreenerRtd", *args, timeout=self.RTD_TIMEOUT_S)[0])

    def read_supply(self, analog: bool = True) -> float:
        """The ADS124S08's supply monitor in volts: AVDD (the board's
        heartbeat-gated 5 V analog rail) or, with ``analog=False``, DVDD
        (3.3 V)."""
        return float(self._t.request("readScreenerSupply", 0 if analog else 1)[0])


def pt1000_celsius(ohms: float, r0: float = 1000.0) -> float:
    """Converts a platinum RTD resistance to degrees C (IEC 60751, without
    the sub-zero C term: exact from 0 C up, within 0.01 C down to -40 C).
    The screener board's RTD inputs are sized for PT1000s."""
    a, b = 3.9083e-3, -5.775e-7
    return (-a + math.sqrt(a * a - 4 * b * (1 - ohms / r0))) / (2 * b)


def sht40_rh_percent(fraction: float) -> float:
    """Converts the SHT40I-HD1x's analog RH output, as a fraction of its
    supply, to %RH (standard ARP characteristic, datasheet eq. 1). Not
    clipped: the datasheet allows readings a little outside 0..100 %RH."""
    return -12.5 + 125.0 * fraction


def sht40_celsius(fraction: float) -> float:
    """Converts the SHT40I-HD1x's analog T output, as a fraction of its
    supply, to degrees C (standard ARP characteristic, datasheet eq. 2)."""
    return -66.875 + 218.75 * fraction


def _settle_args(settle_ms: float | None) -> tuple[int, ...]:
    """The optional settle argument: omitted to use the firmware's default."""
    return () if settle_ms is None else (int(round(settle_ms)),)


def _reading_timeout(settle_ms: float, conversions: int) -> float:
    """Reply deadline for a powered reading (each conversion ~80 ms)."""
    return 2.0 + settle_ms / 1000.0 + 0.1 * conversions


class FieldSensorApi:
    """The FieldSensor flex (hardware/FieldSensor; src/FieldSensor.h): a
    DRV425 fluxgate, a DRV5055Z3 Hall sensor and a PT1000, read through the
    screener board. Use it as ``sb.screener.field_sensor``.

    The DRV425 heats the sensor head, so each reading powers the rail it
    needs only while it runs: the firmware switches the rail on, waits
    ``settle_ms`` (``None`` = its default, below), converts, and switches it
    off again. A rail held on with :meth:`ScreenerApi.set_enable` stays on.
    Needs the screener's ADS124S08 and PCA9685.
    """

    RTD_CHANNEL = 7
    MAX_COUNT = 16                 # conversions per reading, ~80 ms each
    FLUXGATE_SETTLE_MS = 500       # the firmware's defaults (src/FieldSensor.h)
    HALL_SETTLE_MS = 20
    #: DRV425: 12.2 mA/mT of compensation current through the 15 ohm shunt
    #: (R-Shunt), times the shunt amplifier's gain of 4 V/V.
    FLUXGATE_V_PER_MT = 12.2e-3 * 15.0 * 4.0
    #: Beyond this VOUT - REFOUT, VOUT is near its rail and the field is
    #: outside the DRV425's +-2 mT range.
    FLUXGATE_LIMIT_V = 1.5
    #: DRV5055Z3: 25 mV/mT at 5 V, and ratiometric to its supply, so a unit
    #: of output-to-supply ratio is 5 V / 25 mV/mT.
    HALL_MT_PER_RATIO = 5.0 / 25e-3
    HALL_RANGE_MT = 85.0           # the DRV5055Z3's guaranteed linear range

    def __init__(self, transport: Transport, screener: "ScreenerApi"):
        self._t = transport
        self._screener = screener

    def _floats(self, command: str, args: tuple, settle_ms: float | None,
                default_settle_ms: float, conversions: int) -> list[float]:
        settle = default_settle_ms if settle_ms is None else settle_ms
        fields = self._t.request(command, *args, *_settle_args(settle_ms),
                                 timeout=_reading_timeout(settle, conversions))
        return [float(f) for f in fields]

    def read_fluxgate_volts(self, count: int = 1,
                            settle_ms: float | None = None) -> list[float]:
        """DRV425 output VOUT - REFOUT in volts, ``count`` conversions
        (1..16) in one power-on of the fluxgate rail. The firmware first
        checks that REFOUT sits near 1.65 V, so an unpowered or unplugged
        fluxgate raises instead of reading as zero field."""
        return self._floats("readFieldFluxgate", (count,), settle_ms,
                            self.FLUXGATE_SETTLE_MS, count + 1)

    def read_fluxgate_mt(self, count: int = 1, settle_ms: float | None = None) -> float:
        """Field along the fluxgate's sensing axis in mT, the mean of
        ``count`` conversions. Raises ValueError beyond its +-2 mT range."""
        volts = self.read_fluxgate_volts(count, settle_ms)
        worst = max(volts, key=abs)
        if abs(worst) > self.FLUXGATE_LIMIT_V:
            raise ValueError(f"fluxgate output {worst:+.3f} V is at its rail: the field is "
                             "beyond the DRV425's +-2 mT range")
        return statistics.fmean(volts) / self.FLUXGATE_V_PER_MT

    def read_hall_ratios(self, count: int = 1,
                         settle_ms: float | None = None) -> list[float]:
        """Hall sensor output as a fraction of its own supply (0.5 at zero
        field), ``count`` conversions in one power-on of the sensors rail."""
        return self._floats("readFieldHall", (count,), settle_ms,
                            self.HALL_SETTLE_MS, count + 1)

    def read_hall_mt(self, count: int = 1, settle_ms: float | None = None) -> float:
        """Field through the Hall sensor's package in mT, the mean of
        ``count`` conversions. Positive is flux leaving its marked face (a
        south pole in front of it). Raises ValueError beyond +-85 mT."""
        ratio = statistics.fmean(self.read_hall_ratios(count, settle_ms))
        field_mt = (ratio - 0.5) * self.HALL_MT_PER_RATIO
        if abs(field_mt) > self.HALL_RANGE_MT:
            raise ValueError(f"Hall reading {field_mt:+.1f} mT is beyond the DRV5055Z3's "
                             f"+-{self.HALL_RANGE_MT:g} mT linear range")
        return field_mt

    def read_supply(self, settle_ms: float | None = None) -> float:
        """The Hall sensor's supply at the sensor in volts: the flex 5 V
        after the cable. About 5 V with the flex connected; the humidity
        sensor on the AirSensor runs from the same 5 V."""
        return self._floats("readFieldSupply", (), settle_ms, self.HALL_SETTLE_MS, 2)[0]

    def read_rtd_ohms(self, polarity: int | None = None) -> float:
        """The FieldSensor's PT1000 (screener RTD channel 7); see
        :meth:`ScreenerApi.read_rtd`."""
        return self._screener.read_rtd(self.RTD_CHANNEL, polarity)

    def read_temperature_c(self) -> float:
        """The FieldSensor's PT1000 in degrees C (chopped, ~1.1 s)."""
        return pt1000_celsius(self.read_rtd_ohms())


class AirSensorApi:
    """The AirSensor board (hardware/AirSensor; src/AirSensor.h): an analog
    SHT40I-HD1F humidity and temperature sensor and a PT1000, read through
    the screener board. Use it as ``sb.screener.air_sensor``.

    Like :class:`FieldSensorApi`, each reading powers the sensors rail only
    while it runs. Needs the screener's ADS124S08 and PCA9685.
    """

    RTD_CHANNEL = 8
    HUMIDITY_SETTLE_MS = 300  # the firmware's default (src/AirSensor.h)
    SUPPLY_V = 5.0            # nominal flex 5 V, for AirReference.OFFSET
    OFFSET_V = 2.5            # nominal 2V5_Offset, for AirReference.OFFSET

    def __init__(self, transport: Transport, screener: "ScreenerApi"):
        self._t = transport
        self._screener = screener

    def read_humidity(self, reference: AirReference = AirReference.FLEX_SUPPLY,
                      settle_ms: float | None = None) -> AirReading:
        """One SHT40I reading, both outputs in one power-on (the outputs
        take 200 ms to settle after power-up, so ~0.6 s in all).

        ``FLEX_SUPPLY`` reads the outputs ratiometrically against the flex
        5 V as the FieldSensor senses it, which cancels the supply and
        needs the FieldSensor plugged in. ``OFFSET`` works without it but
        assumes the nominal 5 V supply and 2.5 V offset: at room conditions
        each 1 % of supply error costs about 0.9 C and 0.6 %RH.
        """
        settle = self.HUMIDITY_SETTLE_MS if settle_ms is None else settle_ms
        fields = self._t.request("readAirHumidity", int(reference), *_settle_args(settle_ms),
                                 timeout=_reading_timeout(settle, 3))
        rh, t = float(fields[0]), float(fields[1])
        if reference == AirReference.OFFSET:  # volts relative to 2V5_Offset
            rh, t = ((v + self.OFFSET_V) / self.SUPPLY_V for v in (rh, t))
        return AirReading(sht40_rh_percent(rh), sht40_celsius(t), rh, t)

    def read_rtd_ohms(self, polarity: int | None = None) -> float:
        """The AirSensor's PT1000 (screener RTD channel 8); see
        :meth:`ScreenerApi.read_rtd`."""
        return self._screener.read_rtd(self.RTD_CHANNEL, polarity)

    def read_temperature_c(self) -> float:
        """The AirSensor's PT1000 in degrees C (chopped, ~1.1 s)."""
        return pt1000_celsius(self.read_rtd_ohms())


class SignalApi:
    """Timed signal sequences (see src/Signals.h for the execution model)."""

    NUM_SIGNALS = 5
    MAX_LENGTH = 2000
    RECORDING_MODES = frozenset(
        {SignalMode.ADC, SignalMode.MAG_ADC, SignalMode.MAG_HALL_READ}
    )

    def __init__(self, transport: Transport):
        self._t = transport

    def record(self, mode: SignalMode, channel: int, n_samples: int,
               interval_ms: float, index: int = 4) -> list[float]:
        """Records ``n_samples`` at a fixed interval and returns them.

        One-call convenience over configure + load_uniform + start + read for
        the recording modes (ADC, MAG_ADC, MAG_HALL_READ); ``channel`` is the
        ADC channel or Hall sensor id. Blocks for the recording duration.
        Uses signal slot ``index`` (default: the last one, to stay clear of
        manually managed slots).
        """
        if mode not in self.RECORDING_MODES:
            raise ValueError(f"{mode!r} is not a recording mode")
        self.configure(index, mode, option=channel)
        self.load_uniform(index, n_samples, interval_ms)
        self.start(index)
        # The firmware stops the signal by itself after the last sample.
        duration_s = n_samples * interval_ms / 1000.0
        self.wait(index, timeout=duration_s * 1.5 + 2.0)
        return self.read(index)

    def is_active(self, index: int) -> bool:
        """True while a signal is running (a repeating signal stays active
        until stopped)."""
        return bool(int(self._t.request("activity")[0]) >> index & 1)

    def wait(self, index: int, timeout: float | None = None,
             poll_interval_s: float = 0.01) -> None:
        """Blocks until the signal finishes.

        Only meaningful for non-repeating signals — a repeating one never
        finishes on its own. Raises TimeoutError if the deadline passes.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.is_active(index):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(f"signal {index} still active after {timeout:.1f} s")
            time.sleep(poll_interval_s)

    def configure(self, index: int, mode: SignalMode, option: int = 0,
                  repeat: bool = False, is_slave: bool = False) -> None:
        """Sets a signal's mode and target.

        ``option`` selects the target channel/pin/sensor for most modes; for
        CONDUCTOR it is a bitmask of the slave signal indices to drive.
        """
        self._t.request("setupSignal", index, int(mode), option, repeat, is_slave)

    def load(self, index: int, values: Sequence[float],
             delays_ms: Sequence[float] | None = None) -> None:
        """Loads the step table: at each step the value is applied, then the
        corresponding delay elapses. For slave signals delays are ignored
        (the conductor provides the timebase) and may be omitted.
        """
        if delays_ms is None:
            delays_ms = [0.0] * len(values)
        if len(values) != len(delays_ms):
            raise ValueError("values and delays_ms must have the same length")
        interleaved: list[float] = []
        for value, delay in zip(values, delays_ms):
            interleaved += [float(value), float(delay)]
        self._t.request("loadSignal", index, len(values), *interleaved, timeout=10.0)

    def load_uniform(self, index: int, count: int, interval_ms: float) -> None:
        """Loads ``count`` steps at a fixed interval (typical for recording)."""
        self._t.request("loadSignalUniform", index, count, float(interval_ms))

    def start(self, index: int) -> None:
        """Starts a signal from step 0 (slaves of a conductor start with it)."""
        self._t.request("startSignal", index)

    def stop(self, index: int) -> None:
        self._t.request("stopSignal", index)

    def read(self, index: int) -> list[float]:
        """Returns a signal's data buffer (recorded samples for ADC-type
        modes).

        Reading while signals run works, but the transfer briefly stalls the
        firmware's signal engine, leaving a small timing gap; prefer reading
        after the signal has stopped.
        """
        fields = self._t.request("readSignal", index, timeout=10.0)
        count = int(fields[0])
        if len(fields) != 1 + count:
            raise ProtocolError(f"readSignal sent {len(fields) - 1} of {count} values")
        return [float(f) for f in fields[1:]]


class IoApi:
    def __init__(self, transport: Transport):
        self._t = transport

    def read_di(self, channel: int) -> bool:
        """Reads a fixed digital input (1..4)."""
        return self._t.request("readDi", channel)[0] == "1"

    def write_do(self, channel: int, high: bool) -> None:
        """Sets a fixed digital output (1..4)."""
        self._t.request("writeDo", channel, high)

    def pulse_do(self, channel: int, duration_ms: float) -> None:
        """Pulses a fixed digital output high for ``duration_ms``."""
        self._t.request("pulseDo", channel, float(duration_ms))

    def setup_gpio(self, gpio: int, direction: str, enabled: bool = True) -> None:
        """Configures a GPIO (label 13, 25..32); applied on the next enable.

        ``direction`` is "input" or "output".
        """
        if direction not in ("input", "output"):
            raise ValueError("direction must be 'input' or 'output'")
        self._t.request("setupGpio", gpio, enabled, direction == "input")

    def write_gpio(self, gpio: int, high: bool) -> None:
        self._t.request("writeGpio", gpio, high)

    def read_gpio(self, gpio: int) -> bool:
        return self._t.request("readGpio", gpio)[0] == "1"

    def read_adc(self, channel: int) -> float:
        """Reads a SyncBoard ADC channel (1..8) in volts."""
        return float(self._t.request("readAdc", channel)[0])

    def set_dac(self, channel: int, volts: float) -> None:
        """Sets a SyncBoard DAC channel (1..8, or 0 for all) to 0..3.3 V."""
        self._t.request("setDac", channel, float(volts))

    def set_switch(self, channel: int, duty: float) -> None:
        """Sets a 12 V power switch (1..16; 0 switches all off). ``duty`` of
        1.0 is fully on; intermediate values PWM at ~200 Hz."""
        self._t.request("setSwitch", channel, float(duty))


class ImagingApi:
    MAX_FRAMES = 4

    def __init__(self, transport: Transport):
        self._t = transport
        self._num_frames = 0
        self._led_by_camera = False

    def set_sync_mode(self, mode: int, led_by_camera: bool = False) -> None:
        """mode: 0 = triggers ignored, 1 = host-started sequences,
        2 = externally triggered sequences. ``led_by_camera`` hands per-frame
        LED timing to the camera's gating outputs."""
        self._t.request("setSyncMode", mode, led_by_camera)
        self._led_by_camera = led_by_camera

    def configure(self, frames: Sequence[Frame]) -> None:
        """Configures the sequence as a list of 1..4 frames."""
        if not 1 <= len(frames) <= self.MAX_FRAMES:
            raise ValueError(f"need 1..{self.MAX_FRAMES} frames")
        if not self._led_by_camera and any(f.exposure_ms <= 0 for f in frames):
            raise ValueError(
                "every frame needs a positive exposure_ms unless the sync mode "
                "was set with led_by_camera=True"
            )
        args: list = []
        for i in range(self.MAX_FRAMES):
            frame = frames[i] if i < len(frames) else None
            args += [frame is not None,
                     frame.led if frame else 0,
                     float(frame.exposure_ms) if frame else 0.0]
        self._t.request("setupImaging", *args)
        self._num_frames = len(frames)

    def start(self) -> None:
        """Starts the configured sequence (sync mode 1)."""
        if self._num_frames == 0:
            raise RuntimeError("no sequence configured; call configure() first")
        self._t.request("startImaging", self._num_frames)

    def is_running(self) -> bool:
        """True while an image sequence is in flight."""
        return self._t.request("activity")[1] == "1"

    def read_camera_inputs(self) -> CameraInputs:
        """Reads the camera interface lines directly — for bring-up checks
        and debugging camera integration ('is the camera asserting ready?')."""
        fields = self._t.request("readCameraInputs")
        return CameraInputs(
            trigger_ready=fields[0] == "1",
            reading=fields[1] == "1",
            led=tuple(f == "1" for f in fields[2:6]),  # type: ignore[arg-type]
        )

    def wait(self, timeout: float | None = None,
             poll_interval_s: float = 0.01) -> None:
        """Blocks until the current image sequence finishes.

        Raises TimeoutError if the deadline passes (note the firmware itself
        aborts and disables after its 10 s sequence watchdog).
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.is_running():
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(f"image sequence still running after {timeout:.1f} s")
            time.sleep(poll_interval_s)


def _log_previous_state(hello: Hello, recover: str) -> None:
    """Says at connect what the board was doing before this session."""
    if hello.prev_owner == PrevOwner.OTHER:
        if recover == "disable":
            logger.warning("the board was left enabled by another session (a hold, or a "
                           "terminal); turned it off (pass recover='keep' to adopt it)")
        else:
            logger.info("the board was left enabled by another session; %s it",
                        "adopted" if recover == "keep" else "observing")
    elif hello.off_count:
        logger.info("the board last turned off %.1f s ago: %s",
                    hello.last_off_age_ms / 1000, hello.last_off.describe())
