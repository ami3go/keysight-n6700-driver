"""n6700ctl command-line utility."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from .driver import N6700


def _channels(text: str) -> list[int]:
    if text.lower() == "all":
        return [1, 2, 3, 4]
    return [int(item.strip()) for item in text.split(",") if item.strip()]


def _off_channels(text: str) -> str:
    """Refuse an unusable ``output-off`` list at parse time, before any connection."""
    try:
        channels = _channels(text)
    except ValueError:
        channels = []
    if not channels:
        raise argparse.ArgumentTypeError(f"expected 'all' or a list such as 1,2, got {text!r}")
    return text


def _targets_every_channel(args: argparse.Namespace) -> bool:
    if args.cmd == "output-off":
        return str(args.channels).lower() == "all"
    return bool(args.cmd == "shutdown-all")


def _open(args: argparse.Namespace) -> N6700:
    inst = N6700()
    # The driver's shutdown on disconnect switches off every channel, also when
    # connect() itself fails. Closing a CLI session must not change a channel
    # the user did not target, so decide this before the first I/O.
    inst.set_auto_shutdown_on_disconnect(_targets_every_channel(args))
    if args.sim:
        inst.connect(connection_type="simulated")
    elif args.ethernet is not None:
        inst.connect(args.ethernet, connection_type="ethernet", port=args.port)
    elif args.resource is not None:
        inst.connect(args.resource, connection_type="visa")
    else:
        raise SystemExit("--resource, --ethernet, or --sim is required")
    return inst


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="n6700ctl")
    parser.add_argument("--sim", action="store_true", help="Use built-in simulator")
    parser.add_argument("--resource", help="VISA resource string")
    parser.add_argument("--ethernet", metavar="HOST", help="Connect by raw SCPI TCP socket")
    parser.add_argument("--port", type=int, default=5025, help="SCPI TCP port (default: 5025)")
    parser.add_argument("--json", action="store_true", help="Output JSON where supported")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("idn")
    sub.add_parser("discover")
    measure = sub.add_parser("measure")
    measure.add_argument("--channels", default="all")
    off = sub.add_parser("output-off")
    off.add_argument("--channels", default="all", type=_off_channels)
    sub.add_parser("shutdown-all")
    sub.add_parser("errors")
    sub.add_parser("capabilities")
    args = parser.parse_args(argv)

    exit_code = 0
    with _open(args) as inst:
        if args.cmd == "idn":
            print(inst.idn())
        elif args.cmd == "discover":
            modules = inst.discover_modules()
            data = {channel: caps.__dict__ for channel, caps in modules.items()}
            print(json.dumps(data, indent=2) if args.json else data)
        elif args.cmd == "measure":
            channels = [channel for channel in _channels(args.channels) if channel in inst.channels]
            data = {channel: inst.channel(channel).measure().__dict__ for channel in channels}
            print(json.dumps(data, indent=2, default=str) if args.json else data)
        elif args.cmd == "output-off":
            # A named channel that is not installed is reported below, not skipped.
            channels = sorted(inst.channels) if _targets_every_channel(args) else _channels(args.channels)
            for channel in channels:
                try:
                    inst.set_channel_enabled([channel], False)
                except Exception as exc:  # CLI boundary: report each channel and keep going.
                    print(f"channel {channel}: {exc}", file=sys.stderr)
                    exit_code = 2
        elif args.cmd == "shutdown-all":
            result = inst.shutdown_all()
            print(result)
            exit_code = 0 if result.success else 2
            # Avoid executing the same shutdown a second time during context cleanup.
            inst.set_auto_shutdown_on_disconnect(False)
        elif args.cmd == "errors":
            print(inst.drain_errors())
        elif args.cmd == "capabilities":
            capabilities = inst.get_capability_model()
            print(json.dumps(capabilities, indent=2) if args.json else capabilities)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
