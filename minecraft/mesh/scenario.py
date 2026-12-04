#!/usr/bin/env python3
"""Plays one of the server mod's two-server scenarios on a pair of a running mesh's servers, under whatever load the
mesh carries.

A scenario is the mod's tools/cluster-tests/<name>.west and .east: script steps for the server west of a line and the
one east of it, written for a line at block x = 2000. A mesh planned with a line there (mesh.py plan, a cell edge at
chunk 125) has such a pair in every row; the pair to use is the one whose chunks hold the scenario's stage (its z).

    scenario.py --run <mesh run> --tests <mod>/tools/cluster-tests --scenario blocks --west s0204 --east s0205
    scenario.py ... --scenario handoff --west west --east east --client-script <mod>/tools/vanilla-client.sh
    scenario.py --pair pair.json --tests <mod>/tools/cluster-tests --scenario handoff --west test-mc-p5-4 --east test-mc-p5-5 --names Tester1=A,Tester2=B --no-home --client-script ...
    scenario.py --run <mesh run> --tests <tests> --scenario crossing-two --west s0000 --east s0001 --crossing --names Tester1=A,Tester2=B --no-home --client-script ...
    scenario.py --run <mesh run> --tests <tests> --scenario crossing-four --west s0000 --east s0001 --south s0101 --north s0100 --crossing --names Tester2=B --no-home

What it does: clears what an earlier run left in the pair's step files (below), puts the test players the scenario
names on the west server (see home), then appends each side's steps to that server's step file (the servers read it
as it grows), then follows both logs. The steps' notes drive it as they drive the mod's own runner: "note client
<port> [user]" starts a game client here that joins the west server (port 25599) or the east one (25600), "note expect
<user> <seconds> <text>" wants that text in the client's log in time, "note done" ends a side. Shots and bursts are
skipped (no screen is assumed). A scenario that starts or stops a server, or asks for the admin tool, is refused
before anything is sent: a mesh under load is not restarted for a test. With --pair, a scenario whose .args set
identity=fake is refused too.

--pair is one rebuilt pair, not a mesh. The json names dir, log and steps, and each server's id, ssh, host and port.
The client joins host on that port. The 25599 in a step only chooses the west side. ssh is the Tailscale name; host
stays the game address. Do not commit the json: it holds addresses.
A player the walker side expects online, and who has no client step of their own, is started on that side by
`client <name> <port>` before its ?on. The name is the one --names wrote, whatever it is. The port is the one that
server accepts. A note client's 25599 or 25600 is left as written.
The seam pair is on Tailscale, so --pair connects with Tailscale SSH to that ssh name, the same way a mesh --run does.
A local mesh (mesh.py's, on this machine) is reached through its run folder.

--crossing is a mesh --run, not --pair. It inserts the headless walker the same way and holds each
`note await` until some side has logged that `note phase`. Two servers are west and east. With --south
and --north as well, one walker loops west, east, south, north and back to west. On a 2x2 those cells
are s0000, s0001, s0101 and s0100. s0100 is the southwest cell; its file is named north because the
loop crosses it on the way back to the start.

Between runs: a server remembers how many lines of its step file it has read and plays whatever comes after, and it
reads the file from the top when it starts. So before a run each server of the pair is sent `abort` (it drops every
step it has not played) and, once its log says so, its step file is written again as that many empty lines: nothing
an earlier run left can play, now or after a restart, and the server's count still fits the file. --no-isolate
leaves the file as it is.

A scenario that starts a game client ("note client") has its steps held from that note on, on both sides, until the
server's log says the client's player logged in: a cross, and the other side's wait for it, would otherwise start
while the game is still opening. --no-hold sends everything at once, as before.

On a pair, the viewer logs `note phase <name>` only after the steps before it have passed, including the seenmark
that closes that sample. `note await <name>` on the walker is not sent to the server. The steps after it stay
unsent until the other side has logged that phase, so the walker cannot enter the next range while the sample of
the stand they are on is still open.

A wait a server's script gave up on ("not met after") is a miss; the scenario passes with none, both sides done.
With --strict a step that failed ("Server script: ... failed"), a step the server does not know ("unknown step") and
a forceload whose chunks did not load also make it a fail. Prints one JSON line and exits 0 on a pass, 1 on a fail.

"""
import argparse
import concurrent.futures
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

REMOTE_DIR = "/opt/mc-mesh"
REMOTE_LOG = "/opt/mc-mesh/server.log"
REMOTE_STEPS = "/opt/mc-mesh/steps.txt"
UNSUPPORTED = ("start", "stop", "append", "admin")
PAIR = False
# What --strict counts besides a wait that ran out.
FAILED = re.compile(r"Server script: .* failed$|Server script: unknown step|Server script: .*: its chunks not loaded after")


def ssh(server, command, timeout=60, input=None, binary=False):
    """Tailscale SSH as ubuntu to the record's ssh name: the reply's text (its bytes with binary), or raises
    with what the far side said. A mesh --run and a seam --pair both use it. The game client still joins host."""
    argv = ["tailscale", "ssh", f"ubuntu@{server['ssh']}", command]
    result = subprocess.run(argv, capture_output=True, timeout=timeout, input=input.encode() if isinstance(input, str) else input)
    if result.returncode != 0:
        said = (result.stderr.strip()[-300:] or result.stdout.strip()[-300:]).decode(errors="replace")
        raise RuntimeError(f"{server['id']}: {said}")
    return result.stdout if binary else result.stdout.decode(errors="replace")


