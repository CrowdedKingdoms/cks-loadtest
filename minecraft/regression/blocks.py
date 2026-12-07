"""One Seam player places blocks on each side of the line, and both servers still have them.

The line is block x = 2000. The saved place is x = 1900, y = 100, z = -30, so the login itself does not hand them
across. A login at world spawn (about x = -4.5, z = 8.5) is not that place: the run requires x around 1900 and z
around -30. A version-0 record is null, so relocate does not move them and the log has no `Faults: … record reads
them at` line. The run then teleports to x = 1990, z = -30 before any forceload or setblock, and requires that
stand. Two blocks go on the west, strictly west of the line, and two on the east, strictly east of it. Their y is
the feet y `show` reports at that confirmed place, not a fixed y of 100. z is -26 and -34, off the walk at z = -30,
so the player does not stand in them.

    west  1996 <feet> -26  minecraft:stone
    west  1998 <feet> -34  minecraft:cobblestone
    east  2002 <feet> -26  minecraft:oak_planks
    east  2004 <feet> -34  minecraft:glass

The running dev jar has no setblock script step. ServerScript's `console` runs a command as the server console, and
the result is written to that server's logs/latest.log as `System chat:`. The jar logs `Changed the block at <x>,
<y>, <z>` when a setblock changes the column, and `Could not set the block` when it does not. Before the intended
block is placed, the column is set to air. `Changed the block` on that step means it was cleared. `Could not set
the block` on the air step is success only when a follow-up `execute if block` of air logs `Test passed`, because
the column was already empty. Any other result fails the run. The placement then still requires `Changed the block
at <x>, <y>, <z>`. If that setblock returns `Could not set the block`, the spot moves a few blocks in z: same y,
same side of x = 2000, not on the walk at z = -30, and not on another of the four spots. The block is placed on
that column. Every later check uses the coordinates that were actually placed. A read is `console execute if block
<x> <y> <z> <block>`. The jar logs `Test passed` when that spot is that block, and `Test failed` when it is
missing, air, or a different type. `console forceload` loads the chunk first: setblock and execute if block both
refuse a position that is not loaded. `No chunks were marked for force loading` means those chunks were already
marked. That is success only when a follow-up `forceload query` at each column says the chunk is marked for force
loading. On cleanup, `No chunks were removed` is success only when a query says the chunk is no longer marked.

The client logs in on loopback 25565 and keeps running inside the west process, so its lines stay in the west log.
On this pair the cross is a relay handoff (`crossed into`, `handed on`, `by the relay`). The client is not sent a
transfer packet, so the run does not look for `transferred to` or a second `playing on`. The walk is the same one
`move` makes: `tp` to x = 1990, z = -30, then `fly` at 0.2158 to x = 2012, then `fly` back to x = 1990. It fails
if, during either walk, the west log shows `Headless client <name>: disconnected:`, or either log shows
`<name> moved too quickly!` or `<name> moved wrongly!`.

After both crossings, each of the four spots must still be the block that was placed, on the west server and on the
east server, at the coordinates that were actually placed. Cleanup runs only after that. Each block is removed on
the server that placed it (`console setblock <x> <y> <z> minecraft:air`), and then each of those spots must be air
on both servers. A spot that is air where it was removed and still the placed block on the other server fails the
run. That failure is raised. It is not caught, logged, and left behind. The player's `quit` is sent only after the
empty-spot checks.

Steps before the player is on the east go to /opt/mc/p4/steps.txt and are read from /opt/mc/p4/logs/latest.log.
The east read and the east placements use /opt/mc/p5/steps.txt and /opt/mc/p5/logs/latest.log. Mesh callers still
use /opt/mc-mesh/server.log and /opt/mc-mesh/steps.txt. This test prints no pass line of its own: the command's
result is whether those log lines were there.
"""

import re
import subprocess
import sys
import time

from scenario import Reach, isolate_steps

