"""Serial transport: port discovery, the session handshake, framing, the
request/reply cycle and the keepalive.

The firmware turns the board off when its host goes (src/Host.h): at once
when the port closes, or when no request arrives within the lease. So a
connection here opens the port exclusively, starts a session with ``hello``,
and keeps it alive from a background thread while the program is idle.
"""

from __future__ import annotations

import dataclasses
import errno
import glob
import logging
import os
import secrets
import threading
import time
import weakref
from typing import Callable

import serial
import serial.tools.list_ports

from syncboard.protocol import (
    MIN_FIRMWARE,
    FirmwareTooOld,
    Hello,
    LinkError,
    Message,
    OffReason,
    PortBusy,
    PrevOwner,
    ProtocolError,
    ResponseTimeout,
    SyncBoardError,
    command_error,
    encode_request,
    parse_line,
    parse_version,
)

try:  # POSIX only; elsewhere the OS already opens serial ports exclusively
    import fcntl
    import termios
except ImportError:  # pragma: no cover
    fcntl = termios = None

logger = logging.getLogger("syncboard")

TEENSY_HWID = "16C0:0483"  # VID:PID of the SyncBoard's Teensy 4.1

_MAX_TAG = 2**31 - 1  # the firmware takes tags 1..2^31-1


def find_port(hwid: str = TEENSY_HWID, serial_number: str | None = None) -> str:
    """Returns the device path of the first serial port matching ``hwid``
    (and the USB serial number, if given)."""
    for port in sorted(serial.tools.list_ports.comports(), key=lambda p: p.device):
        if f"VID:PID={hwid}" not in port.hwid.upper():
            continue
        if serial_number is not None and port.serial_number != serial_number:
            continue
        return port.device
    which = f" and serial number {serial_number}" if serial_number else ""
    raise SyncBoardNotFound(f"no serial port with VID:PID {hwid}{which} found")


class SyncBoardNotFound(ProtocolError):
    """No serial port matching the SyncBoard's USB id was found."""


def _port_info(device: str):
    real = os.path.realpath(device)
    for port in serial.tools.list_ports.comports():
        if os.path.realpath(port.device) == real:
            return port
    return None


def _usb_serial_number(device: str) -> str | None:
    port = _port_info(device)
    return port.serial_number if port is not None else None


USBDEVFS_RESET = 0x5514  # _IO('U', 20), linux/usbdevice_fs.h


def usb_device_node(device: str) -> str | None:
    """The /dev/bus/usb/BBB/DDD node of the USB device behind a serial port,
    or None if it is not a USB port."""
    return _usb_node(_port_info(device))


def _usb_node(port) -> str | None:
    path = getattr(port, "usb_device_path", None)
    if not path:
        return None
    try:
        with open(os.path.join(path, "busnum")) as f:
            bus = int(f.read())
        with open(os.path.join(path, "devnum")) as f:
            dev = int(f.read())
    except (OSError, ValueError):
        return None
    return f"/dev/bus/usb/{bus:03d}/{dev:03d}"