class Reach:
    """A mesh's servers' logs and step files: files under the run folder for a local mesh, Tailscale SSH otherwise."""

    def __init__(self, run, mesh):
        self.run = Path(run)
        self.local = bool(mesh.get("local"))

    def folder(self, server):
        return self.run / "local" / server["id"]

    def remote_log(self):
        """The server log a remote mesh reads, or the path a seam --pair named."""
        return REMOTE_LOG if PAIR else f"{REMOTE_DIR}/server.log"

    def remote_steps(self):
        """The step file a remote mesh appends, or the path a seam --pair named."""
        return REMOTE_STEPS if PAIR else f"{REMOTE_DIR}/steps.txt"

    def log_size(self, server):
        if self.local:
            path = self.folder(server) / "server.log"
            return path.stat().st_size if path.exists() else 0
        return int(ssh(server, f"stat -c %s {self.remote_log()}").strip())

    def log_from(self, server, offset, limit=4_000_000):
        """The log's bytes from that offset on, at most `limit` of them."""
        if self.local:
            path = self.folder(server) / "server.log"
            if not path.exists():
                return b""
            with open(path, "rb") as file:
                file.seek(offset)
                return file.read(limit)
        return ssh(server, f"tail -c +{offset + 1} {self.remote_log()} | head -c {limit}", binary=True)

    def first_match(self, server, offset, pattern):
        """The first line of the log past that offset that matches (an extended regular expression), or ""."""
        if self.local:
            regex = re.compile(pattern)
            for line in self.log_from(server, offset, 64_000_000).decode(errors="replace").splitlines():
                if regex.search(line):
                    return line
            return ""
        text = ssh(server, f"tail -c +{offset + 1} {self.remote_log()} | grep -a -E '{pattern}' | head -3")
        return text.strip().splitlines()[0] if text.strip() else ""

    def append(self, server, text):
        if self.local:
            with open(self.folder(server) / "steps.txt", "a") as file:
                file.write(text)
            return
        ssh(server, f"cat >> {self.remote_steps()}", input=text)

    def step_lines(self, server):
        if self.local:
            return (self.folder(server) / "steps.txt").read_bytes().count(b"\n")
        return int(ssh(server, f"wc -l < {self.remote_steps()}").strip())

    def blank_steps(self, server, count):
        """Writes the step file again as `count` empty lines, if it still has `count` lines. Whether it did."""
        if self.local:
            path = self.folder(server) / "steps.txt"
            if path.read_bytes().count(b"\n") != count:
                return False
            scratch = path.with_name("steps.txt.blank")
            scratch.write_text("\n" * count)
            os.replace(scratch, path)
            return True
        steps = self.remote_steps()
        slash = steps.rfind("/")
        parent, name = (steps[:slash], steps[slash + 1:]) if slash >= 0 else (".", steps)
        done = ssh(server, f"cd {parent} && [ \"$(wc -l < {name})\" = \"{count}\" ] && {{ yes '' | head -n {count} > {name}.blank; "
                           f"mv {name}.blank {name}; echo blanked; }} || echo changed")
        return "blanked" in done


def steps_of(path, token):
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line.replace("$RUN", token))
    return out


TRIPLES = {"console fill", "console setblock", "?state", "watch", "useitem", "?contains", "?!contains", "contents", "use", "rightclick",
           "?respawnat", "?position", "console summon", "console setworldspawn", "face", "console clone", "?bees", "?!bees"}
PAIRS = {"tp", "console forceload", "?land", "?near", "walkto", "?none", "spawn", "toss", "place", "break", "bot", "?home", "?back"}
NUMBER = re.compile(r"^-?\d+(\.\d+)?$")
# Every scenario's and stage's x is between these: the line they are written for is at 2000.
X_FROM, X_TO = 1880, 2300
REFERENCE_LINE_X = 2000


def kind_of(words):
    return words[0] if words[0] != "console" else " ".join(words[:2])


def coordinate_groups(words):
    """Where a step names places: the word spans (first, last) of each x y z or x z, and whether it has an x that is
    neither. Steps are told apart by their first words (which name x y z, which x z); an x is a number between 1880
    and 2300, where every scenario's stage is."""
    kind = kind_of(words)
    step = 3 if kind in TRIPLES else 2 if kind in PAIRS else 0
    spans = []
    i = 0
    seen = False
    while i < len(words):
        if NUMBER.match(words[i]) and X_FROM <= float(words[i]) <= X_TO:
            seen = True
            at = i + step - 1
            if step and at < len(words) and all(NUMBER.match(w) for w in words[i:at + 1]):
                spans.append((i, at))
                i = at + 1
                continue
        i += 1
    return spans, seen and not step


# What a direction, an axis or a side becomes when x and z change places (see `shift`'s `turned`).
TURNED = {"east": "south", "south": "east", "west": "north", "north": "west", "x": "z", "z": "x"}
# Block states that name a direction this does not turn: a step with one is listed, not guessed at.
NOT_TURNED = re.compile(r"\b(rotation|shape|hinge)=")


def turn_words(line):
    """A step's directions with x and z changed places: `facing=east` is `facing=south`, `axis=x` is `axis=z`, a side
    named as a state (`east=side`) is the side it becomes, and a selector's `x=`, `z=`, `dx=`, `dz=` trade names."""
    line = re.sub(r"\bfacing=(east|south|west|north)\b", lambda m: "facing=" + TURNED[m.group(1)], line)
    line = re.sub(r"\baxis=([xz])\b", lambda m: "axis=" + TURNED[m.group(1)], line)
    line = re.sub(r"\b(east|south|west|north)=", lambda m: TURNED[m.group(1)] + "=", line)
    return re.sub(r"\b(d?)([xz])=", lambda m: m.group(1) + TURNED[m.group(2)] + "=", line)


