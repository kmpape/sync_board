"""Transport tests against a scripted fake serial port."""

import errno
import gc
import logging
import threading
import time

import pytest
import serial

from syncboard import transport as transport_module
from syncboard.protocol import (
    Aborted,
    BoardDisabled,
    CommandError,
    FirmwareTooOld,
    LinkError,
    OffReason,
    PortBusy,
    PrevOwner,
    ResponseTimeout,
    SyncBoardError,
)
from syncboard.transport import Transport, _MAX_TAG

HELLO_OK = "${tag}/ok/syncboard/2.3.0/{nonce}/1000/0/5000/0/0/0/0/0/0/0/0\n"


class FakeSerial:
    """Answers each written request from a queue of canned reply templates.

    ``{tag}`` in a template is replaced by the request's tag, ``{nonce}`` by
    a hello's nonce. A callable template gets (tag, fields) and returns the
    reply text.
    """

    def __init__(self, replies=(), rx=b""):
        self.replies = list(replies)
        self.written = []
        self.rx = rx
        self.closed = False
        self.fd = None
        self.is_open = True
        self.lock = threading.Lock()

    def write(self, data):
        with self.lock:
            self.written.append(data)
            tag, _, rest = data.decode().rstrip("\n").lstrip("$").partition("/")
            fields = rest.split("/")
            nonce = fields[1] if fields[0] == "hello" else ""
            if self.replies:
                reply = self.replies.pop(0)
                if callable(reply):
                    reply = reply(tag, fields)
                self.rx += reply.format(tag=tag, nonce=nonce).encode()

    @property
    def in_waiting(self):
        return len(self.rx)

    def read(self, n):
        with self.lock:
            chunk, self.rx = self.rx[:n], self.rx[n:]
        if not chunk:
            time.sleep(0.001)
        return chunk

    def close(self):
        self.closed = True

    def commands(self):
        return [w.decode().split("/")[1].rstrip("\n") for w in self.written]


def make_transport(replies=(), rx=b""):
    return Transport("fake", _serial=FakeSerial(replies, rx))


def tag_of(data: bytes) -> int:
    return int(data.decode().lstrip("$").split("/", 1)[0])


# -- requests -----------------------------------------------------------------

def test_request_returns_ok_fields():
    transport = make_transport(["${tag}/ok/3.14/7\n"])
    assert transport.request("readAdc", 1) == ("3.14", "7")
    [written] = transport._serial.written
    assert written.endswith(b"/readAdc/1\n")
    assert 1 <= tag_of(written) <= _MAX_TAG


def test_tags_start_random_and_wrap():
    tags = {make_transport()._tag for _ in range(5)}
    assert len(tags) > 1
    transport = make_transport()
    transport._tag = _MAX_TAG
    assert transport._next_tag() == 1
    assert transport._next_tag() == 2


def test_err_reply_raises_command_error():
    transport = make_transport(["${tag}/err/no such channel\n"])
    with pytest.raises(CommandError, match="no such channel") as info:
        transport.request("setDac", 1, 1.0)
    assert type(info.value) is CommandError


def test_disabled_and_aborted_errors_have_their_own_types():
    transport = make_transport([
        "${tag}/err/system is disabled (the host closed the port, 3.0 s ago); send 'enable' "
        "first\n",
        "${tag}/err/aborted: the host closed the port\n",
    ])
    with pytest.raises(BoardDisabled, match="system is disabled"):
        transport.request("setDac", 1, 1.0)
    with pytest.raises(Aborted):
        transport.request("calibrateLed", 1, 1.0)


def test_log_lines_are_skipped_and_forwarded(caplog):
    transport = make_transport(["$0/log/WARNING: something\n${tag}/ok\n"])
    with caplog.at_level("WARNING", logger="syncboard"):
        assert transport.request("enable") == ()
    assert "something" in caplog.text


def test_after_a_timeout_the_next_request_waits_for_the_board_first():
    # The board is still busy with the timed-out request: its late reply,
    # then the resync ping's, then the new request's.
    transport = make_transport(["", "$1/ok/stale\n${tag}/ok\n", "${tag}/ok/fresh\n"])
    with pytest.raises(ResponseTimeout):
        transport.request("ping", timeout=0.05)
    assert transport.request("ping") == ("fresh",)
    assert transport._serial.commands() == ["ping", "ka", "ping"]