def reset_usb_device(device: str, before_reset: Callable[[], None] | None = None) -> None:
    """Resets the USB device behind a serial port, as ``usbreset 16c0:0483``
    does. This clears a wedged USB link (the firmware keeps running, but
    nothing gets through) without a replug. The host re-enumerates the
    device, so an open port stops working and may come back under another
    name; Linux drops DTR as it does, so the board turns off unless held.
    Needs write access to the node, which the Teensy udev rule gives.

    Only a SyncBoard's Teensy (USB id 16C0:0483) that no other process has
    open is reset: anything else raises LinkError (PortBusy if another
    process has it) before anything is touched. ``before_reset`` runs once
    the reset is certain, just before it (the driver closes its own port
    there, so that the port keeps its name)."""
    port = _port_info(device)
    if port is None or f"VID:PID={TEENSY_HWID}" not in port.hwid.upper():
        raise LinkError(f"{device} is not a SyncBoard (USB id {TEENSY_HWID}), so its USB "
                        f"device is not reset")
    others = [h for h in port_holders(device) if h[0] != os.getpid()]
    if others:
        raise PortBusy(f"not resetting its USB device: {_busy_message(device, others)}", others)
    node = _usb_node(port)
    if node is None or fcntl is None:
        raise LinkError(f"found no USB device behind {device} to reset")
    try:
        fd = os.open(node, os.O_WRONLY)
    except PermissionError as e:
        raise LinkError(f"no permission to reset {node}: install the Teensy udev rule "
                        f"(MODE 0666 for 16c0:04xx), or run 'sudo usbreset 16c0:0483'") from e
    except OSError as e:
        raise LinkError(f"could not open {node} to reset it: {e}") from e
    try:
        if before_reset is not None:
            before_reset()
        try:
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
        except OSError as e:
            raise LinkError(f"resetting {node} failed: {e}") from e
    finally:
        os.close(fd)
    logger.warning("reset the USB device behind %s (%s)", device, node)


def port_holders(device: str) -> list[tuple[int, str]]:
    """(pid, command line) of every process with ``device`` open."""
    real = os.path.realpath(device)
    holders = {}
    for fd in glob.glob("/proc/[0-9]*/fd/*"):
        try:
            if os.readlink(fd) != real:
                continue
            pid = int(fd.split("/")[2])
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except (OSError, ValueError):
            continue
        holders[pid] = cmdline
    return sorted(holders.items())


def _busy_message(device: str, holders: list[tuple[int, str]]) -> str:
    if not holders:
        return f"{device} is in use by another process"
    who = "; ".join(f"PID {pid} ({cmdline or '?'})" for pid, cmdline in holders)
    mine = " (this process: close the other SyncBoard first)" if any(
        pid == os.getpid() for pid, _ in holders) else ""
    return f"{device} is in use by {who}{mine}"


# What opening and setting up a port can raise (termios.error is no OSError).
_OPEN_ERRORS = (OSError,) + ((termios.error,) if termios is not None else ())


def _open_exclusive(device: str, baud_rate: int) -> serial.Serial:
    """Opens the port so that no other process can (flock + TIOCEXCL), with
    HUPCL so that DTR drops at the last close and the board turns off.
    Raises PortBusy, or LinkError for anything else."""
    try:
        # USB CDC ignores the baud rate, but pyserial wants one.
        port = serial.Serial(device, baud_rate, timeout=0.05, exclusive=True)
    except _OPEN_ERRORS as e:  # serial.SerialException is an OSError
        if getattr(e, "errno", None) in (errno.EBUSY, errno.EAGAIN):
            holders = port_holders(device)
            raise PortBusy(_busy_message(device, holders), holders) from e
        raise LinkError(f"could not open {device}: {e}") from e
    if fcntl is not None:
        try:
            fd = port.fileno()
            fcntl.ioctl(fd, termios.TIOCEXCL)
            attrs = termios.tcgetattr(fd)
            attrs[2] |= termios.HUPCL
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except _OPEN_ERRORS as e:
            port.close()
            raise LinkError(f"could not set up {device}: {e}") from e
        except BaseException:
            port.close()
            raise
    return port


# Open transports in this process, so a second connect() to the same board
# can take the port over instead of being locked out by its own process.
_LIVE: "weakref.WeakSet[Transport]" = weakref.WeakSet()


def _live_transport(device: str) -> "Transport | None":
    real = os.path.realpath(device)
    for transport in list(_LIVE):
        if transport._usable_for_handover() and os.path.realpath(transport.port) == real:
            return transport
    return None


def _poison_after_fork() -> None:
    """In a forked child: drop every inherited connection without any I/O, so
    the child can neither mix bytes into the parent's session nor keep the
    port (and the board) alive after the parent exits."""
    for transport in list(_LIVE):
        transport._forked = True
        port = transport._serial
        fd = getattr(port, "fd", None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            port.fd = None
        port.is_open = False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_poison_after_fork)


