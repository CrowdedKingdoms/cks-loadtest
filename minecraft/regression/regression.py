#!/usr/bin/env python3

import argparse
import concurrent.futures
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "mesh"))
from scenario import Reach, isolate_steps, ssh

ADDRESS = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
SIM = re.compile(r"test-va-mc-sim-\d+")
PLAYER = re.compile(r"Seam[A-Za-z0-9_]{1,12}")
LOG = "/opt/crowdycraft/world/logs/latest.log"
STEPS = "/opt/crowdycraft/world/steps.txt"
PORT = 25565
STAND_X = -10
STAND_Z = -10
CROSS_X = 8
NEAR = 2
_POS = re.compile(
    r"has the following entity data:\s*\[(-?\d+(?:\.\d+)?)d?,\s*(-?\d+(?:\.\d+)?)d?,\s*(-?\d+(?:\.\d+)?)d?\]"
)
_CLOCK = re.compile(r"^\[(\d\d:\d\d:\d\d)\]")


class Failure(Exception):
    pass


def redact(text):
    return ADDRESS.sub("[address]", text)


class SudoReach(Reach):

    def append(self, server, text):
        ssh(server, f"sudo tee -a {self.remote_steps()} >/dev/null", input=text)

    def blank_steps(self, server, count):
        steps = self.remote_steps()
        done = ssh(server, f"[ \"$(wc -l < {steps})\" = \"{count}\" ] && yes '' | head -n {count} | sudo tee {steps}.blank >/dev/null"
                           f" && sudo chown --reference={steps} {steps}.blank && sudo chmod --reference={steps} {steps}.blank"
                           f" && sudo mv {steps}.blank {steps} && echo blanked || echo changed")
        return "blanked" in done


class Server:

    Failure = Failure

    def __init__(self, host):
        self.host = host
        self.record = {"id": host, "ssh": host}
        self.reach = SudoReach(HERE, {}, log=LOG, steps=STEPS)
        self.offset = self._call(lambda: self.reach.log_size(self.record))
        self.pending = ""
        self.lines = []
        self.mark = 0

    def _call(self, call):
        try:
            return call()
        except RuntimeError as error:
            raise Failure(redact(str(error))) from error
        except subprocess.TimeoutExpired as error:
            raise Failure(f"tailscale ssh to {self.host} timed out") from error

    def isolate(self):
        problem = isolate_steps(self.reach, [self.record])
        if problem:
            raise Failure(redact(problem))

    def pull(self):
        chunk = self._call(lambda: self.reach.log_from(self.record, self.offset, 2_000_000))
        if not chunk:
            return
        self.offset += len(chunk)
        # The log has NUL runs in it. They are not text.
        self.pending += chunk.decode(errors="replace").replace("\x00", "")
        parts = self.pending.split("\n")
        self.pending = parts.pop()
        self.lines.extend(parts)

    def evidence(self):
        interesting = [line for line in self.lines if "Server script" in line or "Headless client" in line or "System chat:" in line
                       or "Crowded Kingdoms cluster:" in line or "Spawn ride:" in line]
        chosen = interesting[-15:] or self.lines[-15:]
        if not chosen:
            return ""
        return f"\n{self.host}:\n" + "\n".join(redact(line) for line in chosen)

    def step(self, line):
        self._call(lambda: self.reach.append(self.record, line + "\n"))
        ack = self.wait(
            lambda text: f"Server script: {line}" in text and not text.rstrip().endswith("failed"),
            40,
            f"{self.host} did not run: {line}",
        )
        if " failed" in ack:
            raise Failure(f"failed on {self.host}: {line}{self.evidence()}")
        deadline = time.time() + 2
        while time.time() < deadline:
            self.pull()
            for text in self.lines[self.mark:]:
                if f"Server script: {line}" in text and text.rstrip().endswith("failed"):
                    raise Failure(f"failed on {self.host}: {line}{self.evidence()}")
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
        raise Failure(description + self.evidence())

    def chat(self, command, goods, bads, description):
        start = len(self.lines)
        self.step(command)
        deadline = time.time() + 20
        while time.time() < deadline:
            self.pull()
            for text in self.lines[start:]:
                if "System chat:" not in text:
                    continue
                for bad in bads:
                    if bad in text:
                        raise Failure(f"{description} on {self.host}: {redact(text)}")
                for good in goods:
                    if good in text:
                        return text
            time.sleep(0.4)
        raise Failure(f"{description} on {self.host}: no answer" + self.evidence())