PORT = 25565
# The line is block x = 2000. East's range starts at overworld chunk x 125, which is this block.
LINE = 2000
STAND_X = 1990
STAND_Z = -30
# The saved place relocate asks for. y here is only that request. The blocks use the feet y `show` reports.
RELOCATE_X = 1900
GROUND_Y = 100
CROSS_X = 2012
# How far a logged position may sit from the block we asked for. `tp` to 1990 -30 was logged at
# 1990.500 70.000 -29.500. World spawn is about -4.5, 8.5, which is not near either spot.
NEAR = 2
# Off the walk at z = -30. The block y is filled in once `show` has reported the feet.
NEAR_Z = -26
FAR_Z = -34
# Blocks a tick, the same pace ServerScript uses for a walk.
WALK = 0.2158
# How long a copy may take to show up on the other server before that spot fails the run.
SETTLE = 25
# The east process of this pair. Its cwd is /opt/mc/p5, the same layout the west paths use for /opt/mc/p4.
EAST_LOG = "/opt/mc/p5/logs/latest.log"
EAST_STEPS = "/opt/mc/p5/steps.txt"
# (side, x, z, block). West x is strictly west of the line. East x is strictly east of it. y comes from `show`.
# First columns. A spot that still will not take the block moves a few blocks in z, and the run keeps that column.
COLUMNS = (
    ("west", 1996, NEAR_Z, "minecraft:stone"),
    ("west", 1998, FAR_Z, "minecraft:cobblestone"),
    ("east", 2002, NEAR_Z, "minecraft:oak_planks"),
    ("east", 2004, FAR_Z, "minecraft:glass"),
)
# How far a refused column may move, in z. Far enough to leave the block, near enough to stay by the seam.
SHIFT_DZ = (4, -4, 6, -6, 8, -8, 10, -10, 12, -12)
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_POS = re.compile(
    r"has the following entity data:\s*\[(-?\d+(?:\.\d+)?)d?,\s*(-?\d+(?:\.\d+)?)d?,\s*(-?\d+(?:\.\d+)?)d?\]"
)
_VERSION0 = re.compile(r"record version 0(?:\D|$)")


def _redact(text):
    return _IP.sub("[address]", text)


def _spots(y):
    """The four columns at one feet y. West first, then east, the order the run places them."""
    west = tuple((x, y, z, block) for side, x, z, block in COLUMNS if side == "west")
    east = tuple((x, y, z, block) for side, x, z, block in COLUMNS if side == "east")
    return west, east, west + east


def _near(pos, x, z):
    return abs(pos[0] - x) <= NEAR and abs(pos[2] - z) <= NEAR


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
        session.step(f"relocate {name} {RELOCATE_X} {GROUND_Y} {STAND_Z}")
        # Set before the client step is sent, so a login that times out inside that step is still quit.
        connected = True
        session.step(f"client {name} {PORT}")
        session.wait(lambda text: f"Headless client {name}: playing on " in text, 60, f"{name} did not finish logging in")
        # Stand first. forceload, setblock, and both walks wait until this returns.
        block_y = _ready(session, name)
        west_blocks, east_blocks, planned = _spots(block_y)
        for x, y, z, block in planned:
            print(f"block: {block} at {x} {y} {z}", flush=True)
        # Originals stay reserved so a shift cannot land on another spot, including one not placed yet.
        reserved = {(x, z) for x, _, z, _ in planned}
        _forceload(session, west_blocks, False)
        west_blocks = _place_side(session, west_blocks, reserved)
        y = _cross_east(session, east, name)
        east_blocks = _on_east(session, east, name, east_blocks, reserved)
        _cross_west(session, east, name, y)
        placed = west_blocks + east_blocks
        _prove_all(session, east, placed)
        # Only after every placed block has been seen on both servers. A miss here raises; nothing catches it.
        _cleanup(session, east, west_blocks, east_blocks, placed)
    finally:
        if connected:
            try:
                session.step(f"quit {name}")
            except Exception as error:
                print(f"could not quit {name}: {_redact(str(error))}", file=sys.stderr)


def _cross_east(session, east, name):
    """tp near the line, then fly to x = 2012. The relay handoff is in the west log: this server hands them on."""
    session.step(f"tp {name} {STAND_X} {STAND_Z}")
    # The teleport's place reaches the client before the walk starts. `wait` holds the script, not this process.
    session.step("wait 1")
    y = _feet(session, name)
    east.note()
    walk_from = len(session.lines)
    session.step(f"fly {name} {WALK} walk {CROSS_X} {y} {STAND_Z}")
    handed, reached, arrived = _follow_east(session, east, name, walk_from)
    print("cross east:", flush=True)
    for line in (handed, reached, arrived):
        print(f"  {_redact(line)}", flush=True)
    _reject_walk(session, east, name, walk_from)
    return y


