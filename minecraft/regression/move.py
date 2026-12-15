"""One Seam player walks from the west server onto the east server and is still there.

The saved place is west of the line (block x = 2000), so the login itself does not hand them across. They are
teleported to x = 1990, z = -30 and then `fly` walks them to x = 2012. The client logs in on loopback 25565 and
keeps running inside the west process, so its lines stay in the west log. On this pair the cross is a relay
handoff: the west log says they `crossed into` the east and were `handed on` `by the relay`. The client is not
sent a transfer packet, so the run does not look for `transferred to` or a second `playing on`.

The run is a pass when the west log shows `Headless client <name> reached 2012`, the east log shows
`Crowded Kingdoms cluster: <name> plays on` with `(transferred` (the line this jar logs for a player placed from
a handoff), and the east server's `data get entity <name> Pos` comes back as System chat for that player on the
east side of the line. It fails if, during the walk, the west log shows `Headless client <name>: disconnected:`,
or either log shows `<name> moved too quickly!` or `<name> moved wrongly!`. The cleanup `quit` is sent only after
those checks.

Steps before the cross go to /opt/mc/p4/steps.txt and are read from /opt/mc/p4/logs/latest.log. The east read
uses /opt/mc/p5/steps.txt and /opt/mc/p5/logs/latest.log. Mesh callers still use /opt/mc-mesh/server.log and
/opt/mc-mesh/steps.txt. This test prints no pass line of its own: the command's result is whether those log
lines were there.
"""

import re
import subprocess
import sys
import time

from scenario import Reach, isolate_steps

PORT = 25565
# The line is block x = 2000. Stand just west of it, then walk far enough that the margin hands the player east.
LINE = 2000
STAND_X = 1990
STAND_Z = -30
CROSS_X = 2012
# Blocks a tick, the same pace ServerScript uses for a walk.
WALK = 0.2158
# The east process of this pair. Its cwd is /opt/mc/p5, the same layout the west paths use for /opt/mc/p4.
EAST_LOG = "/opt/mc/p5/logs/latest.log"
EAST_STEPS = "/opt/mc/p5/steps.txt"
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_POS = re.compile(
    r"has the following entity data:\s*\[(-?\d+(?:\.\d+)?)d?,\s*(-?\d+(?:\.\d+)?)d?,\s*(-?\d+(?:\.\d+)?)d?\]"
)


def _redact(text):
    return _IP.sub("[address]", text)


def run(session):
    name = session.player
    connected = False
    # An earlier run's unread steps would hold this run up or play into it. Clear the west file before the first step.
    problem = isolate_steps(session.reach, [session.west])
    if problem:
        raise session.Failure(_redact(problem))
    east = _East(session)
    try:
        # Drop a client left from an earlier run, then answer the age gate before this login. The saved place is on
        # this side of the line: a login whose place is on the east is transferred at once, and that is not the
        # cross this test makes.
        session.step(f"quit {name}")
        session.step(f"age {name} 1990-04")
        session.step(f"relocate {name} 1900 100 {STAND_Z}")
        # Set before the client step is sent, so a login that times out inside that step is still quit.
        connected = True
        session.step(f"client {name} {PORT}")
        session.wait(lambda text: f"Headless client {name}: playing on " in text, 60, f"{name} did not finish logging in")
        _require_side(session, name, "west")
        session.step(f"tp {name} {STAND_X} {STAND_Z}")
        # The teleport's place reaches the client before the walk starts. `wait` holds the script, not this process.
        session.step("wait 1")
        y = _feet(session, name)
        # From here until the checks below return, a disconnect or a rejected move fails the run. The quit is later.
        east.note()
        walk_from = len(session.lines)
        session.step(f"fly {name} {WALK} walk {CROSS_X} {y} {STAND_Z}")
        handed, reached, arrived = _follow(session, east, name, walk_from)
        print("cross:", flush=True)
        for line in (handed, reached, arrived):
            print(f"  {_redact(line)}", flush=True)
        _place(session, east, name, walk_from)
        _reject_walk(session, east, name, walk_from)
    finally:
        if connected:
            try:
                session.step(f"quit {name}")
            except Exception as error:
                print(f"could not quit {name}: {_redact(str(error))}", file=sys.stderr)