def test_an_interrupted_request_also_resyncs():
    def interrupt(tag, fields):
        raise KeyboardInterrupt

    transport = make_transport([interrupt, "${tag}/ok\n", "${tag}/ok/2\n"])
    with pytest.raises(KeyboardInterrupt):
        transport.request("readAdc", 1)
    assert transport.request("readAdc", 1) == ("2",)
    assert transport._serial.commands() == ["readAdc", "ka", "readAdc"]


def test_timeout_raises():
    transport = make_transport([""])
    with pytest.raises(ResponseTimeout):
        transport.request("ping", timeout=0.05)


def test_a_line_starts_at_its_last_dollar():
    # A cut-off fragment glued in front of a reply is dropped.
    transport = make_transport(["$12/ok/1.0/2.0/3.${tag}/ok/fresh\n"])
    assert transport.request("ping") == ("fresh",)


def test_io_errors_become_link_errors_and_stick():
    transport = make_transport()

    def broken_read(n):
        raise serial.SerialException("device reports readiness to read but returned no data")

    transport._serial.read = broken_read
    transport._serial.rx = b"x"
    with pytest.raises(LinkError, match="lost"):
        transport.request("ping")
    with pytest.raises(LinkError, match="reconnect"):
        transport.request("ping")
    assert isinstance(LinkError("x"), SyncBoardError)


# -- the session handshake -----------------------------------------------------

def test_hello_skips_everything_before_its_reply(caplog):
    stale = (b"ack/7.0/8.0\n"                                # cut-off output
             b"$0/log/syncboard 2.3.0 booted\n"               # a dropped log
             b"$5/ok/syncboard/2.3.0/999/1/0/5000/0/0/0/0/0/0/0/0\n")  # an old hello
    # Same tag as ours but another session's nonce: a stale reply, not ours.
    wrong_nonce = "${tag}/ok/syncboard/2.3.0/12345/1/0/5000/0/0/0/0/0/0/0/0\n"
    transport = make_transport([wrong_nonce + HELLO_OK], rx=stale)
    with caplog.at_level("INFO", logger="syncboard"):
        hello = transport.handshake(lease_s=5.0, mode=0)
    assert hello.version == "2.3.0" and not hello.enabled
    assert hello.nonce == transport._nonce != 12345
    assert transport.session is hello
    assert "(before this session): syncboard 2.3.0 booted" in caplog.text
    [written] = transport._serial.written
    assert written.decode().split("/")[1:] == ["hello", str(hello.nonce), "5000", "0\n"]


def test_hello_is_resent_while_the_board_is_busy():
    first_tag = []

    def reply_to_first(tag, fields):
        return HELLO_OK.replace("{tag}", first_tag[0])

    def remember(tag, fields):
        first_tag.append(tag)
        return ""

    transport = make_transport([remember, reply_to_first])
    transport.HELLO_RESEND_S = 0.05
    hello = transport.handshake()
    assert transport._serial.commands() == ["hello", "hello"]
    assert hello.nonce == transport._nonce


def test_old_firmware_raises_firmware_too_old():
    transport = make_transport(["${tag}/err/unknown command\n"])
    with pytest.raises(FirmwareTooOld, match="reflash"):
        transport.handshake()
    transport = make_transport([HELLO_OK.replace("2.3.0", "2.2.9")])
    with pytest.raises(FirmwareTooOld):
        transport.handshake()


def test_hello_fields_from_newer_firmware_are_tolerated():
    reply = "${tag}/ok/syncboard/2.4.1/{nonce}/1000/1/30000/0/4/7/12/1/0/0/0/99/123\n"
    hello = make_transport([reply]).handshake(lease_s=30)
    assert hello.enabled and hello.lease_ms == 30000
    assert hello.off_count == 4 and int(hello.last_off) == 7
    assert hello.prev_owner == PrevOwner.THIS_SESSION


# -- opening the port ----------------------------------------------------------