def _on_east(session, east, name, spots, reserved):
    """The player is on the east. Clear that side's step file, then place the two east blocks.

    The returned columns are the ones that actually changed. A later read uses those, not the first guess.
    """
    problem = isolate_steps(east.reach, [east.server])
    if problem:
        raise session.Failure(_redact(problem))
    _require_side(east, name, "east", True)
    _forceload(east, spots, False)
    return _place_side(east, spots, reserved)


def _cross_west(session, east, name, y):
    """Fly back to x = 1990. The east server is the one handing them on, so the relay line is in the east log."""
    east.note()
    walk_from = len(session.lines)
    session.step(f"fly {name} {WALK} walk {STAND_X} {y} {STAND_Z}")
    handed, reached, arrived = _follow_west(session, east, name, walk_from)
    print("cross west:", flush=True)
    for line in (handed, reached, arrived):
        print(f"  {_redact(line)}", flush=True)
    _reject_walk(session, east, name, walk_from)


def _follow_east(session, east, name, walk_from):
    """The west relay handoff, the walk arriving at x = 2012, and the east server placing the player. Any order."""
    return _follow(session, east, name, walk_from, session.lines, east.lines, CROSS_X, "east")


def _follow_west(session, east, name, walk_from):
    """The east relay handoff, the walk arriving at x = 1990, and the west server placing the player. Any order."""
    return _follow(session, east, name, walk_from, east.lines, session.lines, STAND_X, "west")


def _follow(session, east, name, walk_from, hand_lines, arrive_lines, x, side):
    handed = reached = arrived = None
    deadline = time.time() + 120
    while time.time() < deadline:
        _reject_walk(session, east, name, walk_from)
        session.pull()
        east.pull()
        # The client keeps running in the west process, so `reached` is always in the west log. The relay line is on
        # the server they are leaving. `plays on (transferred` is on the server that places them.
        west_new = session.lines[walk_from:]
        leaving = west_new if hand_lines is session.lines else east.lines
        placing = west_new if arrive_lines is session.lines else east.lines
        for text in leaving:
            if handed is None and f" {name} crossed into " in text and "handed on" in text and "by the relay" in text:
                handed = text
        for text in west_new:
            if reached is None and f"Headless client {name} reached {x} " in text:
                reached = text
        if arrived is None:
            arrived = _arrived(placing, name)
        if handed and reached and arrived:
            _reject_walk(session, east, name, walk_from)
            return handed, reached, arrived
        time.sleep(0.4)
    missing = []
    if not handed:
        missing.append("crossed into and handed on by the relay")
    if not reached:
        missing.append(f"reached x={x}")
    if not arrived:
        missing.append(f"plays on (transferred) on the {side}")
    raise session.Failure(f"{name} did not finish the cross ({', '.join(missing)})" + session._evidence())


def _arrived(lines, name):
    """The server's own line when a handed-on player is placed. `joined` is a fresh login, not this cross."""
    want = f"Crowded Kingdoms cluster: {name} plays on "
    for text in lines:
        if want in text and "(transferred" in text:
            return text
    return None


def _prove_all(session, east, spots):
    """Both servers, all four coordinates, the type that was placed. A miss on either side fails the run."""
    _forceload(session, spots, False)
    _forceload(east, spots, False)
    for io, label in ((session, "west"), (east, "east")):
        for x, y, z, block in spots:
            _holds(io, x, y, z, block, f"{block} at {x} {y} {z} on the {label}")


def _cleanup(session, east, west_blocks, east_blocks, placed):
    """Remove each placed block on the server that placed it, then require air at that spot on both servers.

    A block that is gone where it was removed and still present on the other server raises, the same as a placement
    that did not stick. The caller does not catch this.
    """
    for spot in west_blocks:
        _remove(session, spot)
    for spot in east_blocks:
        _remove(east, spot)
    for io, label in ((session, "west"), (east, "east")):
        for x, y, z, block in placed:
            _holds(io, x, y, z, "minecraft:air", f"{block} at {x} {y} {z} still on the {label} after removal")
    _forceload(session, placed, True)
    _forceload(east, placed, True)