class Mesh:

    Failure = Failure

    def __init__(self, proxy, sims, player, until="C"):
        self.player = player
        self.until = until
        self.proxy = Server(proxy)
        self.sims = dict(zip(sims, self._each(Server, sims)))
        self.owner = None
        self.connected = False

    def _each(self, act, items):
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(items))) as pool:
            return list(pool.map(act, items))

    def join(self):
        name = self.player
        self.proxy.isolate()
        self._each(Server.isolate, list(self.sims.values()))
        self.proxy.step(f"quit {name}")
        self.proxy.step(f"age {name} 1990-04")
        self.connected = True
        self.proxy.step(f"client {name} {PORT}")
        self.proxy.wait(lambda text: f"Headless client {name}: playing on " in text, 60, f"{name} did not finish logging in")
        self._await_ready_to_tp()
        self._broadcast_tp()
        deadline = time.time() + 60
        while not self.locate():
            if time.time() >= deadline:
                raise Failure(f"no sim logged `{name} plays on` after the login")
            time.sleep(0.4)
        y = self._stand_after_tp()
        time.sleep(1)
        self.locate()
        x, y, z = self.pos()
        if abs(x - STAND_X) > NEAR or abs(z - STAND_Z) > NEAR:
            raise Failure(f"{name} is at x={x} z={z} after the stand, not at the stand {STAND_X} {STAND_Z}")
        return int(round(y))

    def locate(self):
        self._each(Server.pull, list(self.sims.values()))
        want = f"Crowded Kingdoms cluster: {self.player} plays on "
        newest = []
        for sim in self.sims.values():
            said = [text for text in sim.lines if want in text]
            if said:
                clock = _CLOCK.match(said[-1])
                newest.append((clock.group(1) if clock else "", sim, said[-1]))
        if not newest:
            return False
        newest.sort(key=lambda row: row[0])
        clock, sim, text = newest[-1]
        if len(newest) > 1 and newest[-2][0] == clock:
            raise Failure(f"{self.player} plays on {newest[-2][1].host} and {sim.host} in the same second: {redact(text)}")
        if sim is not self.owner:
            print(f"owner: {sim.host}: {redact(text)}", flush=True)
        self.owner = sim
        return True

    def _login_y(self):
        self.proxy.pull()
        last = None
        prefix = f"Headless client {self.player}: at "
        for text in self.proxy.lines:
            if prefix in text:
                last = text
        if last is None:
            return None
        parts = last.split(prefix, 1)[1].split()
        if len(parts) < 2:
            return None
        return float(parts[1])

    def _await_ready_to_tp(self):
        name = self.player
        deadline = time.time() + 20
        ground_until = time.time() + 1
        while time.time() < deadline:
            y = self._login_y()
            self._each(Server.pull, list(self.sims.values()))
            boarded = any(
                f"Spawn ride: {name} boarded" in text
                for sim in self.sims.values()
                for text in sim.lines
            )
            spawn = any(
                f"Spawn ride: {name} waits for the glass" in text
                or f"Spawn ride: {name} goes to " in text
                or f"Spawn ride: {name}'s death waits for the glass" in text
                for sim in self.sims.values()
                for text in sim.lines
            )
            if boarded or (y is not None and y >= 200):
                return
            if not spawn and y is not None and y < 200 and time.time() >= ground_until:
                return
            time.sleep(0.2)
        raise Failure(f"{name} was not ready to leave the spawn glass")

    def _broadcast_tp(self):
        # Vanilla kicks a player who stays in the air for 80 ticks when flying is off.
        line = f"tp {self.player} {STAND_X} {STAND_Z}\n"
        def send(sim):
            sim._call(lambda: sim.reach.append(sim.record, line))
        self._each(send, list(self.sims.values()))

    def on_owner(self, act, absent):
        absents = (absent,) if isinstance(absent, str) else absent
        try:
            return act(self.owner)
        except Failure as error:
            hit = next((phrase for phrase in absents if phrase in str(error)), None)
            if hit is None:
                raise
            print(f"{hit} on {self.owner.host}; finding {self.player}'s sim again", flush=True)
        self.locate()
        return act(self.owner)

    def pos(self):
        return self.on_owner(self._pos, ("No entity was found", "No player was found"))

    def _pos(self, owner):
        name = self.player
        text = owner.chat(f"console data get entity {name} Pos", (f"{name} has the following entity data:",),
                          ("No entity was found", "No player was found"), f"{name}'s position")
        match = _POS.search(text)
        if not match:
            raise Failure(f"could not read a position from: {redact(text)}")
        print(f"position on {owner.host}: {redact(text)}", flush=True)
        return tuple(float(match.group(i)) for i in range(1, 4))

    def _stand_after_tp(self):
        name = self.player
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                x, y, z = self.pos()
            except Failure:
                time.sleep(0.4)
                self.locate()
                continue
            if abs(x - STAND_X) <= NEAR and abs(z - STAND_Z) <= NEAR:
                print(f"stand on {self.owner.host} at {x} {y} {z}", flush=True)
                return int(round(y))
            time.sleep(0.4)
            self.locate()
        raise Failure(f"{name} did not reach the stand {STAND_X} {STAND_Z}")

    def cross(self):
        self._walk(CROSS_X)

    def back(self):
        self._walk(STAND_X)

    def _walk(self, x):
        name = self.player
        owner = self.owner
        owner.step(f"walkto {name} {x} {STAND_Z}")
        reached = owner.wait(lambda text: f"Server script: {name} reached {x} {STAND_Z}" in text, 60,
                             f"{name} did not reach {x} {STAND_Z} on {owner.host}")
        print(f"walk on {owner.host}: {redact(reached)}", flush=True)
        self.locate()

    def leave(self):
        if not self.connected:
            return
        try:
            self.proxy.step(f"quit {self.player}")
        except Exception as error:
            print(f"could not quit {self.player}: {redact(str(error))}", file=sys.stderr)