class _Pacer:
    """Wakes a keepalive thread early: to stop it, or to re-pace it."""

    def __init__(self):
        self.wake = threading.Event()
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True
        self.wake.set()


def _close_quietly(port: serial.Serial, pacer: _Pacer) -> None:
    pacer.stop()
    try:
        port.close()
    except Exception:
        pass


def _keepalive_loop(ref: "weakref.ref[Transport]", pacer: _Pacer) -> None:
    """Pings the board while the program is idle. Holds only a weak
    reference, so an abandoned connection is still garbage-collected (which
    closes the port and turns the board off)."""
    next_wake = time.monotonic()
    while True:
        transport = ref()
        if transport is None:
            return
        period = transport._keepalive_period
        del transport
        next_wake += period
        pacer.wake.wait(max(0.0, next_wake - time.monotonic()))
        if pacer.stopped:
            return
        if pacer.wake.is_set():  # the lease changed: wait out the new period
            pacer.wake.clear()
            next_wake = time.monotonic()
            continue
        transport = ref()
        if transport is None:
            return
        late = time.monotonic() - next_wake
        if late > 2 * period:
            logger.warning("keepalive ran %.1f s late (the process stalled?); the board "
                           "turns itself off after %.1f s without a request",
                           late, transport._lease_s)
            next_wake = time.monotonic()
        try:
            if not transport._keepalive_tick():
                return
        except Exception:  # never raise into anyone's thread
            logger.debug("keepalive failed", exc_info=True)
        del transport


