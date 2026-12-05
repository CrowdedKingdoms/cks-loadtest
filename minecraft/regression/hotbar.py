"""Hotbar slot 3 survives a real seam transfer.

A player on the west of the line (block x = 2000) is given brick in hotbar slot 3, then stone in that same slot.
They walk onto the east server and the headless client follows the transfer. Slot 3 must still be stone. Brick,
empty, or any other item is a failure, and the run stops there.

The running dev jar has no hotbar script step and the headless client does not log a hotbar line. What it does
have: ServerScript's `console` runs a command as the server console, and MinecraftServer.sendSystemMessage writes
that command's result to logs/latest.log as `System chat:`. `item replace` puts one item in `hotbar.3` (inventory
slot 3). `data get entity <name> Inventory[{Slot:3b}]` prints that slot; EntityDataAccessor.getPrintSuccess formats
it as `<name> has the following entity data:`. The walk is ServerScript's `fly`, which calls HeadlessClient.travel.
The client already logs in on loopback 25565 and, on ClientboundTransferPacket, logs `transferred to` and connects
to the east server.

The pair's margin is 8 blocks, so the walk ends at x = 2012, which is fully on the east. Both servers listen on
25565. Steps before the cross go to the west script file this command already passes in
(/opt/mc/p4/steps.txt), and those results are read from /opt/mc/p4/logs/latest.log. After the cross the player
is on the east, so the same data-get is appended to that server's own script (/opt/mc/p5/steps.txt) and read
from /opt/mc/p5/logs/latest.log. Mesh callers still use /opt/mc-mesh/server.log and /opt/mc-mesh/steps.txt.
"""

import re
import sys
import time

from scenario import Reach

BRICK = "minecraft:brick"
STONE = "minecraft:stone"
SLOT = 3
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


def run(session):
    name = session.player
    connected = False
    try:
        # The age answer is recorded before the login, so the gate does not hold them. The saved place is on this side
        # of the line: a login whose place is on the east is transferred at once, and that is not the cross this test
        # makes.
        session.step(f"age {name} 1990-04")
        session.step(f"relocate {name} 1900 100 {STAND_Z}")
        session.step(f"client {name} {PORT}")
        connected = True
        session.wait(lambda text: f"Headless client {name}: playing on " in text, 60, f"{name} did not finish logging in")
        _cross(session, name)
    finally:
        if connected:
            try:
                session.step(f"quit {name}")
            except Exception as error:
                print(f"could not quit {name}: {error}", file=sys.stderr)


def _cross(session, name):
    session.step(f"console clear {name}")
    _put(session, name, BRICK, "brick")
    _put(session, name, STONE, "stone")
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
    text, found = _East(session).read_slot(name, 40)
    print(f"slot: {_redact(text)}", flush=True)
    if found != STONE:
        raise session.Failure(f"hotbar slot {SLOT} after the cross is {found or 'empty'}: {_redact(text)}")


def _put(session, name, item, when):
    """Put one item in hotbar slot 3 from the console, then require data get to print it there."""
    session.step(f"console item replace entity {name} slots hotbar.{SLOT} with {item} 1")
    session.step(_data_get(name))
    text, found = _read_slot(session, 30)
    print(f"{when}: {_redact(text)}", flush=True)
    if found != item:
        raise session.Failure(f"hotbar slot {SLOT} {when} is {found or 'empty'}: {_redact(text)}")


def _data_get(name):
    return f"console data get entity {name} Inventory[{{Slot:{SLOT}b}}]"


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
        if transferred and playing and reached:
            return handed, transferred, playing, reached
        time.sleep(0.4)
    missing = []
    if not transferred:
        missing.append("transferred")
    if not playing:
        missing.append("playing after the transfer")
    if not reached:
        missing.append(f"reached x={CROSS_X}")
    raise session.Failure(f"{name} did not finish the cross ({', '.join(missing)})" + session._evidence())


def _read_slot(session, timeout):
    """The next data-get of slot 3 in the west log, and the item id it printed ('' when the slot is absent)."""
    try:
        return _collect(session.pull, session.lines, session, timeout, session.Failure)
    except session.Failure as error:
        raise session.Failure(str(error) + session._evidence()) from error


def _collect(pull, lines, cursor, timeout, failure):
    blob = None
    started = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        pull()
        while cursor.mark < len(lines):
            text = lines[cursor.mark]
            cursor.mark += 1
            if "Server script:" in text and text.rstrip().endswith("failed"):
                raise failure(f"the slot read failed: {_redact(text)}")
            if blob is None:
                if "has the following entity data:" in text and "System chat:" in text:
                    blob = text
                    started = cursor.mark - 1
                    if _closed(blob):
                        return blob, _item(blob)
                elif _empty(text):
                    return text, ""
            else:
                blob += "\n" + text
                if _closed(blob) or cursor.mark - started > 30:
                    return blob, _item(blob)
        time.sleep(0.4)
    raise failure(f"the server did not print hotbar slot {SLOT}")


def _closed(blob):
    return "{" in blob and blob.count("{") == blob.count("}")


def _empty(text):
    return "System chat:" in text and f"Inventory[{{Slot:{SLOT}b}}]" in text and (
        "tag doesn't exist" in text or "Can't get" in text)


def _item(blob):
    """The id in a data-get of slot 3, or '' when that slot is not what the text is about."""
    if not re.search(rf"Slot:\s*{SLOT}b\b", blob):
        return ""
    match = re.search(r'id:\s*"([^"]+)"', blob)
    return match.group(1) if match else ""


class _East:
    """The east server's own log and script, through the same Reach the west side uses."""

    def __init__(self, session):
        self.session = session
        self.reach = Reach(session.reach.run, {}, log=EAST_LOG, steps=EAST_STEPS)
        self.server = session.east
        self.offset = self._size()
        self.pending = ""
        self.lines = []
        self.mark = 0

    def _size(self):
        try:
            return self.reach.log_size(self.server)
        except RuntimeError as error:
            raise self.session.Failure(_redact(str(error))) from error

    def pull(self):
        try:
            chunk = self.reach.log_from(self.server, self.offset, 2_000_000)
        except RuntimeError as error:
            raise self.session.Failure(_redact(str(error))) from error
        if not chunk:
            return
        self.offset += len(chunk)
        self.pending += chunk.decode(errors="replace")
        parts = self.pending.split("\n")
        self.pending = parts.pop()
        self.lines.extend(parts)

    def read_slot(self, name, timeout):
        command = _data_get(name)
        try:
            self.reach.append(self.server, command + "\n")
        except RuntimeError as error:
            raise self.session.Failure(_redact(str(error))) from error
        try:
            return _collect(self.pull, self.lines, self, timeout, self.session.Failure)
        except self.session.Failure as error:
            recent = "\n".join(_redact(line) for line in self.lines[-12:])
            extra = "\n" + recent if recent else ""
            raise self.session.Failure(str(error) + extra) from error
