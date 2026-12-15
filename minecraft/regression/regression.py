#!/usr/bin/env python3
"""Run named seam regression tests against a live pair.

    python minecraft/regression/regression.py
    python minecraft/regression/regression.py hotbar --west <tailscale-host> --east <tailscale-host> --player SeamWest1126
    python minecraft/regression/regression.py hotbar --until A --west ... --east ... --player ...
    python minecraft/regression/regression.py move --west <tailscale-host> --east <tailscale-host> --player SeamMove1207
    python minecraft/regression/regression.py blocks --west <tailscale-host> --east <tailscale-host> --player SeamBlock1207
    python minecraft/regression/regression.py ride --west <tailscale-host> --east <tailscale-host> --player SeamRide1207
    python minecraft/regression/regression.py all --west ... --east ... --player ...

No arguments lists the tests. `all` runs every test and stops at the first failure. Hosts come from the flags or from
SEAM_WEST, SEAM_EAST and SEAM_PLAYER. `move` with no player uses SeamMove1207. `blocks` with no player uses
SeamBlock1207. `ride` with no player uses a new Seam name from ride.fresh_player. A test is a module beside this file with a run(session) function.

The driver is scenario.py's ssh and Reach. The hotbar command passes the pair's own log and script file into
Reach. Mesh callers still use /opt/mc-mesh/server.log and /opt/mc-mesh/steps.txt. This command does not open a
Tailscale session of its own.
"""

import argparse
import importlib.util
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "mesh"))
from scenario import Reach

ADDRESS = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# West of the live pair, unit mc-p4. The process cwd is /opt/mc/p4, it logs to logs/latest.log there, and
# -Dcrowdedkingdoms.server.scriptFile names steps.txt beside that cwd.
PAIR_LOG = "/opt/mc/p4/logs/latest.log"
PAIR_STEPS = "/opt/mc/p4/steps.txt"


class Failure(Exception):
    """A step failed. The run stops."""


def redact(text):
    return ADDRESS.sub("[address]", text)


class Pair:
    """One live pair. Steps go to the west server through Reach.append; the log comes back through that same Reach.

    The headless client follows a transfer packet itself, so the steps and the log stay on the west server. The east
    host is the other half of the pair the command was given. Both files are the ones that west process already uses.
    """

    def __init__(self, west, east, player):
        self.player = player
        self.Failure = Failure
        self.west = {"id": "west", "ssh": west}
        self.east = {"id": "east", "ssh": east}
        self.reach = Reach(HERE, {}, log=PAIR_LOG, steps=PAIR_STEPS)
        self.offset = self._log_size()
        self.pending = ""
        self.lines = []
        self.mark = 0

    def _reach(self, call):
        try:
            return call()
        except RuntimeError as error:
            raise Failure(redact(str(error))) from error
        except subprocess.TimeoutExpired as error:
            raise Failure("tailscale ssh to the west server timed out") from error

    def _log_size(self):
        return self._reach(lambda: self.reach.log_size(self.west))

    def pull(self):
        chunk = self._reach(lambda: self.reach.log_from(self.west, self.offset, 2_000_000))
        if not chunk:
            return
        self.offset += len(chunk)
        self.pending += chunk.decode(errors="replace")
        parts = self.pending.split("\n")
        self.pending = parts.pop()
        self.lines.extend(parts)

    def _evidence(self):
        interesting = [line for line in self.lines if "Server script" in line or "Headless client" in line or "unknown step" in line
                       or "System chat:" in line or "crossed into" in line]
        chosen = interesting[-15:] or self.lines[-15:]
        if not chosen:
            return ""
        return "\n" + "\n".join(redact(line) for line in chosen)

    def step(self, line):
        """Append one step. Raise if the server reports that step failed. Do not send another after that."""
        try:
            self.reach.append(self.west, line + "\n")
        except RuntimeError as error:
            raise Failure(redact(str(error))) from error
        except subprocess.TimeoutExpired as error:
            raise Failure("tailscale ssh to the west server timed out") from error
        ack = self.wait(
            lambda text: f"Server script: {line}" in text and not text.rstrip().endswith("failed"),
            40,
            f"the server did not run: {line}",
        )
        if " failed" in ack:
            raise Failure(f"failed: {line}{self._evidence()}")
        deadline = time.time() + 2
        while time.time() < deadline:
            self.pull()
            for text in self.lines[self.mark:]:
                if f"Server script: {line}" in text and text.rstrip().endswith("failed"):
                    raise Failure(f"failed: {line}{self._evidence()}")
            time.sleep(0.2)

    def wait(self, predicate, timeout, description):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.pull()
            while self.mark < len(self.lines):
                text = self.lines[self.mark]
                self.mark += 1
                if predicate(text):
                    return text
            time.sleep(0.4)
        raise Failure(description + self._evidence())


def chosen_player(test, player):
    """The name a run was given. `move` and `blocks` with none use their own Seam player. `ride` with none uses a new one. The caller still checks the shape."""
    if player:
        return player
    if test == "move":
        return "SeamMove1207"
    if test == "blocks":
        return "SeamBlock1207"
    if test == "ride":
        spec = importlib.util.spec_from_file_location("seam_ride_player", HERE / "ride.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.fresh_player()
    return ""


def tests():
    found = {}
    for path in sorted(HERE.glob("*.py")):
        if path.name == "regression.py":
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
    parser.add_argument("--player", default=os.environ.get("SEAM_PLAYER", ""),
                        help="existing Seam player (or SEAM_PLAYER). move defaults to SeamMove1207; blocks defaults to SeamBlock1207; ride with none uses a new Seam name")
    parser.add_argument("--until", default="C", type=str.upper, choices=["A", "B", "C"],
                        help="hotbar only: A fills every index, B replaces hotbar.3, C crosses. Default C.")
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
    args.player = chosen_player(args.test, args.player)
    if not args.west or not args.east:
        print("name the pair with --west and --east, or SEAM_WEST and SEAM_EAST", file=sys.stderr)
        return 2
    if ADDRESS.search(args.west) or ADDRESS.search(args.east):
        print("pass tailscale host names, not addresses", file=sys.stderr)
        return 2
    if re.fullmatch(r"Seam[A-Za-z0-9_]{1,12}", args.player) is None:
        print("use an existing Seam test player (--player or SEAM_PLAYER)", file=sys.stderr)
        return 2
    print(f"pair west={args.west} east={args.east} player={args.player}", flush=True)
    try:
        session = Pair(args.west, args.east, args.player)
        session.until = args.until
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
    sys.exit(main())
