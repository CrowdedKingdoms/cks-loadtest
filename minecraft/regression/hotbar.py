"""Every hotbar index survives a real seam transfer.

The player stands west of the line (block x = 2000) with a different item in hotbar.0 through hotbar.8, then
hotbar.3 is replaced with another item. They move to x = 2012 and the headless client follows the transfer. After
`playing on`, hotbar.3 must still be the replacement and the other eight must still be the items put there first.
An empty index, a rejected replace, or any index that changed fails the run.

The running dev jar has no hotbar script step. ServerScript's `console` runs a command as the server console, and
the result is written to that server's logs/latest.log as `System chat:`. The replace is the form the dev
scenarios use, `item replace entity <name> hotbar.N with <item> 1`. The read is `data get entity <name>
Inventory[{Slot:Nb}]`. The move is ServerScript's `fly`, which calls HeadlessClient.travel. The client logs in on
loopback 25565 and keeps running inside the west process, so its lines stay in the west log. On this pair the
cross is a relay handoff (`handed on` `by the relay`): the client is not sent a transfer packet, so there is no
second `playing on`. When the relay does not take the connection, the client logs `transferred to` and then
`playing on` instead. Either way the player is on the east afterwards, and the nine reads go there.

`--until A` stops once the nine items are in place. `--until B` stops once hotbar.3 has been replaced, before the
cross. The default is the cross. Steps before the cross go to /opt/mc/p4/steps.txt and are read from
/opt/mc/p4/logs/latest.log. After the cross the player is on the east, so the same data-get is appended to
/opt/mc/p5/steps.txt and read from /opt/mc/p5/logs/latest.log. Mesh callers still use /opt/mc-mesh/server.log and
/opt/mc-mesh/steps.txt.
"""

import re
import subprocess
import sys
import time

from scenario import Reach, isolate_steps

# hotbar.0 through hotbar.8, one each. The replacement is not one of these.
FILLED = (
    "minecraft:oak_planks",
    "minecraft:cobblestone",
    "minecraft:glass",
    "minecraft:brick",
    "minecraft:sand",
    "minecraft:dirt",
    "minecraft:gravel",
    "minecraft:oak_log",
    "minecraft:iron_ingot",
)
CHANGED = 3
REPLACEMENT = "minecraft:stone"
PORT = 25565
# West of the line, then far enough past it that the margin hands the player to the east server.
STAND_X = 1990
STAND_Z = -30
CROSS_X = 2012
# Blocks a tick, the same pace ServerScript uses for a walk.
WALK = 0.2158
# The east process of this pair. Its cwd is /opt/mc/p5, the same layout the west paths use for /opt/mc/p4.
EAST_LOG = "/opt/mc/p5/logs/latest.log"
EAST_STEPS = "/opt/mc/p5/steps.txt"
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _redact(text):
    return _IP.sub("[address]", text)


def _expected(replaced):
    items = list(FILLED)
    if replaced:
        items[CHANGED] = REPLACEMENT
    return items


def run(session):
    name = session.player
    until = getattr(session, "until", "C").upper()
    connected = False
    print("filled:", ", ".join(f"hotbar.{index}={item}" for index, item in enumerate(FILLED)), flush=True)
    print(f"replacement: hotbar.{CHANGED}={REPLACEMENT}", flush=True)
    # An earlier run's unread steps would hold this run up or play into it. Clear the west file before the first step.
    problem = isolate_steps(session.reach, [session.west])
    if problem:
        raise session.Failure(_redact(problem))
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
        # clear needs the player online, so it follows the login.
        session.step(f"console clear {name}")
        _replace_all(session, name, FILLED)
        _prove(session, name, _expected(False), "filled")
        if until == "A":
            print("stopped after A", flush=True)
            return
        _replace(session, name, CHANGED, REPLACEMENT)
        _prove(session, name, _expected(True), "changed")
        if until == "B":
            print("stopped after B", flush=True)
            return
        _cross(session, name)
    finally:
        if connected:
            try:
                session.step(f"quit {name}")
            except Exception as error:
                print(f"could not quit {name}: {_redact(str(error))}", file=sys.stderr)


def _cross(session, name):
    session.step(f"tp {name} {STAND_X} {STAND_Z}")
    # The teleport's place reaches the client before the walk starts. `wait` holds the script, not this process.
    session.step("wait 1")
    y = _feet(session, name)
    session.step(f"fly {name} {WALK} walk {CROSS_X} {y} {STAND_Z}")
    handed, transferred, playing, reached = _follow(session, name)
    print("cross:", flush=True)
    for line in (handed, transferred, playing, reached):
        if line:
            print(f"  {_redact(line)}", flush=True)
    # The entity is on the east after the handoff. The headless client's own lines stay in the west log.
    _prove_placed(_East(session), name, _expected(True), "after")


def _replace_all(io, name, items):
    for index, item in enumerate(items):
        _replace(io, name, index, item)


def _replace(io, name, index, item):
    """Put one item in hotbar.N. A rejected replace names slot_source; that is a broken command, so stop."""
    start = len(io.lines)
    io.step(f"console item replace entity {name} hotbar.{index} with {item} 1")
    _rejected(io.lines[start:], io.Failure)