def shift(line, dx, dz, unshifted, turned=False, dy=0):
    """A step with every x moved by dx blocks and every z by dz: a stage written for the line at x = 2000 played at
    another line (dx) and in another row of the mesh (dz). A step with an x that is not part of a known x y z or x z
    is left as it is and listed. `dy` moves every y of an x y z too: a stage written for a floor at one height laid
    at the height the ground has where it is laid.

    `turned` lays the stage across a line that runs east-west (between a server and the one south of it): after the
    move, x and z change places in every place the step names, and so do the directions its blocks face. That is
    the stage seen in a mirror along the diagonal, which a circuit of dust, torches, repeaters, pistons and lamps
    does not mind; dx is then how far the line's z is from 2000 and dz how far along the line the stage sits. A
    step with a block state this does not know how to turn (a rail's shape, a sign's rotation) is listed."""
    def moved(text, by):
        value = float(text) + by
        return str(int(value)) if "." not in text else f"{value:.1f}"

    if dz:
        line = re.sub(r"\bz=(-?\d+(?:\.\d+)?)", lambda m: "z=" + moved(m.group(1), dz), line)
    if dx:
        line = re.sub(r"\bx=(-?\d+(?:\.\d+)?)", lambda m: "x=" + moved(m.group(1), dx), line)
    words = line.split(" ")
    spans, loose = coordinate_groups(words)
    for first, last in spans:
        if dx:
            words[first] = moved(words[first], dx)
        if dz:
            words[last] = moved(words[last], dz)
        if dy and last - first == 2:
            words[first + 1] = moved(words[first + 1], dy)
        if turned:
            words[first], words[last] = words[last], words[first]
    if loose or (turned and NOT_TURNED.search(line)):
        unshifted.append(line)
    return turn_words(" ".join(words)) if turned else " ".join(words)


def shift_z(line, dz, unshifted):
    """A step with every z moved by dz blocks: a scenario's stage played in another row of the mesh."""
    return shift(line, 0, dz, unshifted)


def start_side(steps, name):
    """Where a named player who is not already started joins.

    A player who is ?arrived on only one side starts on the other side. That is the
    server they are on before the cross. seen's walker is ?on on both sides and
    ?arrived only on west, so the old rule, which treated a side with no ?arrived
    as fresh and then took the first side, started them on west.
    """
    def arrival_index(lines):
        for i, line in enumerate(lines):
            words = line.split()
            if words and words[0] == "?arrived" and name in words:
                return i
        return None

    def on_index(lines):
        for i, line in enumerate(lines):
            words = line.split()
            if words and words[0] == "?on" and name in words:
                return i
        return None

    ons = {side: on_index(lines) for side, lines in steps.items()}
    present = [side for side, index in ons.items() if index is not None]
    if not present:
        return None
    if len(present) == 1:
        return present[0]
    arrived = [side for side in present if arrival_index(steps[side]) is not None]
    if len(arrived) == 1:
        others = [side for side in present if side not in arrived]
        if len(others) == 1:
            return others[0]
    fresh = []
    for side in present:
        arrival = arrival_index(steps[side])
        if arrival is None or arrival > ons[side]:
            fresh.append(side)
    return fresh[0] if len(fresh) == 1 else present[0]


def _seat_num(value):
    return str(int(value)) if value == int(value) else str(value)


def seat_spot(lines, name, side, near):
    """Where this player's next login on `side` should read them.

    The hub record otherwise sends them to whichever server last saved their spot.
    A teleport that stays on this side, and outside the line's platform (blocks
    1984 through 2016, which a scenario fills while a headless client is already
    connecting), is that stand. A viewer with no such teleport stands near the
    line, where the other side's far stand is an avatar. A walker stands on this
    side's far mark, which those fills do not cover.
    """
    for line in lines:
        words = line.split()
        if len(words) < 4 or words[0] != "tp" or words[1] != name:
            continue
        if not (NUMBER.match(words[2]) and NUMBER.match(words[3])):
            continue
        x = float(words[2])
        # The cleanup teleport is 0 0, and anything outside the stage is not a stand.
        if not (X_FROM <= x <= X_TO):
            continue
        if side == "west" and x >= REFERENCE_LINE_X:
            continue
        if side == "east" and x < REFERENCE_LINE_X:
            continue
        if 1984 <= x <= 2016:
            continue
        return _seat_num(x), _seat_num(float(words[3]))
    if side == "west":
        return ("1990", "-30") if near else ("1900", "-30")
    return ("2016", "-30") if near else ("2100", "-30")


def seat_line(lines, name, side, near):
    """`relocate` so the next login on this server reads the player on this side."""
    x, z = seat_spot(lines, name, side, near)
    return f"relocate {name} {x} 80 {z}"


def apply_names(steps, names):
    """Tester1..N become the names --names gave. A prefix makes Tester1 into <prefix>1.
    Tester1=A,Tester2=B replaces those words one by one. Any other word is left."""
    if "=" in names:
        given = dict(pair.split("=", 1) for pair in names.split(","))

        def repl(line):
            return re.sub(r"\bTester[0-9]+\b", lambda m: given.get(m.group(0), m.group(0)), line)
    else:
        def repl(line):
            return re.sub(r"\bTester([0-9]+)\b", rf"{names}\1", line)
    return {side: [repl(line) for line in lines] for side, lines in steps.items()}


def lead_player(names):
    """The name Tester1 plays as, once --names has been applied."""
    if not names:
        return "Tester1"
    if "=" in names:
        return dict(item.split("=", 1) for item in names.split(",")).get("Tester1", "Tester1")
    return names + "1"


def started_player(line, lead):
    """The player a client, ?client, or note client step starts, or None."""
    words = line.split()
    if len(words) >= 2 and words[0] == "note" and words[1] == "client":
        return words[3] if len(words) > 3 else lead
    if words and words[0] in ("client", "?client") and len(words) > 1:
        return words[1]
    return None


