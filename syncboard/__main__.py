"""Command line: what the board is doing, and turning it off.

    python -m syncboard status         what it is doing; changes nothing
    python -m syncboard off            turn it off, even if held
    python -m syncboard hold SECONDS   keep it on with no program connected
    python -m syncboard hold 0         end a hold
    python -m syncboard reset          reset its USB link (if it stopped answering)

Status, off and hold reset the USB link by themselves if the board does
not answer.

All take ``--port`` (default: found by USB id). If another program (or
this one) has the port open, they name it and exit with status 2 without
touching the board (even opening the port would end that program's
session): closing that program turns the board off, unless it set a hold.
"""

from __future__ import annotations

import argparse
import sys

from syncboard.board import SyncBoard
from syncboard.protocol import Hello, LinkError, PortBusy, SyncBoardError
import time

from syncboard.transport import (
    SyncBoardNotFound,
    Transport,
    _busy_message,
    _usb_serial_number,
    find_port,
    port_holders,
    reset_usb_device,
)

_TAKE_OVER, _OBSERVE = 0, 2


def _duration(ms: int) -> str:
    s = ms / 1000
    if s < 60:
        return f"{s:.1f} s"
    if s < 3600:
        return f"{int(s // 60)} min {int(s % 60)} s"
    return f"{int(s // 3600)} h {int(s % 3600 // 60):02d} min"


def _describe(hello: Hello, port: str) -> str:
    hold = f"{_duration(hello.hold_left_ms)} left" if hello.hold_left_ms else "none"
    last_off = "never since boot"
    if hello.off_count:
        last_off = (f"{hello.last_off.describe()}, {_duration(hello.last_off_age_ms)} ago "
                    f"({hello.off_count} times since boot)")
    return "\n".join([
        f"SyncBoard {hello.version} on {port}, up {_duration(hello.uptime_ms)}",
        f"  enabled:  {'yes' if hello.enabled else 'no'}",
        f"  lease:    {_duration(hello.lease_ms)}",
        f"  hold:     {hold}",
        f"  last off: {last_off}",
        f"  dropped:  {hello.tx_dropped} output lines with no reader, "
        f"{hello.rx_discarded} partial requests, {hello.rx_replayed} replays",
    ])


def _run(args: argparse.Namespace) -> int:
    port = args.port or find_port()
    holders = port_holders(port)  # this process too: a live SyncBoard here
    if holders:
        raise PortBusy(_busy_message(port, holders), holders)
    if args.command == "reset":
        serial_number = _usb_serial_number(port)
        reset_usb_device(port)
        transport = _open_again(serial_number)
        print("reset the USB link; the board now:")
    else:
        transport = Transport(port)
    with transport as t:
        if args.command in ("status", "reset"):
            print(_describe(t.handshake(mode=_OBSERVE, usb_reset=args.command == "status"),
                            t.port))
        elif args.command == "off":
            before = t.handshake(mode=_OBSERVE)
            t.handshake(mode=_TAKE_OVER)  # turns it off unless already off
            t.request("disable", timeout=SyncBoard.ENABLE_TIMEOUT_S)  # also ends a hold
            print(_describe(before, t.port))
            print("now off" + (" (it was on)" if before.enabled else ""))
        elif args.seconds == 0:
            enabled = t.handshake(mode=_OBSERVE).enabled
            t.request("hold", 0)
            print("hold released" + (": the board turns off now" if enabled else ""))
        else:
            if args.seconds > SyncBoard.HOLD_WARN_S:
                print(f"warning: holding the board on for {_duration(args.seconds * 1000)} "
                      f"with no program connected: is this really wanted?", file=sys.stderr)
            # Observe, not adopt: adopting would end any hold already set.
            enabled = t.handshake(mode=_OBSERVE).enabled
            left = int(t.request("hold", round(args.seconds * 1000))[0])
            if enabled:
                print(f"held for {_duration(left)}: the board stays on with no program "
                      f"connected. 'python -m syncboard off' ends the hold.")
            else:
                print(f"held for {_duration(left)}: the board is off, but until then may be "
                      f"enabled without staying connected (e.g. printf '$1/enable\\n' > "
                      f"{t.port}). A SyncBoard.connect() ends the hold, unless "
                      f"recover='observe'.")
    return 0


def _open_again(serial_number: str | None, timeout_s: float = 5.0) -> Transport:
    """Opens the port after a USB reset: it may come back under a new name,
    and only once udev has set its permissions."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            return Transport(find_port(serial_number=serial_number))
        except (SyncBoardNotFound, LinkError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m syncboard",
                                     description="Check or turn off the SyncBoard.")
    parser.add_argument("--port", help="serial port (default: found by USB id)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show what the board is doing; changes nothing")
    commands.add_parser("off", help="turn the board off, even if held")
    hold = commands.add_parser("hold", help="keep the board on with no program connected")
    hold.add_argument("seconds", type=float, help="how long (1 s .. 12 h; 0 ends a hold)")
    commands.add_parser("reset", help="reset the board's USB link, if it stopped answering "
                                      "(the board turns off unless held)")
    args = parser.parse_args(argv)
    if args.command == "hold" and not (args.seconds == 0 or
                                       1 <= args.seconds <= SyncBoard.MAX_HOLD_S):
        parser.error("a hold lasts 1 s .. 12 h (43200 s); 0 ends one")
    try:
        return _run(args)
    except PortBusy as e:
        print(f"error: {e}", file=sys.stderr)
        print("Closing that program turns the board off, unless it set a hold.",
              file=sys.stderr)
        return 2
    except SyncBoardError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