def _place_side(io, spots, reserved):
    """Place each column. One that still will not change moves in z. The caller keeps what this returns."""
    placed = []
    for spot in spots:
        actual = _place(io, spot, reserved)
        reserved.add((actual[0], actual[2]))
        placed.append(actual)
    return tuple(placed)


def _place(io, spot, reserved):
    """Clear the column, place the block, and return the coordinates that changed.

    The same y, on this x. A shift stays off the walk and off every reserved column. Each spot does this on its
    own, so one refused column does not move the other three.
    """
    x, y, z, block = spot
    if _put(io, x, y, z, block):
        return (x, y, z, block)
    for nz in _shift_zs(x, z, reserved):
        print(f"could not place {block} at {x} {y} {z}; trying {x} {y} {nz}", flush=True)
        _forceload(io, ((x, y, nz, block),), False)
        if _put(io, x, y, nz, block):
            return (x, y, nz, block)
    raise io.Failure(f"did not place {block} at {x} {y} {z} or a nearby column: Could not set the block")


def _put(io, x, y, z, block):
    """Clear this column, then set the block. False only when the block itself still will not change.

    An air step that returns `Could not set the block` is success when the column is already air. Any other result
    of that step fails the run. `That position is not loaded` fails the run here too.
    """
    _clear_column(io, x, y, z)
    phrase = f"Changed the block at {x}, {y}, {z}"
    text = _console(io, f"console setblock {x} {y} {z} {block}", (phrase, "Could not set the block"),
                    ("That position is not loaded",),
                    f"did not place {block} at {x} {y} {z}")
    if phrase in text:
        print(f"placed {block} at {x} {y} {z}: {_redact(text)}", flush=True)
        return True
    if "Could not set the block" in text:
        print(f"did not change {block} at {x} {y} {z}: {_redact(text)}", flush=True)
        return False
    raise io.Failure(f"did not place {block} at {x} {y} {z}: {_redact(text)}")


def _clear_column(io, x, y, z):
    """Set the column to air. Already-air counts only when `execute if block` logs `Test passed`."""
    phrase = f"Changed the block at {x}, {y}, {z}"
    text = _console(io, f"console setblock {x} {y} {z} minecraft:air", (phrase, "Could not set the block"),
                    ("That position is not loaded",),
                    f"did not clear {x} {y} {z}")
    if phrase in text:
        print(f"cleared {x} {y} {z}: {_redact(text)}", flush=True)
        return
    if "Could not set the block" not in text:
        raise io.Failure(f"did not clear {x} {y} {z}: {_redact(text)}")
    check = _console(io, f"console execute if block {x} {y} {z} minecraft:air",
                     ("Test passed", "Test failed"),
                     ("That position is not loaded",),
                     f"did not read air at {x} {y} {z}")
    if "Test passed" in check:
        print(f"already air at {x} {y} {z}: {_redact(check)}", flush=True)
        return
    raise io.Failure(f"did not clear {x} {y} {z}: {_redact(text)}; {_redact(check)}")


def _shift_zs(x, z, reserved):
    """Nearby z for this x. Off the walk and off every other spot. x stays, so the side of the line stays."""
    if x == LINE:
        return []
    found = []
    for dz in SHIFT_DZ:
        nz = z + dz
        if nz == STAND_Z or (x, nz) in reserved:
            continue
        found.append(nz)
    return found


def _remove(io, spot):
    x, y, z, block = spot
    phrase = f"Changed the block at {x}, {y}, {z}"
    text = _console(io, f"console setblock {x} {y} {z} minecraft:air", (phrase,),
                    ("Could not set the block", "That position is not loaded"),
                    f"did not remove {block} at {x} {y} {z}")
    print(f"removed {block} at {x} {y} {z}: {_redact(text)}", flush=True)