def _follow(session, east, name, walk_from):
    """The relay handoff, the walk arriving at x = 2012, and the east server placing the player. Any order."""
    handed = reached = arrived = None
    deadline = time.time() + 120
    while time.time() < deadline:
        _reject_walk(session, east, name, walk_from)
        session.pull()
        east.pull()
        for text in session.lines[walk_from:]:
            if handed is None and f" {name} crossed into " in text and "handed on" in text and "by the relay" in text:
                handed = text
            if reached is None and f"Headless client {name} reached {CROSS_X} " in text:
                reached = text
        if arrived is None:
            arrived = _arrived(east.lines, name)
        if handed and reached and arrived:
            _reject_walk(session, east, name, walk_from)
            return handed, reached, arrived
        time.sleep(0.4)
    missing = []
    if not handed:
        missing.append("crossed into and handed on by the relay")
    if not reached:
        missing.append(f"reached x={CROSS_X}")
    if not arrived:
        missing.append("plays on (transferred)")
    raise session.Failure(f"{name} did not finish the cross ({', '.join(missing)})" + session._evidence())


def _arrived(lines, name):
    """The east server's own line when a handed-on player is placed. `joined` is a fresh login, not this cross."""
    want = f"Crowded Kingdoms cluster: {name} plays on "
    for text in lines:
        if want in text and "(transferred" in text:
            return text
    return None


def _place(session, east, name, walk_from):
    """The player is on the east. Clear that side's step file, then read their position there."""
    problem = isolate_steps(east.reach, [east.server])
    if problem:
        raise session.Failure(_redact(problem))
    deadline = time.time() + 25
    while True:
        _reject_walk(session, east, name, walk_from)
        text, pos = _read_pos(east, name)
        print(f"east position: {_redact(text)}", flush=True)
        if pos is None:
            if time.time() >= deadline:
                raise session.Failure(f"{name} was not on the east server: {_redact(text)}")
            continue
        if pos[0] <= LINE:
            raise session.Failure(
                f"{name} is on the east server at x={pos[0]}, not east of the line at {LINE}: {_redact(text)}")
        return


def _require_side(io, name, label):
    """System chat from `data get entity <name> Pos` on the west, before the cross, west of the line."""
    text, pos = _read_pos(io, name)
    print(f"{label} position: {_redact(text)}", flush=True)
    if pos is None:
        raise io.Failure(f"{name} was not on the {label} server: {_redact(text)}")
    if pos[0] >= LINE:
        raise io.Failure(
            f"{name} is at x={pos[0]} before the cross, not west of the line at {LINE}: {_redact(text)}")


def _reject_walk(session, east, name, walk_from):
    """A disconnect or a rejected move during the walk. Checked before the cleanup quit."""
    session.pull()
    east.pull()
    problem = _problems(session.lines[walk_from:], east.lines, name)
    if problem:
        raise session.Failure(problem)


def _problems(west_lines, east_lines, name):
    disconnect = f"Headless client {name}: disconnected:"
    quick = f"{name} moved too quickly!"
    wrong = f"{name} moved wrongly!"
    for text in west_lines:
        if disconnect in text:
            return f"{name} disconnected during the walk: {_redact(text)}"
    for text in list(west_lines) + list(east_lines):
        if quick in text:
            return f"{name} moved too quickly: {_redact(text)}"
        if wrong in text:
            return f"{name} moved wrongly: {_redact(text)}"
    return None