def _rejected(lines, failure):
    for text in lines:
        if "Can't find element" in text:
            raise failure(f"the replace was rejected: {_redact(text)}")


def _data_get(name, index):
    return f"console data get entity {name} Inventory[{{Slot:{index}b}}]"


def _prove(io, name, expected, label):
    """Data-get hotbar.0 through hotbar.8 and require each System chat to name that item."""
    bad = None
    for index, item in enumerate(expected):
        text, got = _read(io, name, index)
        print(f"{label} hotbar.{index}: {_redact(text)}", flush=True)
        if got is None:
            raise io.Failure(f"hotbar.{index} {label}: the player was not there: {_redact(text)}")
        if got != item and bad is None:
            bad = (index, got, item, text)
    if bad is not None:
        index, got, item, text = bad
        raise io.Failure(f"hotbar.{index} {label} is {got or 'empty'}, expected {item}: {_redact(text)}")


def _prove_placed(io, name, expected, label):
    """The east server may still be placing the player. An absent player is tried again; a wrong item is not."""
    deadline = time.time() + 25
    while True:
        try:
            return _prove(io, name, expected, label)
        except io.Failure as error:
            if "the player was not there" not in str(error) or time.time() >= deadline:
                raise


def _read(io, name, index):
    io.step(_data_get(name, index))
    try:
        return _collect(io, index)
    except io.Failure as error:
        extra = io._evidence() if hasattr(io, "_evidence") else io.evidence() if hasattr(io, "evidence") else ""
        raise io.Failure(str(error) + extra) from error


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


def _follow(session, name):
    """The transfer, the login on the far side, and the walk arriving at x = 2012. Any order."""
    handed = transferred = playing = reached = None
    deadline = time.time() + 120
    while time.time() < deadline:
        session.pull()
        while session.mark < len(session.lines):
            text = session.lines[session.mark]
            session.mark += 1
            if handed is None and f" {name} crossed into " in text:
                handed = text
            if transferred is None and f"Headless client {name}: transferred to " in text:
                transferred = text
            elif transferred is not None and playing is None and f"Headless client {name}: playing on " in text:
                playing = text
            if reached is None and f"Headless client {name} reached {CROSS_X} " in text:
                reached = text
        relay = handed is not None and "handed on" in handed
        packet = transferred is not None and playing is not None
        if reached and (relay or packet):
            return handed, transferred, playing, reached
        time.sleep(0.4)
    missing = []
    if not reached:
        missing.append(f"reached x={CROSS_X}")
    if not (handed is not None and "handed on" in handed) and not transferred:
        missing.append("handed on or transferred")
    if transferred and not playing:
        missing.append("playing after the transfer")
    raise session.Failure(f"{name} did not finish the cross ({', '.join(missing)})" + session._evidence())


def _collect(io, index):
    """The next data-get of this hotbar index, and the item id it printed ('' when that index is empty)."""
    blob = None
    started = None
    deadline = time.time() + 30
    while time.time() < deadline:
        io.pull()
        while io.mark < len(io.lines):
            text = io.lines[io.mark]
            io.mark += 1
            if "Can't find element" in text:
                raise io.Failure(f"the replace was rejected: {_redact(text)}")
            if "Server script:" in text and text.rstrip().endswith("failed"):
                raise io.Failure(f"the read failed: {_redact(text)}")
            if blob is None:
                if "System chat:" in text and ("No entity was found" in text or "No player was found" in text):
                    return text, None
                if "System chat:" in text and "has the following entity data:" in text:
                    blob = text
                    started = io.mark - 1
                    if _closed(blob):
                        return blob, _item(blob, index)
                elif _empty(text, index):
                    return text, ""
            else:
                blob += "\n" + text
                if _closed(blob) or io.mark - started > 30:
                    return blob, _item(blob, index)
        time.sleep(0.4)
    raise io.Failure(f"the server did not print hotbar.{index}")


def _closed(blob):
    return "{" in blob and blob.count("{") == blob.count("}")


def _empty(text, index):
    compact = text.replace(" ", "")
    return "System chat:" in text and f"Slot:{index}b" in compact and (
        "Found no elements matching" in text or "tag doesn't exist" in text or "Can't get" in text)


def _item(blob, index):
    """The id in a data-get of this hotbar index, or '' when the text is about something else."""
    if not re.search(rf"Slot:\s*{index}b\b", blob):
        return ""
    match = re.search(r'id:\s*"([^"]+)"', blob)
    return match.group(1) if match else ""


class _East:
    """The east server's own log and script, through the same Reach the west side uses."""

    def __init__(self, session):
        self.session = session
        self.Failure = session.Failure
        self.reach = Reach(session.reach.run, {}, log=EAST_LOG, steps=EAST_STEPS)
        self.server = session.east
        # Clear the east file before its first step, so the last run's unread steps are not still in it.
        problem = isolate_steps(self.reach, [self.server])
        if problem:
            raise self.Failure(_redact(problem))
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
                if "Can't find element" in text:
                    raise self.Failure(f"the replace was rejected: {_redact(text)}")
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