def _forceload(io, spots, remove):
    """Load or drop the columns' chunks. An already-loaded add, or an already-clear remove, needs a query per column."""
    xs = [spot[0] for spot in spots]
    zs = [spot[2] for spot in spots]
    x1, x2 = min(xs), max(xs)
    z1, z2 = min(zs), max(zs)
    verb = "remove" if remove else "add"
    if remove:
        goods, noop = ("Unmarked", "No chunks were removed"), "No chunks were removed"
    else:
        goods, noop = ("force loaded", "No chunks were marked"), "No chunks were marked"
    text = _console(io, f"console forceload {verb} {x1} {z1} {x2} {z2}", goods, ("Too many chunks",),
                    f"forceload {verb} {x1} {z1} {x2} {z2} did not stick")
    print(f"forceload {verb} {x1} {z1} {x2} {z2}: {_redact(text)}", flush=True)
    if noop in text:
        for x, y, z, block in spots:
            _forceload_column(io, x, z, marked=not remove)


def _forceload_column(io, x, z, marked):
    """One column. A no-op add is real only when the query says marked; a no-op remove only when it says not."""
    text = _console(io, f"console forceload query {x} {z}", ("marked for force loading",), (),
                    f"forceload query {x} {z} did not answer")
    not_marked = "not marked for force loading" in text
    is_marked = "marked for force loading" in text and not not_marked
    if marked and not is_marked:
        raise io.Failure(f"forceload query {x} {z} did not show the chunk marked: {_redact(text)}")
    if not marked and not not_marked:
        raise io.Failure(f"forceload query {x} {z} still shows the chunk marked: {_redact(text)}")
    print(f"forceload query {x} {z}: {_redact(text)}", flush=True)


def _holds(io, x, y, z, block, why):
    """`execute if block` at that exact spot. `Test failed` is tried again until the copy can arrive, then raised."""
    command = f"console execute if block {x} {y} {z} {block}"
    deadline = time.time() + SETTLE
    last = ""
    while True:
        text = _console(io, command, ("Test passed", "Test failed"), ("That position is not loaded",), why)
        last = text
        if "Test passed" in text:
            print(f"{why}: {_redact(text)}", flush=True)
            return
        if time.time() >= deadline:
            raise io.Failure(f"{why}: {_redact(last)}")
        time.sleep(0.8)


def _console(io, command, goods, bads, description):
    """The next System chat for this console command. A failure phrase, or no success phrase, raises."""
    start = len(io.lines)
    io.step(command)
    deadline = time.time() + 20
    while time.time() < deadline:
        io.pull()
        for text in io.lines[start:]:
            if "Server script:" in text and text.rstrip().endswith("failed"):
                raise io.Failure(f"failed: {_redact(text)}" + _extra(io))
            if "System chat:" not in text:
                continue
            for bad in bads:
                if bad in text:
                    raise io.Failure(f"{description}: {_redact(text)}")
            for good in goods:
                if good in text:
                    return text
        time.sleep(0.4)
    raise io.Failure(description + _extra(io))


def _ready(session, name):
    """Confirm the stand, then the feet y the four columns use. Nothing is placed before this returns.

    Relocate to 1900 -30 counts when the player is there. A version-0 record is null, so that relocate is ignored
    and there is no Faults line: teleport to the seam stand the way `move` does, and require that position.
    World spawn fails both of those checks.
    """
    text, pos = _read_pos(session, name)
    print(f"west position: {_redact(text)}", flush=True)
    if pos is not None and _near(pos, RELOCATE_X, STAND_Z) and pos[0] < LINE:
        print(f"relocate stand confirmed at x={pos[0]} z={pos[2]}", flush=True)
    else:
        version0, faults = _record_lines(session, name)
        if not version0 and faults is not None:
            where = "missing" if pos is None else f"x={pos[0]} z={pos[2]}"
            raise session.Failure(
                f"{name} is at {where}, not near the relocate target {RELOCATE_X} {STAND_Z}: {_redact(text)}")
        why = "record version 0" if version0 else "no Faults record line"
        print(f"{why}: tp {name} {STAND_X} {STAND_Z}", flush=True)
        session.step(f"tp {name} {STAND_X} {STAND_Z}")
        session.step("wait 1")
        text, pos = _read_pos(session, name)
        print(f"stand position: {_redact(text)}", flush=True)
        if pos is None or not _near(pos, STAND_X, STAND_Z) or pos[0] >= LINE:
            where = "missing" if pos is None else f"x={pos[0]} z={pos[2]}"
            raise session.Failure(
                f"{name} is at {where} after tp, not at the stand {STAND_X} {STAND_Z}: {_redact(text)}")
        print(f"stand confirmed at x={pos[0]} z={pos[2]}", flush=True)
    raw = _feet(session, name)
    y = int(round(float(raw)))
    print(f"block y: {y}", flush=True)
    return y