def insert_headless_walkers(steps, ports, lead):
    """Start each walker the rewritten steps expect online, who has no client of their own.

    Called after --names, so the name in the step is the one that is inserted: Tester2=WalkerB
    inserts `client WalkerB <port>` even though WalkerB matches neither Tester nor Seam.
    The walker is the name in a side's leading ?on (the first ?on before that side starts
    a client), or a player who is teleported and never started. They are inserted on the
    side they are on before the cross, ahead of that side's ?on: relocate, then
    `client <name> <port>`. The port is the one that host accepts, not the 25599/25600
    side token. The viewer, who already has note client, is not given a second connection.
    """
    started = set()
    for lines in steps.values():
        for line in lines:
            name = started_player(line, lead)
            if name:
                started.add(name)
    wanted = []
    seen = set()

    def add(name):
        if name and name not in started and name not in seen:
            wanted.append(name)
            seen.add(name)

    for lines in steps.values():
        for line in lines:
            words = line.split()
            if not words:
                continue
            if started_player(line, lead):
                break
            if words[0] == "?on" and len(words) > 1:
                add(words[1])
                break
    for lines in steps.values():
        for line in lines:
            words = line.split()
            if len(words) >= 2 and words[0] == "tp":
                add(words[1])
    for name in wanted:
        side = start_side(steps, name)
        if side is None:
            for candidate, lines in steps.items():
                if any(line.split()[:2] == ["tp", name] for line in lines):
                    side = candidate
                    break
        if side is None:
            continue
        port = str((ports or {}).get(side) or 25565)
        steps[side] = [seat_line(steps[side], name, side, False), f"client {name} {port}"] + steps[side]


# A 2x2 from mesh.py plan, walked clockwise back to the start.
# west s0000 (row 0 col 0), east s0001 (row 0 col 1), south s0101 (row 1 col 1), north s0100 (row 1 col 0).
# north is the southwest cell: the walker crosses it on the way back north to the start.
FOUR_SERVER_LOOP = (
    ("west", "s0000"),
    ("east", "s0001"),
    ("south", "s0101"),
    ("north", "s0100"),
)


def two_server_crossing_steps():
    """A two-server mesh crossing. West watches, east walks. Not the --pair path.

    The checks are the pair's: an avatar, then the line's mirror, ?ghosted, then the real
    player after the cross. The walker has no note client; --crossing inserts one.
    """
    return {
        "west": [
            "waitlimit 90", "seenmark", "note client 25599", "?on Tester1",
            "?sees Tester1 Tester2 avatar", "?!sees Tester1 Tester2 mirror",
            "seenmark", "note phase line", "?sees 1", "?sees Tester1 Tester2 mirror",
            "?!sees Tester1 Tester2 avatar", "?sameid Tester1 Tester2", "?ghosted Tester1 Tester2",
            "seenmark", "note phase cross", "?on Tester2", "?arrived Tester2",
            "?sees Tester1 Tester2 real", "?!sees Tester1 Tester2 mirror",
            "?adopted Tester1 Tester2", "?!doubled 1", "?!putback Tester1 1", "?!snapped Tester1 1",
            "console fill 2008 70 -30 2011 80 -30 minecraft:air",
            "console setblock 2009 80 -30 minecraft:stone",
            "?state 2010 64 -30 minecraft:stone",
            "note done",
        ],
        "east": [
            "waitlimit 90", "?on Tester2", "tp Tester2 2100 -30", "wait 20", "note await line",
            "tp Tester2 2012 -30", "wait 20", "note await cross", "tp Tester2 1990 -30",
            "?gone Tester2", "note done",
        ],
    }


def four_server_loop_steps():
    """One headless walker on the four cells of FOUR_SERVER_LOOP, then back to the start.

    The walker is inserted on west, the same way as on a pair: relocate, then client, and no
    note client (no window). Each next server waits until the one they are leaving has logged
    its phase, then checks ?arrived and ?ghosted. `note cross <side>` is that arrival. West's
    own `note cross west` is the return.
    """
    return {
        "west": [
            "waitlimit 90",
            "?on Tester2",
            "tp Tester2 1900 -30",
            "wait 20",
            "?ghosted Tester2 Tester2",
            "seenmark",
            "note phase leave-west",
            "note await leave-west",
            "tp Tester2 2100 -30",
            "?gone Tester2",
            "note await leave-north",
            "?on Tester2",
            "?arrived Tester2",
            "?ghosted Tester2 Tester2",
            "seenmark",
            "note phase home",
            "note cross west",
            "note done",
        ],
        "east": [
            "waitlimit 90",
            "note await leave-west",
            "?arrived Tester2",
            "?ghosted Tester2 Tester2",
            "seenmark",
            "note phase leave-east",
            "note cross east",
            "note await leave-east",
            "tp Tester2 2100 200",
            "?gone Tester2",
            "note done",
        ],
        "south": [
            "waitlimit 90",
            "note await leave-east",
            "?arrived Tester2",
            "?ghosted Tester2 Tester2",
            "seenmark",
            "note phase leave-south",
            "note cross south",
            "note await leave-south",
            "tp Tester2 1900 200",
            "?gone Tester2",
            "note done",
        ],
        "north": [
            "waitlimit 90",
            "note await leave-south",
            "?arrived Tester2",
            "?ghosted Tester2 Tester2",
            "seenmark",
            "note phase leave-north",
            "note cross north",
            "note await leave-north",
            "tp Tester2 1900 -30",
            "?gone Tester2",
            "note done",
        ],
    }


def loop_crossings(steps, order=tuple(side for side, _server in FOUR_SERVER_LOOP)):
    """Every `note cross <side>` in loop order. The start side is last, so its mark is the return."""
    marks = []
    for side in order[1:] + order[:1]:
        marks += [line.split()[2] for line in steps.get(side, ()) if line.startswith("note cross ")]
    return marks


def follow(reach, server, offset, pattern, seconds):
    """The first line of the server's log past that offset that matches, or None after that long."""
    until = time.time() + seconds
    while time.time() < until:
        try:
            line = reach.first_match(server, offset, pattern)
        except (RuntimeError, subprocess.TimeoutExpired):
            line = ""
        if line:
            return line
        time.sleep(1 if reach.local else 2)
    return None