def live_sims():
    status = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True, check=True, timeout=30).stdout)
    names = [peer.get("DNSName", "").split(".")[0] for peer in status.get("Peer", {}).values() if peer.get("Online")]
    return sorted((name for name in names if SIM.fullmatch(name)), key=lambda name: int(name.rsplit("-", 1)[1]))


def tests():
    found = {}
    for path in sorted(HERE.glob("*.py")):
        if path.name == "regression.py":
            continue
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if hasattr(module, "run"):
            found[path.stem] = module
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run one seam regression test on the mesh, or list them.")
    parser.add_argument("test", nargs="?", help="a test name, or all")
    parser.add_argument("--proxy", default=os.environ.get("SEAM_PROXY", "test-va-mc-proxy-1"),
                        help="the proxy's Tailscale name (or SEAM_PROXY)")
    parser.add_argument("--sims", default=os.environ.get("SEAM_SIMS", ""),
                        help="comma-separated sim Tailscale names (or SEAM_SIMS). Default: every online test-va-mc-sim-N")
    parser.add_argument("--player", default=os.environ.get("SEAM_PLAYER", ""),
                        help="Seam test player (or SEAM_PLAYER). Default: hotbar SeamWest1126, blocks SeamBlock1207, ride a new name")
    parser.add_argument("--until", default="C", type=str.upper, choices=["A", "B", "C"],
                        help="hotbar only: A fills every index, B replaces hotbar.3, C walks across. Default C.")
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
    sims = [sim.strip() for sim in args.sims.split(",") if sim.strip()] or live_sims()
    if not sims:
        print("no sims: pass --sims, or bring test-va-mc-sim-N online", file=sys.stderr)
        return 2
    if any(ADDRESS.search(host) for host in [args.proxy, *sims]):
        print("pass tailscale host names, not addresses", file=sys.stderr)
        return 2
    for name in names:
        player = args.player or suite[name].PLAYER
        if PLAYER.fullmatch(player) is None:
            print("use a Seam test player (--player or SEAM_PLAYER)", file=sys.stderr)
            return 2
        print(f"run {name}: proxy={args.proxy} sims={','.join(sims)} player={player}", flush=True)
        try:
            suite[name].run(Mesh(args.proxy, sims, player, args.until))
        except Failure as error:
            print(f"fail {name}: {redact(str(error))}", flush=True)
            return 1
        print(f"pass {name}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