def test_a_busy_port_names_who_has_it(monkeypatch):
    def busy(*args, **kwargs):
        raise serial.SerialException(errno.EAGAIN, "Could not exclusively lock port")

    monkeypatch.setattr(transport_module.serial, "Serial", busy)
    monkeypatch.setattr(transport_module, "port_holders",
                        lambda device: [(4242, "python minimal_on.py")])
    with pytest.raises(PortBusy, match="PID 4242 .python minimal_on.py.") as info:
        transport_module._open_exclusive("/dev/ttyACM0", 2_000_000)
    assert info.value.holders == [(4242, "python minimal_on.py")]


def test_open_closes_the_port_if_setup_fails(monkeypatch):
    opened = []

    class Port:
        def __init__(self, *args, **kwargs):
            self.closed = False
            opened.append(self)

        def fileno(self):
            raise OSError(errno.ENOTTY, "not a tty")

        def close(self):
            self.closed = True

    monkeypatch.setattr(transport_module.serial, "Serial", Port)
    with pytest.raises(OSError):
        transport_module._open_exclusive("/dev/ttyACM0", 2_000_000)
    assert opened[0].closed


def test_a_second_connection_in_this_process_takes_the_port_over(monkeypatch):
    first = make_transport()
    first.port = "/dev/fake-syncboard"
    monkeypatch.setattr(transport_module, "_usb_serial_number", lambda device: None)
    monkeypatch.setattr(transport_module, "_open_exclusive",
                        lambda *a: pytest.fail("should not reopen"))
    second = Transport("/dev/fake-syncboard")
    assert second._serial is first._serial and second._tag == first._tag
    with pytest.raises(LinkError, match="superseded"):
        first.request("ping")
    first.close()  # must not close the port the second one now uses
    assert not second._serial.closed
    second.close()
    assert second._serial.closed


def test_an_abandoned_connection_closes_its_port():
    transport = make_transport()
    port = transport._serial
    del transport
    gc.collect()
    assert port.closed


def test_a_forked_child_cannot_use_the_parents_connection():
    import os

    transport = make_transport()
    read_end, write_end = os.pipe()
    transport._serial.fd = write_end
    try:
        transport_module._poison_after_fork()  # what os.fork() runs in the child
        with pytest.raises(SyncBoardError, match="parent process"):
            transport.request("ping")
        with pytest.raises(OSError):
            os.fstat(write_end)  # closed, without any I/O
    finally:
        os.close(read_end)


# -- reconnect -----------------------------------------------------------------

def test_reconnect_does_nothing_while_the_link_works():
    transport = make_transport([HELLO_OK])
    hello = transport.handshake()
    assert transport.reconnect() is hello
    assert not transport._serial.closed


def test_reconnect_retries_then_resumes_the_session(monkeypatch):
    transport = make_transport([HELLO_OK])
    transport.serial_number = "15087930"
    nonce = transport.handshake().nonce
    transport._broken = LinkError("link to fake lost (EIO)")
    attempts = []
    resumed = HELLO_OK.replace("/1000/0/", "/2000/1/").replace("/0/0/0/0\n", "/1/0/0/0\n")
    new_port = FakeSerial([resumed])

    def find(hwid=None, serial_number=None):
        attempts.append(serial_number)
        if len(attempts) == 1:
            raise transport_module.SyncBoardNotFound("re-enumerating")
        return "/dev/ttyACM1"

    def open_exclusive(device, baud):
        if len(attempts) == 2:
            raise PortBusy("udev is probing it")
        return new_port

    monkeypatch.setattr(transport_module, "find_port", find)
    monkeypatch.setattr(transport_module, "_open_exclusive", open_exclusive)
    hello = transport.reconnect(timeout_s=2.0)
    assert attempts == ["15087930"] * 3
    assert transport.port == "/dev/ttyACM1"
    assert hello.nonce == nonce and hello.enabled
    assert hello.prev_owner == PrevOwner.THIS_SESSION
    assert new_port.commands() == ["hello"]
    assert new_port.written[0].decode().split("/")[2] == str(nonce)


# -- keepalive -----------------------------------------------------------------

