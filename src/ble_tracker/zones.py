"""Estimate zones from time-ordered gateway telemetry on stdin, one JSON packet per line."""

import argparse
import json
import sys

from .services.zones import estimates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zone", action="append", default=[], metavar="SITE/GATEWAY=ZONE")
    parser.add_argument("--window-seconds", type=int, default=5)
    parser.add_argument("--margin-db", type=int, default=4)
    parser.add_argument("--exit-rssi", type=int, default=-78)
    args = parser.parse_args()
    if args.window_seconds < 1 or args.margin_db < 1:
        parser.error("Window and margin must be positive")
    zones = {}
    for item in args.zone:
        key, _, name = item.partition("=")
        if "/" not in key or not name:
            parser.error("Expected SITE/GATEWAY=ZONE")
        zones[key] = name
    try:
        packets = (json.loads(line) for line in sys.stdin if line.strip())
        for result in estimates(packets, zones, args.window_seconds, args.margin_db, args.exit_rssi):
            print(json.dumps(result))
    except (ValueError, TypeError, KeyError, OverflowError, OSError) as exc:
        parser.error(f"Invalid or unordered telemetry ({type(exc).__name__})")


if __name__ == "__main__":
    main()