class Transport:
    """A thread-safe, synchronous request/reply channel to the firmware.

    One request is in flight at a time (enforced with a lock). Unsolicited
    ``$0/log/...`` lines are forwarded to the ``syncboard`` logger whenever
    they are encountered.

    Opening the port takes it exclusively; :meth:`handshake` then starts the
    session. If this process already has a connection to the same board, the
    new one takes over its port (the old object then raises LinkError), so
    re-running a notebook's connect cell just works.
    """

    DEFAULT_TIMEOUT_S = 2.0
    HELLO_RESEND_S = 1.0
    RESYNC_TIMEOUT_S = 10.0

    def __init__(self, port: str | None = None, baud_rate: int = 2_000_000, *,
                 _serial=None):
        # _serial: an already open port object (the unit tests' fake)
        self.port = port if port is not None else find_port()
        self.serial_number = _usb_serial_number(self.port) if _serial is None else None
        self._baud_rate = baud_rate
        self._lock = threading.RLock()
        self._rx = bytearray()
        self._closed = False
        self._superseded = False
        self._forked = False
        self._close_requested = False
        self._broken: LinkError | None = None
        self._resync = False  # a request was interrupted: its reply may come late
        self._last_io = 0.0
        self.session: Hello | None = None
        self._nonce: int | None = None
        self._lease_s = 5.0
        self._keepalive_period = 1.0
        self._keepalive_thread: threading.Thread | None = None
        self._pacer = _Pacer()
        self._off_count: int | None = None
        self._auto_reconnected = False
        self._keepalive_wanted = False
        #: Monotonic deadline of a hold this program set (SyncBoard.hold); a
        #: reconnect's hello ends the board's hold, so reconnect re-arms it.
        self.hold_until = 0.0
        #: A hello that gets no reply resets the USB link once, here and in
        #: every reconnect (SyncBoard.connect's ``usb_reset``).
        self.auto_usb_reset = True
        #: A USB reset of this connection's board was started.
        self.usb_reset_tried = False
        #: The port came from an earlier connection in this process.
        self.handed_over = False
        previous = _live_transport(self.port) if _serial is None else None
        handed = previous._hand_over() if previous is not None else None
        if _serial is not None:
            self._serial, self._tag = _serial, secrets.randbelow(_MAX_TAG) + 1
        elif handed is not None:
            self._serial, self._tag = handed
            self.handed_over = True
            logger.info("took over this process's earlier connection to %s", self.port)
        else:
            self._serial = _open_exclusive(self.port, baud_rate)
            self._tag = secrets.randbelow(_MAX_TAG) + 1
        self._finalizer = weakref.finalize(self, _close_quietly, self._serial, self._pacer)
        _LIVE.add(self)
        logger.debug("connected to %s", self.port)

    def close(self) -> None:
        """Closes the port, for good. The board turns itself off at once
        (DTR drops) unless it is held."""
        self._close_requested = True  # stops an automatic reconnect, too
        self._keepalive_wanted = False
        self._stop_keepalive_thread()
        acquired = self._lock.acquire(timeout=5.0)
        try:
            self._closed = True
            _LIVE.discard(self)
            if not self._superseded:
                self._finalizer()
        finally:
            if acquired:
                self._lock.release()

    def __enter__(self) -> "Transport":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- session --------------------------------------------------------------

    def handshake(self, lease_s: float = 5.0, mode: int = 0, nonce: int | None = None,
                  timeout: float = 10.0, usb_reset: bool | None = None) -> Hello:
        """Starts a session: sends hello and waits for its reply, discarding
        everything older (stale replies, log lines, a dead client's output).

        mode 0 takes over (turns off a board another session left enabled),
        1 adopts it, 2 only observes. The hello is resent every second while
        the board is busy finishing an earlier command, up to ``timeout``.

        If no reply comes, the board's USB link may be wedged (seen once:
        the firmware ran, but nothing got through until a USB reset). With
        ``usb_reset`` (default :attr:`auto_usb_reset`), the USB device is
        then reset once (see :func:`reset_usb_device`) and the hello tried
        again; the board is off afterwards unless held. A reset that is
        refused or impossible leaves the port alone, and the ResponseTimeout
        says why.
        """
        if nonce is None:
            nonce = secrets.randbits(48) | 1
        if usb_reset is None:
            usb_reset = self.auto_usb_reset
        with self._lock:
            try:
                return self._hello(lease_s, mode, nonce, timeout)
            except ResponseTimeout as e:
                if not usb_reset or self.serial_number is None:
                    raise
                no_reply = e
            logger.warning("no reply to hello within %.0f s; resetting the USB link to %s, "
                           "which may be wedged", timeout, self.port)
            try:
                self._reset_usb_and_reopen()
            except LinkError as e:
                if self._broken is None:  # refused before the port was touched
                    raise ResponseTimeout(f"{no_reply}; {e}") from e
                if isinstance(e, PortBusy):
                    raise
                raise LinkError(f"no reply to hello within {timeout:.0f} s, and resetting "
                                f"the USB link failed: {e}") from e
            try:
                return self._hello(lease_s, mode, nonce, timeout)
            except ResponseTimeout as e:
                raise ResponseTimeout(f"{e} (even after resetting its USB link)") from None

    def _hello(self, lease_s: float, mode: int, nonce: int, timeout: float) -> Hello:
        lease_ms = round(lease_s * 1000)
        with self._lock:
            self._check_usable()
            tags = set()
            deadline = time.monotonic() + timeout
            resend_at = 0.0
            while True:
                now = time.monotonic()
                if now >= deadline:
                    raise ResponseTimeout(
                        f"no reply to hello within {timeout:.0f} s: is {self.port} a SyncBoard, "
                        f"and is it stuck in a long command?")
                if now >= resend_at:
                    if tags:
                        logger.info("board busy (finishing an earlier command?); resending hello")
                    tag = self._next_tag()
                    tags.add(tag)
                    self._write(encode_request(tag, "hello", (nonce, lease_ms, mode)))
                    resend_at = now + self.HELLO_RESEND_S
                line = self._read_line(min(deadline, resend_at))
                if line is None:
                    continue
                message = self._parse(line, before_session=True)
                if message is None or message.tag not in tags:
                    if message is not None:
                        logger.debug("discarding stale line: %s", line)
                    continue
                if message.kind == "err":
                    if message.fields[0] == "unknown command":
                        raise FirmwareTooOld(
                            f"the firmware on {self.port} has no hello (older than "
                            f"{'.'.join(map(str, MIN_FIRMWARE))}); reflash it (README: "
                            f"Firmware)")
                    raise command_error("hello", message.fields[0])
                hello = Hello.from_fields(message.fields)
                if hello.nonce != nonce:
                    logger.debug("discarding a stale hello reply: %s", line)
                    continue
                if parse_version(hello.version) < MIN_FIRMWARE:
                    raise FirmwareTooOld(f"firmware {hello.version} is older than "
                                         f"{'.'.join(map(str, MIN_FIRMWARE))}; reflash it")
                self._last_io = time.monotonic()
                self._resync = False
                self.session = hello
                self._nonce = nonce
                self._off_count = hello.off_count
                # Observe mode leaves the board's own lease in place.
                self.set_lease_s(hello.lease_ms / 1000 if hello.lease_ms else lease_s)
                return hello

    def set_lease_s(self, lease_s: float) -> None:
        """Records the board's lease; the keepalive pings at a fifth of it
        (at most 1 s), re-pacing at once if that is now sooner."""
        period = min(1.0, max(0.05, lease_s / 5))
        shorter = period < self._keepalive_period
        self._lease_s = lease_s
        self._keepalive_period = period
        if shorter:
            self._pacer.wake.set()

    def start_keepalive(self) -> None:
        """Pings the board whenever nothing else has for a keepalive period,
        so an idle program (waiting in input(), a notebook between cells)
        keeps the board on. Only a frozen or dead process lets it lapse."""
        if self._closed or self._close_requested or self._superseded:
            return
        self._keepalive_wanted = True
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            return
        self._pacer = _Pacer()
        self._finalizer.detach()
        self._finalizer = weakref.finalize(self, _close_quietly, self._serial, self._pacer)
        self._keepalive_thread = threading.Thread(
            target=_keepalive_loop, args=(weakref.ref(self), self._pacer),
            name="syncboard-keepalive", daemon=True)
        self._keepalive_thread.start()

    def stop_keepalive(self) -> None:
        """Stops the keepalive: the board then turns itself off once the
        program goes a lease without a request."""
        self._keepalive_wanted = False
        self._stop_keepalive_thread()

    def _stop_keepalive_thread(self) -> None:
        self._pacer.stop()
        thread = self._keepalive_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._keepalive_thread = None

    def reconnect(self, timeout_s: float = 5.0, force: bool = False,
                  usb_reset: bool = False) -> Hello:
        """Reopens a lost link (USB reset, re-enumeration under a new name)
        and resumes the session. Does nothing while the link works, unless
        ``force``, or ``usb_reset``, which first resets the USB device (for
        a link that has wedged: requests time out although the board runs;
        a reset that is refused leaves the link as it was).

        The port is found again by USB serial number, retrying until
        ``timeout_s``. If the board then does not answer, the USB device is
        reset once, as in :meth:`handshake` (unless :attr:`auto_usb_reset`
        is off, or this reconnect already reset it). A failed reconnect is
        not retried by the keepalive.

        A board that was held is still on, and carries on as it was (the
        new hello ends the hold; one this program set is sent again).
        Otherwise it turned itself off when the link went (Linux drops DTR
        when it re-probes the port, and a forced reconnect closes it): the
        returned Hello's last_off says why, and the board needs initialising
        again.
        """
        with self._lock:
            self._check_forked()
            if self._superseded or self._closed or self._close_requested:
                raise LinkError("the connection is closed; connect() again")
            if not force and not usb_reset and self._broken is None:
                return self.session
            try:
                if usb_reset:
                    self._reset_usb_and_reopen(timeout_s)
                else:
                    self._reopen(timeout_s)
                logger.info("reconnected on %s", self.port)
                try:
                    hello = self.handshake(self._lease_s, mode=0, nonce=self._nonce,
                                           usb_reset=False if usb_reset else None)
                except SyncBoardError as e:
                    self._broken = LinkError(f"no session after reconnecting ({e})")
                    raise
            except SyncBoardError:
                if self._broken is not None:  # the keepalive leaves it to the program
                    self._auto_reconnected = True
                raise
            self._auto_reconnected = False
            left = self.hold_until - time.monotonic()
            if left >= 1 and hello.enabled and hello.prev_owner == PrevOwner.THIS_SESSION:
                held = int(self.request("hold", round(left * 1000))[0])
                hello = dataclasses.replace(hello, hold_left_ms=held)
            else:
                self.hold_until = 0.0
            if self._keepalive_wanted:
                self.start_keepalive()
            return hello

    def _reopen(self, timeout_s: float = 5.0) -> None:
        """Closes the port and opens it again, found by USB serial number
        (so under a new name if need be), retrying until ``timeout_s``."""
        if self._broken is None:
            self._broken = LinkError(f"link to {self.port} closed for a reconnect")
        try:
            self._serial.close()
        except Exception:
            pass
        self._rx.clear()
        deadline = time.monotonic() + timeout_s
        while True:
            if self._close_requested:
                raise LinkError("the connection was closed during a reconnect")
            try:
                port = (find_port(serial_number=self.serial_number)
                        if self.serial_number else find_port())
                new_port = _open_exclusive(port, self._baud_rate)
                break
            except (SyncBoardNotFound, LinkError) as e:
                if time.monotonic() >= deadline:
                    if isinstance(e, PortBusy):
                        raise
                    raise LinkError(f"could not reopen the SyncBoard within "
                                    f"{timeout_s:.1f} s: {e}") from e
                time.sleep(0.05)
        if self._close_requested:
            new_port.close()
            raise LinkError("the connection was closed during a reconnect")
        self._serial = new_port
        self.port = port
        self._finalizer.detach()
        self._finalizer = weakref.finalize(self, _close_quietly, self._serial, self._pacer)
        self._broken = None

    def _reset_usb_and_reopen(self, timeout_s: float = 5.0) -> None:
        """Resets the board's USB device and reopens the port. A reset that
        is refused (see :func:`reset_usb_device`) raises with the port and
        the link as they were."""
        with self._lock:
            device = self.port

            def close_port() -> None:  # first, so that the port keeps its name
                if self._close_requested:
                    raise LinkError("the connection was closed")
                self.usb_reset_tried = True
                self._broken = self._broken or LinkError(
                    f"link to {device} closed for a USB reset")
                try:
                    self._serial.close()
                except Exception:
                    pass

            reset_usb_device(device, before_reset=close_port)
            self._reopen(timeout_s)

    # -- requests -------------------------------------------------------------

    def request(self, command: str, *args, timeout: float | None = None) -> tuple[str, ...]:
        """Sends one command and returns the fields of its ok reply.

        Raises CommandError on an err reply (BoardDisabled if the system is
        off), ResponseTimeout if no reply arrives in time, LinkError if the
        link fails, and ProtocolError on garbage.
        """
        timeout = self.DEFAULT_TIMEOUT_S if timeout is None else timeout
        self._check_forked()
        with self._lock:
            self._check_usable()
            if self._resync:
                self._resync_now()
            self._drain()
            tag = self._next_tag()
            # Until the reply arrives, a late one may follow: a timeout or an
            # interrupt (Ctrl-C in a notebook) leaves this set.
            self._resync = True
            self._write(encode_request(tag, command, args))
            deadline = time.monotonic() + timeout
            while True:
                line = self._read_line(deadline)
                if line is None:
                    raise ResponseTimeout(
                        f"no reply to '{command}' within {timeout:.1f} s "
                        f"(the board may still have executed it)"
                    )
                message = self._parse(line)
                if message is None:
                    continue
                if message.tag != tag:
                    logger.info("discarding stale reply: %s", line)
                    continue
                self._resync = False
                self._last_io = time.monotonic()
                if message.kind == "err":
                    raise command_error(command, message.fields[0])
                return message.fields

    # -- internals ------------------------------------------------------------

    def _next_tag(self) -> int:
        self._tag = self._tag % _MAX_TAG + 1
        return self._tag

    def _check_forked(self) -> None:
        if self._forked:
            raise SyncBoardError("this SyncBoard connection belongs to the parent process; "
                                 "call SyncBoard.connect() in the child instead")

    def _check_usable(self) -> None:
        self._check_forked()
        if self._superseded:
            raise LinkError("superseded by a newer SyncBoard.connect() in this process")
        if self._closed:
            raise LinkError("the connection is closed")
        if self._broken is not None:
            raise LinkError(f"{self._broken}; call reconnect()")
        if not getattr(self._serial, "is_open", True):
            raise self._link_lost(Exception("the port was closed"))

    def _usable_for_handover(self) -> bool:
        return (not (self._closed or self._close_requested or self._superseded or self._forked)
                and self._broken is None and getattr(self._serial, "is_open", True))

    def _hand_over(self) -> tuple[serial.Serial, int] | None:
        """Gives this connection's open port (and tag counter) to a new
        Transport in the same process. The port stays open, so DTR never
        drops and the board stays on for the new session to take over.
        None if this connection no longer has a working port."""
        if not self._lock.acquire(timeout=5.0):
            raise PortBusy(f"{self.port} is busy with a request on an earlier connection in "
                           f"this process", [(os.getpid(), "this process")])
        try:
            if not self._usable_for_handover():
                return None
            self._superseded = True
            self._keepalive_wanted = False
            self._pacer.stop()  # it never blocks on the lock, so it just exits
            self._finalizer.detach()
            _LIVE.discard(self)
            return self._serial, self._tag
        finally:
            self._lock.release()

    def _link_lost(self, error: Exception) -> LinkError:
        self._broken = LinkError(f"link to {self.port} lost ({error})")
        return self._broken

    def _closed_under_us(self, error: Exception) -> LinkError:
        """pyserial raises TypeError/AttributeError on a port closed by
        another thread meanwhile; anything else is a real bug."""
        if getattr(self._serial, "is_open", True):
            raise error
        return LinkError("the connection was closed during the request")

    def _write(self, data: bytes) -> None:
        try:
            self._serial.write(data)
        except (serial.SerialException, OSError) as e:
            raise self._link_lost(e) from e
        except (TypeError, AttributeError) as e:
            raise self._closed_under_us(e) from e

    def _read_some(self) -> None:
        try:
            waiting = self._serial.in_waiting
            self._rx.extend(self._serial.read(waiting if waiting > 0 else 1))
        except (serial.SerialException, OSError) as e:
            raise self._link_lost(e) from e
        except (TypeError, AttributeError) as e:
            raise self._closed_under_us(e) from e

    def _resync_now(self) -> None:
        """Waits for the board to finish whatever an interrupted request
        started, so the next request does not queue behind it and time out."""
        tag = self._next_tag()
        self._write(encode_request(tag, "ka", ()))
        deadline = time.monotonic() + self.RESYNC_TIMEOUT_S
        while True:
            line = self._read_line(deadline)
            if line is None:
                raise ResponseTimeout(
                    f"the board did not answer within {self.RESYNC_TIMEOUT_S:.0f} s after an "
                    f"interrupted request (still busy?)")
            message = self._parse(line)
            if message is not None and message.tag == tag:
                self._resync = False
                self._last_io = time.monotonic()
                return
            if message is not None:
                logger.info("discarding late reply: %s", line)

    def _keepalive_tick(self) -> bool:
        """One keepalive wake; False ends the thread."""
        if self._closed or self._close_requested or self._superseded or self._forked:
            return False
        if self._broken is not None:
            return self._keepalive_recover()
        if time.monotonic() - self._last_io < self._keepalive_period:
            return True  # the program's own requests keep the lease
        if not self._lock.acquire(blocking=False):
            return True  # a request is in flight; its reply renews the lease
        try:
            if self._closed or self._superseded or self._broken is not None:
                return True
            fields = self.request("ka", timeout=min(1.0, self._lease_s / 3))
            self._note_off_count(int(fields[1]), OffReason(int(fields[2])))
        except LinkError:
            pass  # recovered on the next wake
        except SyncBoardError as e:
            logger.debug("keepalive: %s", e)
        finally:
            self._lock.release()
        return True

    def _keepalive_recover(self) -> bool:
        if self._auto_reconnected:
            return False  # tried once; the error waits for the next request
        self._auto_reconnected = True
        logger.warning("%s; reconnecting", self._broken)
        try:
            hello = self.reconnect(timeout_s=min(0.8 * self._lease_s, 5.0))
        except SyncBoardError as e:
            if not self._close_requested:
                logger.warning("could not reconnect: %s", e)
            return False
        if hello.prev_owner == PrevOwner.THIS_SESSION:
            logger.warning("reconnected; the board was held, and stayed on")
        else:
            logger.warning("reconnected, but the board turned itself off meanwhile (%s)",
                           hello.last_off.describe())
        return True

    def _note_off_count(self, off_count: int, last_off: OffReason) -> None:
        if self._off_count is not None and off_count > self._off_count and last_off in (
                OffReason.LEASE, OffReason.IMAGING, OffReason.HOLD_EXPIRED):
            logger.warning("the board turned itself off: %s", last_off.describe())
        self._off_count = off_count

    def _parse(self, line: str, before_session: bool = False) -> Message | None:
        """Parses one line, absorbing log lines (forwarded to the logger) and
        non-protocol noise (logged, never raised)."""
        try:
            message = parse_line(line)
        except ProtocolError:
            if before_session:
                logger.debug("discarding non-protocol input: %r", line)
            else:
                logger.warning("discarding non-protocol input: %r", line)
            return None
        if message.kind == "log":
            text = message.fields[0]
            if before_session:
                logger.info("firmware (before this session): %s", text)
            elif text.startswith("ERROR"):
                logger.error("firmware: %s", text)
            elif text.startswith("WARNING"):
                logger.warning("firmware: %s", text)
            else:
                logger.info("firmware: %s", text)
            return None
        return message

    def _pop_line(self) -> str | None:
        """Removes and returns the next complete line in the buffer, if any.
        A line starts at its last '$': anything before it is a fragment of an
        earlier, cut-off line."""
        newline = self._rx.find(b"\n")
        if newline == -1:
            return None
        raw = self._rx[:newline]
        del self._rx[: newline + 1]
        cut = raw.rfind(b"$")
        if cut > 0:
            logger.debug("discarding a cut-off fragment: %r", bytes(raw[:cut]))
            raw = raw[cut:]
        return raw.rstrip(b"\r").decode("ascii", errors="replace")

    def _read_line(self, deadline: float) -> str | None:
        """Returns the next complete line, or None once ``deadline`` passes."""
        while True:
            line = self._pop_line()
            if line is not None:
                return line
            if time.monotonic() >= deadline:
                return None
            self._read_some()

    def _drain(self) -> None:
        """Processes any pending input (logs, stale replies) without blocking."""
        try:
            waiting = self._serial.in_waiting
            if waiting:
                self._rx.extend(self._serial.read(waiting))
        except (serial.SerialException, OSError) as e:
            raise self._link_lost(e) from e
        except (TypeError, AttributeError) as e:
            raise self._closed_under_us(e) from e
        while (line := self._pop_line()) is not None:
            if line:
                self._parse(line)