def test_keepalive_pings_only_while_idle_and_stops_on_close():
    transport = make_transport(["${tag}/ok/1/0/0\n"] * 1000)
    transport.set_lease_s(0.25)  # a ka every 50 ms when idle
    transport.start_keepalive()
    time.sleep(0.3)
    idle_pings = transport._serial.commands().count("ka")
    assert 3 <= idle_pings <= 7
    with transport._lock:  # a request in flight: no pings
        n = len(transport._serial.written)
        time.sleep(0.2)
        assert len(transport._serial.written) == n
    transport.close()
    n = len(transport._serial.written)
    time.sleep(0.15)
    assert len(transport._serial.written) == n
    assert transport._keepalive_thread is None


def test_keepalive_warns_when_the_board_turned_itself_off(caplog):
    transport = make_transport(["${tag}/ok/0/1/2\n"] * 100)
    transport._off_count = 0
    transport.set_lease_s(0.25)
    with caplog.at_level("WARNING", logger="syncboard"):
        transport.start_keepalive()
        time.sleep(0.15)
        transport.close()
    assert "turned itself off: its lease expired" in caplog.text
    assert transport._off_count == 1
    assert OffReason(2) is OffReason.LEASE


def test_open_errors_become_link_errors(monkeypatch):
    import termios

    class Port:
        def __init__(self, *args, **kwargs):
            self.closed = False

        def fileno(self):
            return 99

        def close(self):
            self.closed = True

    def bad_ioctl(fd, request, *args):
        raise termios.error(5, "Input/output error")

    monkeypatch.setattr(transport_module.serial, "Serial", Port)
    monkeypatch.setattr(transport_module.fcntl, "ioctl", bad_ioctl)
    with pytest.raises(LinkError, match="could not set up"):
        transport_module._open_exclusive("/dev/ttyACM0", 2_000_000)


def test_no_handover_of_a_broken_or_closed_port(monkeypatch):
    first = make_transport()
    first.port = "/dev/fake-syncboard"
    first._broken = LinkError("link lost (EIO)")
    monkeypatch.setattr(transport_module, "_usb_serial_number", lambda device: None)
    fresh = FakeSerial()
    monkeypatch.setattr(transport_module, "_open_exclusive", lambda *a: fresh)
    second = Transport("/dev/fake-syncboard")
    assert second._serial is fresh and not second.handed_over
    third = Transport("/dev/fake-syncboard")  # second is healthy: taken over
    assert third.handed_over and third._serial is fresh


def test_a_failed_handover_leaves_the_old_keepalive_running(monkeypatch):
    first = make_transport(["${tag}/ok/1/0/0\n"] * 100)
    first.port = "/dev/fake-syncboard"
    first.start_keepalive()
    monkeypatch.setattr(transport_module, "_usb_serial_number", lambda device: None)
    held = threading.Event()
    release = threading.Event()

    def busy():
        with first._lock:
            held.set()
            release.wait(10)

    threading.Thread(target=busy, daemon=True).start()
    held.wait(1)
    with pytest.raises(PortBusy):  # another thread has a request in flight
        _hand_over_with_short_wait(first)
    release.set()
    assert first._keepalive_thread.is_alive() and not first._superseded
    first.close()


def _hand_over_with_short_wait(transport):
    """_hand_over, waiting 0.1 s instead of 5 s for the lock."""
    lock = transport._lock

    class Impatient:
        def acquire(self, timeout=-1):
            return lock.acquire(timeout=0.1)

        def release(self):
            lock.release()

    transport._lock = Impatient()
    try:
        return transport._hand_over()
    finally:
        transport._lock = lock


def test_reconnect_after_close_refuses_and_close_stops_a_reconnect(monkeypatch):
    transport = make_transport([HELLO_OK])
    transport.handshake()
    transport.close()
    with pytest.raises(LinkError, match="closed"):
        transport.reconnect(force=True)

    transport = make_transport([HELLO_OK])
    transport.handshake()
    transport._broken = LinkError("link lost")

    def find(hwid=None, serial_number=None):
        transport._close_requested = True  # close() from another thread
        raise transport_module.SyncBoardNotFound("re-enumerating")

    monkeypatch.setattr(transport_module, "find_port", find)
    with pytest.raises(LinkError, match="closed during a reconnect"):
        transport.reconnect(timeout_s=1.0)