def isolate_steps(reach, servers, seconds=30):
    """Leaves each server with nothing of an earlier run to play: `abort` drops the steps it has read and not played,
    and once its log says it did, the step file is written again as as many empty lines as it had, which is the
    count the server remembers. Lines it had not read yet are before the abort and go with it. Returns what went
    wrong, or None."""
    def isolate(server):
        try:
            offset = reach.log_size(server)
            # On a line of its own, whatever the file ended with.
            reach.append(server, "\nabort\n")
            count = reach.step_lines(server)
            if follow(reach, server, offset, "Server script: aborted", seconds) is None:
                return f"{server['id']} did not answer `abort` in {seconds} s (is its script file read? -Dcrowdedkingdoms.server.scriptFile)"
            if not reach.blank_steps(server, count):
                return f"{server['id']}'s step file changed while it was being cleared; something else is writing to it"
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            return f"{server['id']}: {e}"
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(servers))) as pool:
        problems = [problem for problem in pool.map(isolate, servers) if problem]
    return "; ".join(problems) or None


def logged_in(user):
    """The game's own line when a player's login is done, on the server that took it."""
    return re.compile(rf"(?:^|[\s:]){re.escape(user)}\[[^\]]*\] logged in with entity id")


def isolate_pair_steps(reach, server):
    """Drop a previous run's steps. The server remembers how many lines it has already read, so the
    file is blanked back to that count after abort: an old ?arrived cannot be read again, and the
    lines appended for this run are the only new ones."""
    try:
        log_at = int(ssh(server, f"stat -c %s {REMOTE_LOG}").strip() or "0")
    except (RuntimeError, subprocess.TimeoutExpired, ValueError):
        log_at = 0
    try:
        ssh(server, f"printf '%s\n' abort >> {REMOTE_STEPS}")
    except (RuntimeError, subprocess.TimeoutExpired):
        return
    if follow(reach, server, log_at, "Server script: aborted", 15) is None:
        return
    blank_py = (
        "from pathlib import Path\n"
        f"p = Path({REMOTE_STEPS!r})\n"
        "n = len(p.read_text(errors='replace').splitlines()) if p.exists() else 0\n"
        "p.write_text('\\n' * n)\n"
    )
    try:
        ssh(server, "python3 -c " + shlex.quote(blank_py))
    except (RuntimeError, subprocess.TimeoutExpired):
        return


def note_client_user(line, default):
    words = line.split()
    if len(words) >= 3 and words[0] == "note" and words[1] == "client":
        return words[3] if len(words) > 3 else default
    return None


def await_phase(line):
    """The name in `note await <name>`, or None. The runner holds what follows it. The server never plays it."""
    words = line.split()
    if len(words) >= 3 and words[0] == "note" and words[1] == "await":
        return words[2]
    return None


def pair_step_blocked(line, rest, note_users, joined, awaiting, note_sent, first_player, phases_open=None):
    """Whether one --pair step waits.

    The note itself is sent, so the client starts, and setup still ahead of that note goes out with it.
    After the note, both sides wait until that player has logged in. The other side's steps do not name
    the viewer, so a block that looks only for their name lets the walker reach the line while the
    client is still opening. hold_from_client holds that whole side the same way. Nothing stays held
    for login once every noted player has joined.

    After that, `note await <name>` stays unsent until the other side has logged `note phase <name>`.
    That is the viewer's seenmark for the stand the walker is on. The teleport into the next range
    waits with it.
    """
    if note_users and not all(name in joined for name in note_users):
        user = note_client_user(line, first_player)
        if user:
            if awaiting or user in note_sent:
                return True
            pending = [name for name in note_users if name not in note_sent]
            return not pending or user != pending[0]
        if any(note_client_user(item, first_player) for item in rest):
            return False
        return True
    phase = await_phase(line)
    return bool(phase) and phase not in (phases_open or set())


def home_spot(west):
    return (west["minChunkX"] + west["maxChunkX"] + 1) * 8, (west["minChunkZ"] + west["maxChunkZ"] + 1) * 8


def home(reach, mesh, sides, names, seconds):
    """Every scenario expects its test players on the west server, where a run of the mod's own two servers puts them
    first. Their records stay in CK between scenarios, wherever the last one left them, and a player who joins is sent
    to the server whose chunks their record names. So: each joins through the west server's forwarder (and lands on
    whichever server holds their place), every server is told to move them over the middle of the west server's
    chunks (only the one that has them can, and it does not hand them on from there: they are high up, unhurt and
    falling slowly), they leave, which saves that place, and join again, now the west server's, which sets them on
    the ground. Returns what went wrong, or None."""
    west = sides["west"]
    spot_x, spot_z = home_spot(west)
    token = time.strftime("%H%M%S")
    offset = reach.log_size(west)
    reach.append(west, "\n".join([f"client {name} 25599" for name in names] + ["wait 15", f"note joined {token}"]) + "\n")
    if follow(reach, west, offset, f"note joined {token}", 90) is None:
        return f"{west['id']} did not start the test players' clients (its script may be busy with an earlier scenario)"
    moves = []
    for i, name in enumerate(names):
        moves += [f"console effect give {name} minecraft:resistance 90 255 true", f"console effect give {name} minecraft:slow_falling 90 0 true",
                  f"console tp {name} {spot_x + 2 * i}.5 200 {spot_z}.5"]

    def move(server):
        try:
            reach.append(server, "\n".join(moves) + "\n")
        except (RuntimeError, subprocess.TimeoutExpired):
            pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        list(pool.map(move, mesh["servers"]))
    steps = ["wait 6"] + [f"quit {name}" for name in names] + ["wait 8", f"waitlimit {seconds}"]
    for i, name in enumerate(names):
        steps += [f"client {name} 25599", f"?home {name} {spot_x + 2 * i} {spot_z}", "wait 2", f"quit {name}", f"?gone {name}", f"?released {name}"]
    steps += ["waitlimit 120", f"note homed {token}"]
    reach.append(west, "\n".join(steps) + "\n")
    line = follow(reach, west, offset, f"note homed {token}|not met after", seconds * len(names) + 120)
    if line is None:
        return f"{west['id']} did not finish putting {', '.join(names)} home"
    if "not met after" in line:
        return f"could not put {', '.join(names)} home on {west['id']}: {line[-160:]}"
    return None


