#!/usr/bin/env python3
"""Entrypoint: connect both venues read-only for one game, log ticks + divergence signals.

Usage:
  python scripts/collect.py --config config/markets.yaml --minutes 180
  python scripts/collect.py --config config/markets.yaml --poly-only   # no Kalshi creds
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time

# make src/ importable without installing
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from sportalpha_arb.config import load_config, load_kalshi_creds, load_poly_creds  # noqa: E402
from sportalpha_arb.runner import Runner  # noqa: E402

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Tee:
    """Duplicate a text stream to several sinks (terminal + log file), so both the
    logging records AND the runner's per-tick print()s are persisted verbatim."""
    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        for s in self._streams:
            s.write(data)

    def flush(self):
        for s in self._streams:
            s.flush()


def _tee_to_logfile() -> str:
    """Point stdout+stderr at both the terminal and a fresh logs/ file. Returns the
    path. Anchored to the repo root so it lands in <repo>/logs regardless of CWD."""
    logdir = os.path.join(_REPO, "logs")
    os.makedirs(logdir, exist_ok=True)
    path = os.path.join(logdir, time.strftime("collect-%Y%m%d-%H%M%S.log"))
    logfile = open(path, "a", buffering=1)  # line-buffered -> tail -f is live
    sys.stdout = _Tee(sys.__stdout__, logfile)
    sys.stderr = _Tee(sys.__stderr__, logfile)
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True, help="path to markets YAML")
    ap.add_argument("--minutes", type=float, default=0,
                    help="run duration in minutes (0 = until Ctrl+C)")
    ap.add_argument("--poly-only", action="store_true", help="skip Kalshi (no creds needed)")
    ap.add_argument("--kalshi-only", action="store_true", help="skip Polymarket")
    ap.add_argument("--quiet", action="store_true", help="don't print each tick (hedge records still log)")
    args = ap.parse_args()

    logpath = _tee_to_logfile()   # persist all terminal output before anything prints
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,   # tee'd -> terminal + logfile
    )
    logging.getLogger("collect").info("logging to %s", logpath)

    config = load_config(args.config)
    kalshi_creds = load_kalshi_creds()
    poly_creds = load_poly_creds()
    if not config.pairs:
        print("no pairs in config; nothing to collect", file=sys.stderr)
        sys.exit(1)

    runner = Runner(
        config, kalshi_creds, poly_creds,
        kalshi_enabled=not args.poly_only,
        poly_enabled=not args.kalshi_only,
        print_updates=not args.quiet,
    )

    logging.getLogger("collect").info(
        "streaming %d pair(s) | kalshi=%s poly=%s | duration=%s",
        len(config.pairs),
        runner.kalshi_enabled, runner.poly_enabled,
        f"{args.minutes}min" if args.minutes else "until Ctrl+C")

    try:
        asyncio.run(runner.run(args.minutes * 60 if args.minutes else None))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