def test_a_failed_forced_reconnect_leaves_the_link_marked_broken(monkeypatch):
    transport = make_transport([HELLO_OK])
    transport.handshake()

    def gone(hwid=None, serial_number=None):
        raise transport_module.SyncBoardNotFound("unplugged")

    monkeypatch.setattr(transport_module, "find_port", gone)
    with pytest.raises(LinkError, match="could not reopen"):
        transport.reconnect(timeout_s=0.1, force=True)
    with pytest.raises(LinkError, match="call reconnect"):
        transport.request("ping")


def test_a_successful_reconnect_rearms_the_automatic_one(monkeypatch):
    transport = make_transport([HELLO_OK])
    transport.handshake()
    transport._auto_reconnected = True  # an earlier automatic reconnect failed
    transport._broken = LinkError("link lost")
    monkeypatch.setattr(transport_module, "find_port", lambda **kw: "/dev/ttyACM0")
    monkeypatch.setattr(transport_module, "_open_exclusive", lambda *a: FakeSerial([HELLO_OK]))
    transport.reconnect()
    assert transport._auto_reconnected is False


def test_a_shorter_lease_repaces_the_keepalive_at_once():
    transport = make_transport(["${tag}/ok/1/0/0\n"] * 100)
    transport.set_lease_s(5.0)  # 1 s period
    transport.start_keepalive()
    time.sleep(0.1)
    t0 = time.monotonic()
    transport.set_lease_s(0.25)  # 50 ms period
    while "ka" not in transport._serial.commands():
        assert time.monotonic() - t0 < 0.3
        time.sleep(0.005)
    transport.close()


def test_reconnect_rearms_a_hold_this_program_set(monkeypatch):
    transport = make_transport([HELLO_OK])
    transport.handshake()
    transport.hold_until = time.monotonic() + 60
    transport._broken = LinkError("link lost")
    resumed = HELLO_OK.replace("/1000/0/", "/2000/1/").replace("/0/0/0/0\n", "/1/0/0/0\n")
    new_port = FakeSerial([resumed, "${tag}/ok/59000\n"])
    monkeypatch.setattr(transport_module, "find_port", lambda **kw: "/dev/ttyACM0")
    monkeypatch.setattr(transport_module, "_open_exclusive", lambda *a: new_port)
    hello = transport.reconnect()
    assert new_port.commands() == ["hello", "hold"]
    assert 58000 <= int(new_port.written[1].decode().split("/")[2]) <= 60000
    assert hello.hold_left_ms == 59000


def test_a_port_closed_under_a_request_is_a_link_error():
    transport = make_transport()
    transport._serial.is_open = False

    def closed(*args):
        raise TypeError("'NoneType' object cannot be interpreted as an integer")

    transport._serial.read = closed
    transport._serial.rx = b"x"
    with pytest.raises(LinkError, match="closed during the request"):
        transport._read_some()
    transport._serial.is_open = True
    with pytest.raises(TypeError):  # a real bug still surfaces
        transport._read_some()


# -- USB reset -------------------------------------------------------------------

class PortInfo:
    def __init__(self, device, usb_device_path, serial_number="15087930",
                 hwid="USB VID:PID=16C0:0483 SER=15087930 LOCATION=1-4:1.0"):
        self.device = device
        self.usb_device_path = usb_device_path
        self.serial_number = serial_number
        self.hwid = hwid


def test_usb_device_node_comes_from_sysfs(tmp_path, monkeypatch):
    (tmp_path / "busnum").write_text("1\n")
    (tmp_path / "devnum").write_text("70\n")
    monkeypatch.setattr(transport_module.serial.tools.list_ports, "comports",
                        lambda: [PortInfo("/dev/ttyACM7", str(tmp_path))])
    assert transport_module.usb_device_node("/dev/ttyACM7") == "/dev/bus/usb/001/070"
    assert transport_module.usb_device_node("/dev/ttyACM8") is None