def hold_from_client(steps, first_player):
    """Splits each side's steps at its first "note client": what goes now, what is held until those clients' players
    have logged in, and who they are. With no such note on either side nothing is held."""
    cut = {}
    waiting = set()
    for side, lines in steps.items():
        for i, line in enumerate(lines):
            words = line.split()
            if len(words) >= 3 and words[0] == "note" and words[1] == "client":
                cut[side] = i + 1
                waiting.add(words[3] if len(words) > 3 else first_player)
                break
    if not cut:
        return dict(steps), {side: [] for side in steps}, set()
    now = {side: lines[:cut.get(side, 0)] for side, lines in steps.items()}
    held = {side: lines[cut.get(side, 0):] for side, lines in steps.items()}
    return now, held, waiting


def classify(line):
    """What one log line means for the result: ("miss", text) for a wait that ran out, ("failed", text) for a step
    that failed, was not known or whose chunks did not load, or None."""
    if "not met after" in line:
        return "miss", line[-240:]
    if FAILED.search(line):
        return "failed", line[-200:]
    return None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--self-test", action="store_true", help="run this folder's self-test for scenario.py and exit")
    p.add_argument("--run", help="a mesh run directory (mesh.json). Not used with --pair")
    p.add_argument("--pair", help="json for one seam pair: dir, log, steps, and servers with id, ssh, host, port")
    p.add_argument("--tests", help="the mod's tools/cluster-tests folder")
    p.add_argument("--scenario")
    p.add_argument("--west", help="the id of the server west of the line")
    p.add_argument("--east")
    p.add_argument("--south", help="with --north and --crossing: the southeast cell of a 2x2 loop (s0101)")
    p.add_argument("--north", help="with --south and --crossing: the southwest cell, crossed on the way back to the start (s0100)")
    p.add_argument("--crossing", action="store_true",
                   help="on a mesh --run, insert the headless walker and hold each note await until its note phase, as --pair does. "
                        "West and east are the two-server crossing; with --south and --north the walker loops all four and returns")
    p.add_argument("--client-script", help="starts a game client: <script> <name> <port>, with CK_MC_HOST the server's address")
    p.add_argument("--out", help="a folder for the clients' logs and this run's record (default: <run>/scenarios/<scenario>)")
    p.add_argument("--timeout", type=int, default=1500)
    p.add_argument("--names", help="a prefix: the scenario's Tester1..4 play as <prefix>1..4, players new to the world, and nobody is put home first; or names one by one, Tester1=Cam3,Tester2=Cam4")
    p.add_argument("--shift-z", type=int, default=0, help="move every z in the steps by so many blocks: the scenario's stage in another row")
    p.add_argument("--dry-run", action="store_true", help="with --shift-z: print the moved steps and those left alone, and send nothing")
    p.add_argument("--drop", help="a regular expression: steps that match are left out (and listed in the result)")
    p.add_argument("--no-home", action="store_true", help="do not put the scenario's test players on the west server first")
    p.add_argument("--home-seconds", type=int, default=40)
    p.add_argument("--strict", action="store_true",
                   help="a step that failed, a step the server does not know and a forceload whose chunks did not load make the result a fail "
                        "and the exit 1 (without it only a wait that ran out does, as in the mod's own runner)")
    p.add_argument("--no-isolate", action="store_true", help="do not clear the pair's step files of an earlier run's steps first")
    p.add_argument("--no-hold", action="store_true", help="send every step at once; do not hold those after a `note client` until its player logged in")
    p.add_argument("--client-seconds", type=int, default=240, help="how long a game client may take to log in before the run is a fail")
    args = p.parse_args(argv)
    if args.self_test:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
        import self_test
        return self_test.main(["scenario"])
    if args.pair and args.run:
        p.error("name a mesh --run or a seam --pair, not both")
    if not args.pair and not args.run:
        p.error("name a mesh --run or a seam --pair")
    for name in ("tests", "scenario", "west", "east"):
        if not getattr(args, name):
            p.error(f"--{name} is required")
    if bool(args.north) != bool(args.south):
        p.error("name both --north and --south for a four-server loop")
    if args.north and not args.crossing:
        p.error("a four-server loop needs --crossing")
    if args.north and args.pair:
        p.error("a four-server loop is a mesh --run --crossing; a --pair is west and east")
    if args.crossing and args.pair:
        p.error("--crossing is the mesh run; a --pair is already the one-pair scenario")
    if args.north and len({args.west, args.east, args.north, args.south}) != 4:
        p.error("a four-server loop names four different servers")

    global REMOTE_DIR, REMOTE_LOG, REMOTE_STEPS, PAIR
    if args.pair:
        PAIR = True
        pair_doc = json.loads(Path(args.pair).read_text())
        REMOTE_DIR = pair_doc.get("dir", "/opt/mc")
        REMOTE_LOG = pair_doc.get("log", f"{REMOTE_DIR}/logs/latest.log")
        REMOTE_STEPS = pair_doc.get("steps", f"{REMOTE_DIR}/steps.txt")
        mesh = {"servers": pair_doc["servers"]}
        run = Path(args.out).parent if args.out else Path(args.pair).resolve().parent
    else:
        PAIR = False
        run = Path(args.run)
        mesh = json.loads((run / "mesh.json").read_text())
    reach = Reach(run, mesh)
    by_id = {s["id"]: s for s in mesh["servers"]}
    sides = {}
    for label, server_id in (("west", args.west), ("east", args.east), ("south", args.south), ("north", args.north)):
        if not server_id:
            continue
        if server_id not in by_id:
            p.error(f"--{label} names {server_id}, which is not a server here")
        sides[label] = by_id[server_id]
    if args.pair:
        for server in sides.values():
            server.setdefault("port", 25565)
    tests = Path(args.tests)
    args_file = tests / f"{args.scenario}.args"
    if args.pair and args_file.exists() and re.search(r"(?m)^identity=fake\b", args_file.read_text()):
        print(json.dumps({"scenario": args.scenario, "result": "refused", "why": "identity=fake is the in-memory CK, not this fabric"}))
        return 2
    out = Path(args.out) if args.out else run / "scenarios" / args.scenario
    out.mkdir(parents=True, exist_ok=True)
    token = time.strftime("r%H%M%S")
    steps = {}
    for side in sides:
        path = tests / f"{args.scenario}.{side}"
        if not path.exists():
            p.error(f"no {path}")
        steps[side] = steps_of(path, token)
    # A scenario ends by sending its players to 0, 0: the west server's spawn where it was written, the default
    # server's chunks on a mesh. Here they go to the middle of the west server's chunks instead.
    # A pair json has id, ssh, host and port. Read chunk bounds only when this run walks players home.
    if not args.pair or (
        not args.no_home
        and not args.names
        and re.search(r"\bTester[0-9]+\b", "\n".join(line for lines in steps.values() for line in lines))
    ):
        home_x, home_z = home_spot(sides["west"])
        for side in steps:
            steps[side] = [re.sub(r"^tp (\S+) 0 0$", rf"tp \1 {home_x} {home_z}", line) for line in steps[side]]
    unshifted = []
    if args.shift_z:
        for side in steps:
            steps[side] = [shift_z(line, args.shift_z, unshifted) for line in steps[side]]
        if args.dry_run:
            for side in steps:
                print(f"--- {side}")
                print("\n".join(steps[side]))
            print("--- steps with a coordinate that were not moved")
            print("\n".join(unshifted))
            return 0
    dropped = []
    if args.drop:
        # A step written for two servers alone: "?relays 1" (exactly one relay on this server) can never be met on a
        # mesh server that relays dozens of other players.
        for side in steps:
            dropped += [f"{side}: {line}" for line in steps[side] if re.search(args.drop, line)]
            steps[side] = [line for line in steps[side] if not re.search(args.drop, line)]
    if args.names:
        # Players nobody has been: each starts where it first joins (the west server's chunks), so nothing has to be
        # put back between scenarios. Tester1 becomes <prefix>1, and so on; the names must be on the whitelist.
        # The headless walker is chosen from this rewritten text, not from the TesterN words.
        steps = apply_names(steps, args.names)
    nudged = []
    if args.pair or args.crossing:
        # The port written on a client or ?client step is left as written. 25599 and 25600
        # still choose the side for "note client". A real viewer is seated by relocate before
        # that client connects, so the login reads them on this side. The walker, who has no
        # window of their own, is started by a headless client on the port this host accepts.
        lead = lead_player(args.names)
        insert_headless_walkers(steps, {side: sides[side].get("port") for side in steps}, lead)
        for side, lines in list(steps.items()):
            for line in lines:
                user = note_client_user(line, lead)
                if not user:
                    continue
                steps[side] = [seat_line(lines, user, side, True)] + lines
                break
    for side, lines in steps.items():
        for line in lines:
            words = line.split()
            if words[0] == "note" and len(words) > 1 and words[1] in UNSUPPORTED:
                print(json.dumps({"scenario": args.scenario, "result": "refused", "why": f"its {side} side has the step: {line}"}))
                return 2
            if words[0] == "note" and len(words) > 1 and words[1] == "client" and not args.client_script:
                print(json.dumps({"scenario": args.scenario, "result": "refused", "why": "it starts a game client and no --client-script was given"}))
                return 2

    started = time.time()
    if not args.no_isolate and not args.pair:
        problem = isolate_steps(reach, list(sides.values()))
        if problem:
            print(json.dumps({"scenario": args.scenario, "result": "not run", "why": problem}))
            return 2
    names = sorted(set(re.findall(r"\bTester[0-9]+\b", "\n".join(line for lines in steps.values() for line in lines))))
    if names and not args.no_home and not args.names:
        # A player whose last client is still closing is turned away once ("logged in from another location"), and is
        # then not there to be moved: the second time round they are.
        for _ in range(3):
            problem = home(reach, mesh, sides, names, args.home_seconds)
            if not problem:
                break
        if problem:
            print(json.dumps({"scenario": args.scenario, "result": "not run", "why": problem}))
            return 2

    first_player = lead_player(args.names)
    awaiting = None
    joined = set()
    note_sent = set()
    phases_open = set()
    # A real client is started by "note client". The cross, and the other side's wait for it, stay
    # unsent until that client has logged in. Sending them together starts the 120s wait while the
    # game is still opening.
    note_users = []
    if args.pair or args.crossing:
        for lines in steps.values():
            for line in lines:
                user = note_client_user(line, first_player)
                if user and user not in note_users:
                    note_users.append(user)
    queues = {side: list(lines) for side, lines in steps.items()}

    def step_blocked(line, rest):
        return pair_step_blocked(line, rest, note_users, joined, awaiting, note_sent, first_player, phases_open)

    def flush_steps():
        nonlocal awaiting
        while True:
            sent_any = False
            for side, server in sides.items():
                batch = []
                while queues[side]:
                    line = queues[side][0]
                    if step_blocked(line, queues[side][1:]):
                        break
                    queues[side].pop(0)
                    # The await is the runner's gate. The server does not play it, and the steps after it
                    # are this batch once the viewer's phase note has opened the gate.
                    if await_phase(line):
                        continue
                    batch.append(line)
                    named = note_client_user(line, first_player)
                    if named:
                        note_sent.add(named)
                        awaiting = named
                        break
                if batch:
                    text = "\n".join(batch) + "\n"
                    # A pair's step file is on the host. A mesh --crossing writes the run folder.
                    if args.pair:
                        ssh(server, f"cat >> {REMOTE_STEPS}", input=text)
                    else:
                        reach.append(server, text)
                    sent_any = True
            if not sent_any:
                break

    if args.pair or args.crossing:
        if args.pair:
            # A pair keeps one step file for every scenario. Blank it back to the line the server has
            # already read, or the previous run's ?arrived is still in the file.
            for server in sides.values():
                isolate_pair_steps(reach, server)
        offset = {side: reach.log_size(server) for side, server in sides.items()}
        flush_steps()
        waiting = set()
        held = {side: [] for side in sides}
        awaited = list(note_users)
        login_by = None
    else:
        if args.no_hold:
            now, held, waiting = dict(steps), {side: [] for side in steps}, set()
        else:
            now, held, waiting = hold_from_client(steps, first_player)
        awaited = sorted(waiting)
        login_by = time.time() + args.client_seconds if waiting else None
        # Where each log stands now: only what comes after belongs to this run.
        offset = {side: reach.log_size(server) for side, server in sides.items()}
        for side, server in sides.items():
            if now[side]:
                reach.append(server, "\n".join(now[side]) + "\n")

    noted = []
    done = set()
    misses = []
    notes_seen = {side: 0 for side in sides}
    clients = {}
    expects = []
    carried = {side: "" for side in sides}
    log_all = {side: [] for side in sides}

    def start_client(side_port, user):
        side = "east" if side_port == "25600" else "west"
        server = sides[side]
        old = clients.pop(user, None)
        if old:
            old["process"].terminate()
        log = open(out / f"client-{user}.log", "ab")
        env = dict(os.environ, CK_MC_HOST=server["host"], CK_MC_RESOLUTION="1280x720")
        process = subprocess.Popen([args.client_script, user, str(server["port"])], stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        clients[user] = {"process": process, "log": out / f"client-{user}.log"}

    try:
        while time.time() - started < args.timeout and len(done) < len(sides):
            for side, server in sides.items():
                try:
                    data = reach.log_from(server, offset[side])
                except (RuntimeError, subprocess.TimeoutExpired):
                    continue
                offset[side] += len(data)
                text = carried[side] + data.decode("utf-8", errors="replace")
                lines = text.split("\n")
                carried[side] = lines.pop()
                for line in lines:
                    if "Server script" in line or "not met after" in line:
                        log_all[side].append(line)
                    for user in list(waiting):
                        if logged_in(user).search(line):
                            waiting.discard(user)
                    if awaiting and clients.get(awaiting) and re.search(
                            rf"{re.escape(awaiting)}\[[^\]]*\] logged in with entity id", line):
                        joined.add(awaiting)
                        awaiting = None
                        flush_steps()
                    # A wait that ran out is a miss, as in the mod's own runner. A step that "failed" (a tp of a player
                    # who is not on this server yet) is how some scenarios mark time, and passes there too: those are
                    # kept as notes, and --strict makes them a fail.
                    what = classify(line)
                    if what and what[0] == "miss":
                        misses.append(f"{side}: {what[1]}")
                    elif what:
                        noted.append(f"{side}: {what[1]}")
                    found = re.search(r"Server script: note (.*)$", line)
                    if not found:
                        continue
                    words = found.group(1).split()
                    notes_seen[side] += 1
                    if words[0] == "done":
                        done.add(side)
                    elif words[0] == "phase" and len(words) > 1 and not misses:
                        phases_open.add(words[1])
                        flush_steps()
                    elif words[0] == "client":
                        start_client(words[1], words[2] if len(words) > 2 else first_player)
                    elif words[0] == "expect":
                        expects.append({"user": words[1], "until": time.time() + float(words[2]), "text": " ".join(words[3:])})
            if login_by is not None and not waiting:
                # Every client the scenario starts first has its player in the world: the rest of both sides goes now.
                login_by = None
                for side, server in sides.items():
                    if held[side]:
                        reach.append(server, "\n".join(held[side]) + "\n")
            elif login_by is not None and time.time() > login_by:
                login_by = None
                misses.append(f"client {', '.join(sorted(waiting))} did not log in within {args.client_seconds} s; the steps after `note client` were not sent")
            for expect in list(expects):
                client = clients.get(expect["user"])
                heard = client and expect["text"] in client["log"].read_text(errors="replace")
                if heard:
                    expects.remove(expect)
                elif time.time() > expect["until"]:
                    expects.remove(expect)
                    misses.append(f"client {expect['user']} did not show: {expect['text']}")
            if misses and len(done) < len(sides):
                # A wait that ran out is rarely the last: what is left would hold the pair's scripts through every
                # later wait's limit. The cleanup at a scenario's end goes with it, so the caller puts back any
                # cluster-wide rule the scenario changed.
                break
            time.sleep(1 if reach.local else 2)
    finally:
        for client in clients.values():
            try:
                os.killpg(client["process"].pid, 15)
            except OSError:
                pass
        for side in sides:
            (out / f"{side}-script.log").write_text("\n".join(log_all[side]) + "\n")

    seconds = round(time.time() - started)
    if awaiting and len(done) < len(sides):
        misses.append(f"client {awaiting} had not logged in")
    if len(done) < len(sides):
        misses.append(f"not done after {seconds} s: {', '.join(sorted(set(sides) - done))}")
        # What is left of it would hold the pair's scripts until every wait had run out.
        for server in sides.values():
            try:
                reach.append(server, "\nabort\n")
            except (RuntimeError, subprocess.TimeoutExpired, OSError):
                pass
    failed = bool(misses) or (args.strict and bool(noted))
    if args.north:
        layout = "4-server-loop"
    elif args.crossing:
        layout = "2-server"
    elif args.pair:
        layout = "1-pair"
    else:
        layout = "mesh"
    record = {"scenario": args.scenario, "west": args.west, "east": args.east, "result": "fail" if failed else "pass", "seconds": seconds,
              "layout": layout, "servers": {side: server["id"] for side, server in sides.items()},
              "steps": {side: len(lines) for side, lines in steps.items()}, "misses": misses[:20], "dropped": dropped, "shiftZ": args.shift_z,
              "unshifted": unshifted[:20], "nudgedX": nudged[:20], "strict": bool(args.strict), "stepsThatFailed": len(noted), "failedSteps": noted[:20],
              "isolated": not args.no_isolate, "heldFor": awaited, "phases": sorted(phases_open),
              "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))}
    if args.north:
        record["north"] = args.north
        record["south"] = args.south
    (out / "result.json").write_text(json.dumps(record, indent=1) + "\n")
    print(json.dumps(record))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
