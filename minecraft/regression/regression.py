#!/usr/bin/env python3
"""Run named seam regression tests against a live pair.

    python minecraft/regression/regression.py
    python minecraft/regression/regression.py hotbar --west <tailscale-host> --east <tailscale-host> --player SeamWest1126
    python minecraft/regression/regression.py all --west ... --east ... --player ...

No arguments lists the tests. `all` runs every test and stops at the first failure. Hosts come from the flags or from
SEAM_WEST, SEAM_EAST and SEAM_PLAYER. A test is a module beside this file with a run(session) function.
"""

import argparse
import importlib.util
import os
import re
import sys
from pathlib import Path

from session import Failure, Session, redact

ADDRESS = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
HERE = Path(__file__).resolve().parent


def tests():
    found = {}
    for path in sorted(HERE.glob("*.py")):
        if path.name in {"regression.py", "session.py"}:
            continue
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if hasattr(module, "run"):
            found[path.stem] = module.run
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run one seam regression test, or list them.")
    parser.add_argument("test", nargs="?", help="a test name, or all")
    parser.add_argument("--west", default=os.environ.get("SEAM_WEST", ""))
    parser.add_argument("--east", default=os.environ.get("SEAM_EAST", ""))
    parser.add_argument("--player", default=os.environ.get("SEAM_PLAYER", ""))
    args = parser.parse_args(argv)
    suite = tests()
    if not args.test:
        for name in suite:
            print(name)
        return 0
    names = list(suite) if args.test == "all" else [args.test]
    unknown = [name for name in names if name not in suite]
    if unknown:
        print(f"unknown test: {unknown[0]}", file=sys.stderr)
        return 2
    if not args.west or not args.east:
        print("name the pair with --west and --east, or SEAM_WEST and SEAM_EAST", file=sys.stderr)
        return 2
    if ADDRESS.search(args.west) or ADDRESS.search(args.east):
        print("pass tailscale host names, not addresses", file=sys.stderr)
        return 2
    if not args.player.lower().startswith("seam"):
        print("use an existing Seam test player (--player or SEAM_PLAYER)", file=sys.stderr)
        return 2
    print(f"pair west={args.west} east={args.east} player={args.player}", flush=True)
    try:
        session = Session(args.west, args.east, args.player)
    except Failure as error:
        print(f"fail: {redact(str(error))}", file=sys.stderr)
        return 1
    for name in names:
        print(f"run {name}", flush=True)
        try:
            suite[name](session)
        except Failure as error:
            print(f"fail {name}: {redact(str(error))}", flush=True)
            return 1
        print(f"pass {name}", flush=True)
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    sys.exit(main())