def _usb_node_at(monkeypatch, info, holders=()):
    calls = []
    monkeypatch.setattr(transport_module, "_port_info", lambda device: info)
    monkeypatch.setattr(transport_module, "_usb_node", lambda port: "/dev/bus/usb/001/070")
    monkeypatch.setattr(transport_module, "port_holders", lambda device: list(holders))
    monkeypatch.setattr(transport_module.os, "open", lambda path, flags: calls.append(path) or 42)
    monkeypatch.setattr(transport_module.os, "close", lambda fd: calls.append(("close", fd)))
    monkeypatch.setattr(transport_module.fcntl, "ioctl",
                        lambda fd, request, arg: calls.append((fd, hex(request))))
    return calls


def test_reset_usb_device_issues_usbdevfs_reset(monkeypatch):
    own = (transport_module.os.getpid(), "this process")
    calls = _usb_node_at(monkeypatch, PortInfo("/dev/ttyACM0", "/sys/x"), [own])
    transport_module.reset_usb_device("/dev/ttyACM0",
                                      before_reset=lambda: calls.append("before"))
    assert calls == ["/dev/bus/usb/001/070", "before", (42, "0x5514"), ("close", 42)]

    def denied(path, flags):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(transport_module.os, "open", denied)
    with pytest.raises(LinkError, match="udev rule"):
        transport_module.reset_usb_device("/dev/ttyACM0", before_reset=pytest.fail)


def test_only_a_syncboard_nobody_else_has_open_is_reset(monkeypatch):
    librecal = PortInfo("/dev/ttyACM1", "/sys/x", hwid="USB VID:PID=1209:4122 SER=0042")
    calls = _usb_node_at(monkeypatch, librecal)
    with pytest.raises(LinkError, match="not a SyncBoard"):
        transport_module.reset_usb_device("/dev/ttyACM1", before_reset=pytest.fail)
    calls += _usb_node_at(monkeypatch, PortInfo("/dev/ttyACM0", "/sys/x"),
                          [(4242, "python other.py")])
    with pytest.raises(PortBusy, match="PID 4242") as busy:
        transport_module.reset_usb_device("/dev/ttyACM0", before_reset=pytest.fail)
    assert busy.value.holders == [(4242, "python other.py")] and calls == []


def _wedged_then_fine(monkeypatch, transport, replies_after_reset):
    """The fake port never answers; after a 'USB reset' a new one does."""
    events = []
    new_port = FakeSerial(replies_after_reset)

    def reset(device, before_reset=None):
        before_reset()
        events.append(("reset", device, transport._serial.closed))

    monkeypatch.setattr(transport_module, "reset_usb_device", reset)
    monkeypatch.setattr(transport_module, "find_port", lambda **kw: "/dev/ttyACM1")
    monkeypatch.setattr(transport_module, "_open_exclusive",
                        lambda *a: events.append("open") or new_port)
    return events, new_port


def test_a_hello_with_no_reply_resets_the_usb_link_once(monkeypatch, caplog):
    transport = make_transport()  # never answers
    transport.port, transport.serial_number = "/dev/ttyACM0", "15087930"
    events, new_port = _wedged_then_fine(monkeypatch, transport, [HELLO_OK])
    transport.HELLO_RESEND_S = 0.05
    with caplog.at_level("WARNING", logger="syncboard"):
        hello = transport.handshake(timeout=0.15)
    assert events == [("reset", "/dev/ttyACM0", True), "open"]  # closed before the reset
    assert transport.port == "/dev/ttyACM1" and transport._serial is new_port
    assert hello.nonce == transport._nonce and new_port.commands() == ["hello"]
    assert "may be wedged" in caplog.text


def test_no_usb_reset_when_turned_off_or_not_a_usb_port(monkeypatch):
    transport = make_transport()
    transport.serial_number = "15087930"
    monkeypatch.setattr(transport_module, "reset_usb_device",
                        lambda device: pytest.fail("must not reset"))
    with pytest.raises(ResponseTimeout):
        transport.handshake(timeout=0.1, usb_reset=False)
    transport = make_transport()  # a fake port: no serial number
    with pytest.raises(ResponseTimeout):
        transport.handshake(timeout=0.1)


def test_still_no_reply_after_the_reset(monkeypatch):
    transport = make_transport()
    transport.serial_number = "15087930"
    events, _ = _wedged_then_fine(monkeypatch, transport, [])
    with pytest.raises(ResponseTimeout, match="even after resetting its USB link"):
        transport.handshake(timeout=0.1)
    assert [e for e in events if e != "open"][0][0] == "reset" and len(events) == 2


