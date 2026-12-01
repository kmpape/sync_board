"""Wire protocol encoding/decoding (pure functions; no serial I/O here).

Every message is one ASCII line. Fields are ``/``-separated::

    request : $<tag>/<command>[/<arg>...]
    reply   : $<tag>/ok[/<value>...]        exactly one reply per request
              $<tag>/err/<message>          message may itself contain '/'
    async   : $0/log/<text>                 unsolicited firmware output

``tag`` is a positive integer chosen by the host and echoed by the firmware,
so replies are unambiguously matched to requests even after a timeout.

A session starts with ``hello`` (see :class:`Hello`), and the board only
stays enabled while its host is there: src/Host.h has the rules.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum


class SyncBoardError(Exception):
    """Base class for all errors raised by this package."""


class ProtocolError(SyncBoardError):
    """The serial stream contained something that is not valid protocol."""


class ResponseTimeout(SyncBoardError):
    """No reply arrived in time.

    The board may still have executed the request; callers must not blindly
    retry commands with side effects.
    """


class CommandError(SyncBoardError):
    """The firmware answered a request with an err reply."""

    def __init__(self, command: str, message: str):
        super().__init__(f"{command}: {message}")
        self.command = command
        self.message = message


class BoardDisabled(CommandError):
    """The command needs an enabled system. The message says why it is off,
    e.g. the board turned itself off because its lease expired."""


class Aborted(CommandError):
    """The firmware abandoned a long command because the host that sent it
    went away (only seen by a host that reopened the port meanwhile)."""


class LinkError(SyncBoardError, ConnectionError):
    """The serial link failed (USB reset, cable pulled, port closed). Call
    ``reconnect()`` (the keepalive tries once by itself). Unless it was held,
    the board turned itself off when the link went: initialise it again."""


class PortBusy(LinkError):
    """Another process, or another connection in this one, has the port."""

    def __init__(self, message: str, holders: list[tuple[int, str]] = ()):
        super().__init__(message)
        #: (pid, command line) of each process with the port open.
        self.holders = list(holders)


class FirmwareTooOld(SyncBoardError):
    """The firmware predates this client (no hello); reflash it."""


def command_error(command: str, message: str) -> CommandError:
    """The CommandError subclass for an err reply's message."""
    if message.startswith("system is disabled"):
        return BoardDisabled(command, message)
    if message.startswith("aborted:"):
        return Aborted(command, message)
    return CommandError(command, message)


#: The oldest firmware with the session protocol (hello, lease, hold).
MIN_FIRMWARE = (2, 3, 0)


class OffReason(IntEnum):
    """Why the system last turned off (src/Host.h, Off)."""

    NONE = 0          # not since boot
    HOST = 1          # disable or resetConfig
    LEASE = 2         # no request within the lease
    PORT_CLOSED = 3   # the host closed the port, or died
    TAKEOVER = 4      # a new session took the board over
    IMAGING = 5       # image sequence timeout
    HOLD_EXPIRED = 6  # a hold ran out

    @classmethod
    def _missing_(cls, value):
        # A reason from newer firmware: keep the number.
        if not isinstance(value, int):
            return None
        member = int.__new__(cls, value)
        member._name_ = f"REASON_{value}"
        member._value_ = value
        return member

    def describe(self) -> str:
        return _OFF_TEXT.get(self, f"reason {int(self)}")


_OFF_TEXT = {
    OffReason.NONE: "not turned off since boot",
    OffReason.HOST: "disabled by the host",
    OffReason.LEASE: "its lease expired (no request in time)",
    OffReason.PORT_CLOSED: "the host closed the port",
    OffReason.TAKEOVER: "taken over by a new session",
    OffReason.IMAGING: "the image sequence timed out",
    OffReason.HOLD_EXPIRED: "its hold expired",
}


class PrevOwner(IntEnum):
    """Who had the board enabled when a hello arrived."""

    NONE = 0          # it was disabled
    THIS_SESSION = 1  # this nonce: a resumed session
    OTHER = 2         # another session, or a terminal


def _int(fields: tuple[str, ...], i: int, default: int = 0) -> int:
    return int(fields[i]) if i < len(fields) else default


@dataclass(frozen=True)
class Hello:
    """The board's reply to hello: who it is and what it was doing."""

    version: str
    nonce: int
    uptime_ms: int
    enabled: bool          # after this hello (a takeover turns it off)
    lease_ms: int
    hold_left_ms: int
    off_count: int         # off transitions since boot
    last_off: OffReason
    last_off_age_ms: int
    prev_owner: PrevOwner
    tx_dropped: int        # output lines dropped since boot (no reader)
    rx_discarded: int      # partial request lines discarded since boot
    rx_replayed: int = 0   # replayed requests dropped since boot

    @classmethod
    def from_fields(cls, fields: tuple[str, ...]) -> "Hello":
        """Parses an ok reply's fields; extra trailing fields (newer
        firmware) are ignored, missing ones default to 0."""
        if len(fields) < 3 or fields[0] != "syncboard":
            raise ProtocolError(f"not a SyncBoard hello reply: {fields}")
        return cls(
            version=fields[1],
            nonce=int(fields[2]),
            uptime_ms=_int(fields, 3),
            enabled=_int(fields, 4) == 1,
            lease_ms=_int(fields, 5),
            hold_left_ms=_int(fields, 6),
            off_count=_int(fields, 7),
            last_off=OffReason(_int(fields, 8)),
            last_off_age_ms=_int(fields, 9),
            prev_owner=PrevOwner(_int(fields, 10)),
            tx_dropped=_int(fields, 11),
            rx_discarded=_int(fields, 12),
            rx_replayed=_int(fields, 13),
        )

    @property
    def version_tuple(self) -> tuple[int, ...]:
        return parse_version(self.version)


def parse_version(version: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in version.split("."))
    except ValueError:
        raise ProtocolError(f"unparseable firmware version {version!r}") from None


@dataclass(frozen=True)
class Message:
    """One parsed protocol line."""

    tag: int
    kind: str  # "ok", "err" or "log"
    fields: tuple[str, ...]  # values (ok), [message] (err/log)


def format_arg(value: bool | int | float) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return format(value, ".7g")
    raise TypeError(f"unsupported argument type {type(value).__name__}: {value!r}")


def encode_request(tag: int, command: str, args: tuple = ()) -> bytes:
    if tag <= 0:
        raise ValueError("tag must be a positive integer")
    if not command or "/" in command:
        raise ValueError(f"invalid command name {command!r}")
    parts = [f"${tag}", command, *(format_arg(a) for a in args)]
    return ("/".join(parts) + "\n").encode("ascii")


def parse_line(line: str) -> Message:
    """Parses one received line (without its trailing newline)."""
    if not line.startswith("$"):
        raise ProtocolError(f"line does not start with '$': {line!r}")
    tag_str, _, rest = line[1:].partition("/")
    try:
        tag = int(tag_str)
    except ValueError:
        raise ProtocolError(f"invalid tag in line: {line!r}") from None

    kind, _, payload = rest.partition("/")
    if tag == 0:
        if kind != "log":
            raise ProtocolError(f"unexpected unsolicited message: {line!r}")
        return Message(0, "log", (payload,))
    if kind == "ok":
        fields = tuple(payload.split("/")) if payload else ()
        return Message(tag, "ok", fields)
    if kind == "err":
        return Message(tag, "err", (payload,))
    raise ProtocolError(f"unknown reply kind {kind!r} in line: {line!r}")