def _record_lines(session, name):
    """Whether this login logged record version 0, and the Faults line when relocate was read into the record."""
    session.pull()
    version0 = False
    faults = None
    for text in session.lines:
        if name not in text:
            continue
        if _VERSION0.search(text):
            version0 = True
            print(f"record: {_redact(text)}", flush=True)
        if f"Faults: {name}'s record reads them at " in text:
            faults = text
            print(f"record: {_redact(text)}", flush=True)
    return version0, faults


def _require_side(io, name, label, east_of):
    """System chat from `data get entity <name> Pos`, on the side of the line this half of the run needs."""
    text, pos = _read_pos(io, name)
    print(f"{label} position: {_redact(text)}", flush=True)
    if pos is None:
        raise io.Failure(f"{name} was not on the {label} server: {_redact(text)}")
    if east_of and pos[0] <= LINE:
        raise io.Failure(
            f"{name} is on the east server at x={pos[0]}, not east of the line at {LINE}: {_redact(text)}")
    if not east_of and pos[0] >= LINE:
        raise io.Failure(
            f"{name} is at x={pos[0]} before the cross, not west of the line at {LINE}: {_redact(text)}")


def _reject_walk(session, east, name, walk_from):
    """A disconnect or a rejected move during the walk. Checked before any later step, and before the quit."""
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
    raise io.Failure(f"the server did not print {name}'s position" + _extra(io))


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


def _extra(io):
    if hasattr(io, "_evidence"):
        return io._evidence()
    if hasattr(io, "evidence"):
        return io.evidence()
    return ""


class _East:
    """The east server's own log and script, through the same Reach the west side uses.

    `note` marks the log before a walk, so a rejected move during the handoff is still in what this reads.
    The step file is cleared with isolate_steps immediately before the first step this test appends there.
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


def _invariants():
    spots = [(x, z) for _, x, z, _ in COLUMNS]
    blocks = [block for _, _, _, block in COLUMNS]
    west = [row for row in COLUMNS if row[0] == "west"]
    east = [row for row in COLUMNS if row[0] == "east"]
    if len(COLUMNS) != 4 or len(set(spots)) != 4 or len(set(blocks)) != 4:
        raise RuntimeError("the four placements are not four positions and four blocks")
    if len(west) != 2 or any(x >= LINE or z == STAND_Z for _, x, z, _ in west):
        raise RuntimeError("a west block is on the line or on the walk")
    if len(east) != 2 or any(x <= LINE or z == STAND_Z for _, x, z, _ in east):
        raise RuntimeError("an east block is on the line or on the walk")
    placed = _spots(70)[2]
    if any(y != 70 for _, y, _, _ in placed) or len({spot[1] for spot in placed}) != 1:
        raise RuntimeError("the four columns do not share the feet y")
    if _near((-4.5, 107.0, 8.5), RELOCATE_X, STAND_Z) or _near((-4.5, 107.0, 8.5), STAND_X, STAND_Z):
        raise RuntimeError("world spawn counts as the relocate target or the seam stand")
    if not _near((1900.0, 100.0, -30.0), RELOCATE_X, STAND_Z):
        raise RuntimeError("the relocate target does not count as near itself")
    if not _near((1990.5, 70.0, -29.5), STAND_X, STAND_Z):
        raise RuntimeError("the seam stand show logged does not count as the stand")
    if _near((1990.5, 70.0, -29.5), RELOCATE_X, STAND_Z):
        raise RuntimeError("the seam stand counts as the relocate target")
    reserved = {(x, z) for _, x, z, _ in COLUMNS}
    for side, x, z, _ in COLUMNS:
        options = _shift_zs(x, z, reserved)
        if len(options) < 4:
            raise RuntimeError("a refused column has too few nearby columns")
        for nz in options:
            if nz == STAND_Z or (x, nz) in reserved or abs(nz - z) < 4:
                raise RuntimeError("a shifted column is on the walk, on another spot, or not a few blocks away")
            if side == "west" and x >= LINE:
                raise RuntimeError("a shifted west column is not west of the line")
            if side == "east" and x <= LINE:
                raise RuntimeError("a shifted east column is not east of the line")


_invariants()