def test_a_refused_usb_reset_leaves_the_port_alone(monkeypatch):
    transport = make_transport()
    transport.serial_number = "15087930"

    def denied(device, before_reset=None):
        raise LinkError("no permission to reset /dev/bus/usb/001/070")

    monkeypatch.setattr(transport_module, "reset_usb_device", denied)
    with pytest.raises(ResponseTimeout, match="no reply to hello .* no permission"):
        transport.handshake(timeout=0.1)
    assert not transport._serial.closed and transport._broken is None
    assert not transport.usb_reset_tried


def test_a_failed_usb_reset_says_why(monkeypatch):
    transport = make_transport()
    transport.serial_number = "15087930"

    def failed(device, before_reset=None):
        before_reset()
        raise LinkError("resetting /dev/bus/usb/001/070 failed: [Errno 19] No such device")

    monkeypatch.setattr(transport_module, "reset_usb_device", failed)
    with pytest.raises(LinkError, match="resetting the USB link failed: .* No such device"):
        transport.handshake(timeout=0.1)
    assert transport._serial.closed and transport.usb_reset_tried


def test_reconnect_with_a_usb_reset_resumes_the_session(monkeypatch):
    transport = make_transport([HELLO_OK])
    transport.serial_number = "15087930"
    nonce = transport.handshake().nonce
    resumed = HELLO_OK.replace("/1000/0/", "/2000/1/").replace("/0/0/0/0\n", "/1/0/0/0\n")
    events, new_port = _wedged_then_fine(monkeypatch, transport, [resumed])
    hello = transport.reconnect(usb_reset=True)  # the link looked healthy
    assert events[0][0] == "reset" and hello.nonce == nonce and hello.enabled
    assert new_port.written[0].decode().split("/")[2] == str(nonce)


def _short_hellos(monkeypatch):
    """reconnect's hellos give up after 0.1 s instead of 10."""
    handshake = Transport.handshake
    monkeypatch.setattr(Transport, "handshake",
                        lambda self, *a, timeout=10.0, **kw: handshake(self, *a, timeout=0.1, **kw))


def test_a_refused_usb_reset_keeps_a_working_link(monkeypatch):
    transport = make_transport([HELLO_OK, "${tag}/ok/pong\n"])
    transport.serial_number = "15087930"
    transport.handshake()

    def refused(device, before_reset=None):
        raise LinkError("/dev/ttyACM0 is not a SyncBoard")

    monkeypatch.setattr(transport_module, "reset_usb_device", refused)
    with pytest.raises(LinkError, match="not a SyncBoard"):
        transport.reconnect(usb_reset=True)
    assert transport.request("ping") == ("pong",)
    assert transport._auto_reconnected is False


def test_a_reconnect_keeps_connects_usb_reset_choice(monkeypatch):
    transport = make_transport([HELLO_OK])
    transport.serial_number = "15087930"
    transport.handshake()
    transport.auto_usb_reset = False  # connect(usb_reset=False)
    transport._broken = LinkError("link lost")
    monkeypatch.setattr(transport_module, "reset_usb_device",
                        lambda *a, **kw: pytest.fail("must not reset"))
    monkeypatch.setattr(transport_module, "find_port", lambda **kw: "/dev/ttyACM0")
    monkeypatch.setattr(transport_module, "_open_exclusive", lambda *a: FakeSerial())
    _short_hellos(monkeypatch)
    with pytest.raises(ResponseTimeout):
        transport.reconnect()


def test_the_keepalive_does_not_retry_a_failed_reconnect(monkeypatch):
    transport = make_transport([HELLO_OK])
    transport.serial_number = "15087930"
    transport.handshake()
    events, _ = _wedged_then_fine(monkeypatch, transport, [])
    _short_hellos(monkeypatch)
    with pytest.raises(ResponseTimeout, match="no reply to hello"):
        transport.reconnect(usb_reset=True)
    assert [e[0] for e in events if e != "open"] == ["reset"]  # reset once, not again
    assert transport._keepalive_tick() is False  # left to the program
    assert [e[0] for e in events if e != "open"] == ["reset"]