def _read_pos(io, name):
    """The next System chat for this player's Pos, and (x, y, z), or None when the player is not there."""
    io.step(f"console data get entity {name} Pos")
    blob = None
    deadline = time.time() + 30
    while time.time() < deadline:
        io.pull()
        while io.mark < len(io.lines):
            text = io.lines[io.mark]
            io.mark += 1
            if "Server script:" in text and text.rstrip().endswith("failed"):
                raise io.Failure(f"the read failed: {_redact(text)}")
            if blob is None:
                if "System chat:" not in text or name not in text:
                    continue
                if "No entity was found" in text or "No player was found" in text:
                    return text, None
                if "has the following entity data:" in text:
                    blob = text
                    if "]" in blob:
                        return blob, _xyz(io, blob)
            else:
                blob += "\n" + text
                if "]" in blob:
                    return blob, _xyz(io, blob)
        time.sleep(0.4)
    extra = io._evidence() if hasattr(io, "_evidence") else io.evidence() if hasattr(io, "evidence") else ""
    raise io.Failure(f"the server did not print {name}'s position" + extra)


def _xyz(io, blob):
    match = _POS.search(blob)
    if not match:
        raise io.Failure(f"could not read a position from: {_redact(blob)}")
    return tuple(float(match.group(i)) for i in range(1, 4))


def _feet(session, name):
    """The y `show` just logged for this player, which is where `tp` put their feet."""
    session.step(f"show {name}")
    line = session.wait(
        lambda text: f"Server script: show {name} at " in text,
        20,
        f"{name} had no logged place to walk from",
    )
    match = re.search(rf"Server script: show {re.escape(name)} at -?\d+\.\d+ (-?\d+\.\d+) -?\d+\.\d+", line)
    if not match:
        raise session.Failure(f"could not read {name}'s height from: {_redact(line)}")
    return match.group(1)


class _East:
    """The east server's own log and script, through the same Reach the west side uses.

    `note` marks the log before the walk, so a rejected move during the handoff is still in what this reads.
    The step file is cleared in `isolate` immediately before the first step this test appends there.
    """

    def __init__(self, session):
        self.Failure = session.Failure
        self.reach = Reach(session.reach.run, {}, log=EAST_LOG, steps=EAST_STEPS)
        self.server = session.east
        self.offset = 0
        self.pending = ""
        self.lines = []
        self.mark = 0

    def note(self):
        try:
            self.offset = self.reach.log_size(self.server)
        except RuntimeError as error:
            raise self.Failure(_redact(str(error))) from error
        except subprocess.TimeoutExpired as error:
            raise self.Failure("tailscale ssh to the east server timed out") from error
        self.pending = ""
        self.lines = []
        self.mark = 0

    def evidence(self):
        recent = "\n".join(_redact(line) for line in self.lines[-12:])
        return "\n" + recent if recent else ""

    def pull(self):
        try:
            chunk = self.reach.log_from(self.server, self.offset, 2_000_000)
        except RuntimeError as error:
            raise self.Failure(_redact(str(error))) from error
        except subprocess.TimeoutExpired as error:
            raise self.Failure("tailscale ssh to the east server timed out") from error
        if not chunk:
            return
        self.offset += len(chunk)
        self.pending += chunk.decode(errors="replace")
        parts = self.pending.split("\n")
        self.pending = parts.pop()
        self.lines.extend(parts)

    def step(self, line):
        try:
            self.reach.append(self.server, line + "\n")
        except RuntimeError as error:
            raise self.Failure(_redact(str(error))) from error
        except subprocess.TimeoutExpired as error:
            raise self.Failure("tailscale ssh to the east server timed out") from error
        self.wait(
            lambda text: f"Server script: {line}" in text and not text.rstrip().endswith("failed"),
            40,
            f"the east server did not run: {line}",
        )
        deadline = time.time() + 2
        while time.time() < deadline:
            self.pull()
            for text in self.lines[self.mark:]:
                if f"Server script: {line}" in text and text.rstrip().endswith("failed"):
                    raise self.Failure(f"failed: {line}{self.evidence()}")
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
        raise self.Failure(description + self.evidence())
