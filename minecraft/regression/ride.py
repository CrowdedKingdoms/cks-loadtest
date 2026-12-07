"""One Seam player rides a horse from the west server onto the east server and is still on it.

The saved place is west of the line (block x = 2000), so the login itself does not hand them across. With no
`--player`, each run uses `fresh_player()` (`Seam` plus eight hex digits), a name that has no cluster record and no
saved horse. A brand-new player has record version 0. Faults.relocated ignores relocate for that record, and there
is no Faults line, so they log in at world spawn (about -4.5, 107, 8.5). That is still west of the line, so an
x < 2000 check is not enough. When the login is not near x = 1900 and z = -30, `tp` puts them at x = 1990, z = -30,
the stand `move` uses. The run requires that stand before `mount`.

`mount <name> minecraft:horse saddle tame` is the jar's mount step: the horse is created at the player's feet,
saddled and tamed, and they are seated. The dev scenarios name the type `minecraft:horse` and then `fly … ride`.
`fly` rides them at 0.2158 blocks a tick to x = 2012. No blocks are placed, and this run does not send forceload.

The client logs in on loopback 25565 and keeps running inside the west process, so its lines stay in the west log.
On this pair the cross is a relay handoff: the west log says they crossed into the east, riding a minecraft:horse,
and were handed on by the relay. The east log says they play on, transferred, with the vehicle they rode.

The run is a pass when those lines are in the logs and `things minecraft:horse` shows that horse's UUID with
`riders: <name>` on the east only. It fails if, during the ride, the west log shows `Headless client <name>:
disconnected:`, or either log shows `<name> moved too quickly!` or `<name> moved wrongly!`, or `could not get on
the`, or they arrive on foot (the east line lacks the vehicle, or a log says `arrive on foot`), or that horse
UUID is still on the west. `things` only lists loaded horses, so it can say 0 on both servers while a named
player's record still has the horse (`with the vehicle they rode`). That login is `startRiding`, and the seat is
wherever the horse was. `getoff` dismounts them, `console data remove entity <name> RootVehicle` drops the saved
seat, and `console kill <uuid>` runs on both servers for that horse only. The UUID is one `things` lists with
`riders: <name>`, or the vehicle from this run's `with the vehicle they rode` / startRiding login (this jar puts
it on the following `view <name> … horse:<uuid>@` line, not on the phrase itself). `quit` saves the record
without the horse. `relocate` is sent again, and the login the stand check reads is the next one. A fresh name
has no record, so it logs in once. Before that login, that horse is removed the same way, and `things` must then
omit it on both sides. A horse with no rider, or another rider, does not fail the run. `kill @e[type=minecraft:horse]`
is not that removal: it leaves seam stand-ins that `things` still lists, and those are not this mount. After the
checks, the same dismount and kill run, and then `quit` is sent.

Steps before the cross go to /opt/mc/p4/steps.txt and are read from /opt/mc/p4/logs/latest.log. The east read
uses /opt/mc/p5/steps.txt and /opt/mc/p5/logs/latest.log. Mesh callers still use /opt/mc-mesh/server.log and
/opt/mc-mesh/steps.txt. This test prints no pass line of its own: the command's result is whether those log
lines were there.
"""

import re
import secrets
import subprocess
import sys
import time

from scenario import Reach, isolate_steps

PORT = 25565
# The line is block x = 2000. Stand just west of it, then ride far enough that the margin hands the player east.
LINE = 2000
STAND_X = 1990
STAND_Z = -30
# The saved place relocate asks for. A version-0 record never lands here.
RELOCATE_X = 1900
GROUND_Y = 100
CROSS_X = 2012
# How far a logged position may sit from the block we asked for. `tp` to 1990 -30 was logged at
# 1990.500 70.000 -29.500. World spawn is about -4.5, 8.5, which is not near either spot.
NEAR = 2
# Blocks a tick, the same pace ServerScript uses for a walk.
WALK = 0.2158
# How long the horse may take to leave the west and show up under the rider on the east.
SETTLE = 20
# The leave save is a CK write after `quit` returns. The next login must not read the old seat.
SAVE_WAIT = 5
# The east process of this pair. Its cwd is /opt/mc/p5, the same layout the west paths use for /opt/mc/p4.
EAST_LOG = "/opt/mc/p5/logs/latest.log"
EAST_STEPS = "/opt/mc/p5/steps.txt"
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_POS = re.compile(
    r"has the following entity data:\s*\[(-?\d+(?:\.\d+)?)d?,\s*(-?\d+(?:\.\d+)?)d?,\s*(-?\d+(?:\.\d+)?)d?\]"
)
_VERSION0 = re.compile(r"record version 0(?:\D|$)")
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_HORSE = re.compile(
    r"Server script: thing minecraft:horse "
    rf"({_UUID}) "
    r".*; riders: ([^;]*);"
)
# `view <name> after horse:<uuid>@1`. Not the stand-in line, which is `standin minecraft:horse <uuid> on …`.
_RIDDEN = re.compile(rf"horse:({_UUID})@")
_UUID_ON_LINE = re.compile(_UUID)


def _redact(text):
    return _IP.sub("[address]", text)


def _near(pos, x, z):
    return abs(pos[0] - x) <= NEAR and abs(pos[2] - z) <= NEAR


def fresh_player():
    """A Seam name this run has never logged in as: no cluster record and no saved horse.

    Eight hex digits keeps it inside Seam plus 1–12 letters, digits, or underscores.
    """
    name = "Seam" + secrets.token_hex(4)
    if re.fullmatch(r"Seam[A-Za-z0-9_]{1,12}", name) is None:
        raise RuntimeError("the generated ride player is not a Seam name")
    return name


def run(session):
    name = session.player
    connected = False
    # An earlier run's unread steps would hold this run up or play into it. Clear the west file before the first step.
    problem = isolate_steps(session.reach, [session.west])
    if problem:
        raise session.Failure(_redact(problem))
    east = _East(session)
    # The horse from the last pass is on the east. Clear that step file too, before this run appends a kill there.
    problem = isolate_steps(east.reach, [east.server])
    if problem:
        raise session.Failure(_redact(problem))
    east.note()
    try:
        # This player's loaded horse, when this run can already name it. The saved seat is not loaded until login.
        _clear_horses(session, east, name)
        # Drop a client left from an earlier run. The saved place is on this side of the line: a login whose place
        # is on the east is transferred at once, and that is not the cross this test makes.
        session.step(f"quit {name}")
        session.step(f"age {name} 1990-04")
        session.step(f"relocate {name} {RELOCATE_X} {GROUND_Y} {STAND_Z}")
        # Set before the client step is sent, so a login that times out inside that step is still quit.
        connected = True
        west_from = len(session.lines)
        east_from = len(east.lines)
        session.step(f"client {name} {PORT}")
        session.wait(lambda text: f"Headless client {name}: playing on " in text, 60, f"{name} did not finish logging in")
        if _restored_vehicle(session, east, name, west_from, east_from):
            # This login already startRiding. Take the seat out of the record, then log in again for the stand.
            try:
                _release_ride(session, east, name)
                _clear_horses(session, east, name)
            finally:
                try:
                    session.step(f"quit {name}")
                except Exception as error:
                    print(f"could not quit {name}: {_redact(str(error))}", file=sys.stderr)
                connected = False
            # `quit` captures the player and saves that to CK after this step returns. relocate only
            # moves Pos on the next read, so the read has to be the record this quit saved.
            session.step(f"wait {SAVE_WAIT}")
            session.step(f"relocate {name} {RELOCATE_X} {GROUND_Y} {STAND_Z}")
            connected = True
            west_from = len(session.lines)
            east_from = len(east.lines)
            session.step(f"client {name} {PORT}")
            session.wait(lambda text: f"Headless client {name}: playing on " in text, 60, f"{name} did not finish logging in")
            if _restored_vehicle(session, east, name, west_from, east_from):
                raise session.Failure(f"{name} logged in with the vehicle they rode")
        y = _stand(session, name)
        mount_from = len(session.lines)
        # The horse is created at their feet. saddle and tame are the gear the dev horse scenario gives a mount.
        session.step(f"mount {name} minecraft:horse saddle tame")
        _reject_mount(session, name, mount_from)
        session.step(f"?riding {name} minecraft:horse")
        _require_riding(session, name)
        # The seat reaches the client before the ride starts. `wait` holds the script, not this process.
        session.step("wait 1")
        east.note()
        walk_from = len(session.lines)
        session.step(f"fly {name} {WALK} ride {CROSS_X} {y} {STAND_Z}")
        handed, reached, arrived = _follow(session, east, name, walk_from)
        print("cross:", flush=True)
        for line in (handed, reached, arrived):
            print(f"  {_redact(line)}", flush=True)
        _horse(session, east, name, walk_from)
    finally:
        cleanup_error = None
        if connected:
            try:
                # The horse this run mounted is still on the east under the rider. Take them off it, drop the
                # saved seat, and kill it before quit, so the next login is not seated on it.
                _release_ride(session, east, name)
                _clear_horses(session, east, name)
            except Exception as error:
                cleanup_error = error
            try:
                session.step(f"quit {name}")
            except Exception as error:
                print(f"could not quit {name}: {_redact(str(error))}", file=sys.stderr)
        if cleanup_error is not None and sys.exc_info()[1] is None:
            raise cleanup_error
        if cleanup_error is not None:
            print(f"could not remove the horse: {_redact(str(cleanup_error))}", file=sys.stderr)


def _stand(session, name):
    """Be at x = 1990, z = -30 before mount, and return the feet y `show` logs there.

    Relocate to 1900 -30 counts when the player is there. A version-0 record is null, so that relocate is ignored
    and there is no Faults line: teleport to the seam stand. Either way the horse is mounted at that stand, so a
    login that did land on the relocate target is teleported there before mount. World spawn fails both checks.
    """
    text, pos = _read_pos(session, name)
    print(f"west position: {_redact(text)}", flush=True)
    if pos is not None and _near(pos, RELOCATE_X, STAND_Z) and pos[0] < LINE:
        print(f"relocate stand confirmed at x={pos[0]} z={pos[2]}", flush=True)
    else:
        pos = _from_spawn(session, name, text, pos)
    if pos is None or not _near(pos, STAND_X, STAND_Z) or pos[0] >= LINE:
        print(f"tp {name} {STAND_X} {STAND_Z}", flush=True)
        session.step(f"tp {name} {STAND_X} {STAND_Z}")
        session.step("wait 1")
        text, pos = _read_pos(session, name)
        print(f"stand position: {_redact(text)}", flush=True)
        if pos is None or not _near(pos, STAND_X, STAND_Z) or pos[0] >= LINE:
            where = "missing" if pos is None else f"x={pos[0]} z={pos[2]}"
            raise session.Failure(
                f"{name} is at {where} after tp, not at the stand {STAND_X} {STAND_Z}: {_redact(text)}")
    print(f"stand confirmed at x={pos[0]} z={pos[2]}", flush=True)
    return _feet(session, name)


def _from_spawn(session, name, text, pos):
    """Teleport a login that ignored relocate. A record that was relocated and is still in the wrong place fails."""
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
    return pos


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


def _follow(session, east, name, walk_from):
    """The relay handoff while riding, the ride arriving at x = 2012, and the east server placing them with the horse."""
    handed = reached = arrived = None
    deadline = time.time() + 120
    while time.time() < deadline:
        _reject_ride(session, east, name, walk_from)
        session.pull()
        east.pull()
        for text in session.lines[walk_from:]:
            if handed is None and f"Crowded Kingdoms cluster: {name} (riding a minecraft:horse) crossed into " in text \
                    and "handed on" in text and "by the relay" in text:
                handed = text
            if reached is None and f"Headless client {name} reached {CROSS_X} " in text:
                reached = text
        kind, arrived_line = _arrival(east.lines, name)
        if kind == "foot":
            raise session.Failure(f"{name} arrived on foot: {_redact(arrived_line)}")
        if kind == "rode":
            arrived = arrived_line
        if handed and reached and arrived:
            _reject_ride(session, east, name, walk_from)
            return handed, reached, arrived
        time.sleep(0.4)
    missing = []
    if not handed:
        missing.append("riding a minecraft:horse, crossed into, handed on by the relay")
    if not reached:
        missing.append(f"reached x={CROSS_X}")
    if not arrived:
        missing.append("plays on (transferred) with the vehicle they rode")
    raise session.Failure(f"{name} did not finish the ride ({', '.join(missing)})" + session._evidence())


def _arrival(lines, name):
    """The east server's line when a handed-on rider is placed, or a foot arrival. `joined` is a fresh login."""
    want = f"Crowded Kingdoms cluster: {name} plays on "
    for text in lines:
        if "arrive on foot" in text:
            return "foot", text
        if want in text and "(transferred" in text:
            if "with the vehicle they rode" in text:
                return "rode", text
            return "foot", text
    return None, None


def _horse(session, east, name, walk_from):
    """The mounted horse's UUID is on the east with this rider, and that UUID is not still on the west."""
    problem = isolate_steps(east.reach, [east.server])
    if problem:
        raise session.Failure(_redact(problem))
    deadline = time.time() + SETTLE
    last_east = ""
    last_west = ""
    while True:
        _reject_ride(session, east, name, walk_from)
        east_horses, east_summary = _horses(east)
        west_horses, west_summary = _horses(session)
        last_east = east_summary
        last_west = west_summary
        ridden = [row for row in east_horses if name in row[1].split()]
        for _, _, text in east_horses + west_horses:
            print(f"horse: {_redact(text)}", flush=True)
        if ridden:
            still = []
            for uuid, _, _ in ridden:
                still.extend(row for row in west_horses if row[0] == uuid)
            if not still:
                for uuid, _, text in ridden:
                    print(f"horse {uuid} rides on the east: {_redact(text)}", flush=True)
                return
            if time.time() >= deadline:
                uuid, _, text = still[0]
                raise session.Failure(f"the horse {uuid} is still on the west: {_redact(text)}")
        elif time.time() >= deadline:
            raise session.Failure(
                f"{name} is not riding a horse on the east: {_redact(last_east)}"
                + (f" west: {_redact(last_west)}" if last_west else ""))
        time.sleep(0.8)


def _restored_vehicle(session, east, name, west_from, east_from):
    """Whether this login's record still had the horse. The west line is enough; the east line is the handoff."""
    phrase = "with the vehicle they rode"
    session.pull()
    for text in session.lines[west_from:]:
        if phrase in text and name in text:
            print(f"record: {_redact(text)}", flush=True)
            return True
    east.pull()
    for text in east.lines[east_from:]:
        if phrase in text and name in text:
            print(f"record: {_redact(text)}", flush=True)
            return True
    return False


def _release_ride(session, east, name):
    """Dismount `name` and drop RootVehicle, on the server that still has them.

    `getoff` is stopRiding. The record saved at quit is the live player, so a quit while they still ride keeps
    the horse and the next login is startRiding. `console data remove entity <name> RootVehicle` clears that tag.
    The player is on one side: a getoff on the other fails at once and is not an error.
    """
    west_off = _attempt(session, session.west, f"getoff {name}")
    if west_off:
        _attempt(session, session.west, f"console data remove entity {name} RootVehicle")
    east_off = _attempt(east, east.server, f"getoff {name}")
    if east_off:
        _attempt(east, east.server, f"console data remove entity {name} RootVehicle")
    if not west_off and not east_off:
        print(f"could not dismount {name}", file=sys.stderr)


def _attempt(io, server, line):
    """Append one step. False when this server reports that step failed, or does not run it.

    A missing player fails `getoff` in the same tick. Waiting that out on the normal step timeout holds the
    other server's dismount until after the handoff.
    """
    start = len(io.lines)
    try:
        io.reach.append(server, line + "\n")
    except RuntimeError as error:
        raise io.Failure(_redact(str(error))) from error
    except subprocess.TimeoutExpired as error:
        raise io.Failure(f"tailscale ssh to the {server['id']} server timed out") from error
    deadline = time.time() + 20
    while time.time() < deadline:
        io.pull()
        for text in io.lines[start:]:
            if f"Server script: {line}" not in text:
                continue
            if text.rstrip().endswith("failed"):
                print(f"could not run {line}: {_redact(text)}", file=sys.stderr)
                return False
            # The script logs the step, then runs it. A throw is a second line, in that same tick.
            fail_by = time.time() + 2
            while time.time() < fail_by:
                io.pull()
                for later in io.lines[start:]:
                    if f"Server script: {line}" in later and later.rstrip().endswith("failed"):
                        print(f"could not run {line}: {_redact(later)}", file=sys.stderr)
                        return False
                time.sleep(0.2)
            return True
        time.sleep(0.3)
    print(f"could not run {line}: the server did not answer", file=sys.stderr)
    return False


def _line_vehicle_ids(text, name):
    """UUIDs of `name`'s horse on one log line.

    `with the vehicle they rode` and `startRiding` do not carry the UUID. The view line that follows does
    (`horse:<uuid>@`). A `things` line counts when `riders:` names this player. A stand-in line does not.
    """
    if name not in text:
        return set()
    found = set()
    for match in _RIDDEN.finditer(text):
        found.add(match.group(1).lower())
    if "with the vehicle they rode" in text or "startRiding" in text:
        for match in _UUID_ON_LINE.finditer(text):
            found.add(match.group(0).lower())
    horse = _HORSE.search(text)
    if horse and name in horse.group(2).split():
        found.add(horse.group(1).lower())
    return found


def _vehicle_ids(session, east, name):
    """Horse UUIDs this run has tied to `name`, from both logs read so far."""
    session.pull()
    east.pull()
    found = set()
    for text in list(session.lines) + list(east.lines):
        found.update(_line_vehicle_ids(text, name))
    return found


def _listed_player_uuids(listed, known, name):
    """UUIDs in this snapshot that are `name`'s horse: the current rider, or a vehicle UUID from this run."""
    found = []
    for _io, _side, horses, _summary in listed:
        for uuid, riders, _text in horses:
            if uuid in known or name in riders.split():
                found.append(uuid)
    return sorted(set(found))


def _clear_horses(session, east, name):
    """Kill this player's horse on both sides, and require `things` to stop listing it.

    `getoff` has usually already cleared `riders:`, so the vehicle UUID from this run's login is what still
    names the horse. A horse with no rider, or another rider, is left where it is. One pass that still leaves
    this player's horse is sent again.
    """
    listed = _horse_snapshot(session, east)
    for _ in range(2):
        uuids = _listed_player_uuids(listed, _vehicle_ids(session, east, name), name)
        if not uuids:
            break
        _kill_player_horses(listed, uuids)
        listed = _horse_snapshot(session, east)
    known = _vehicle_ids(session, east, name)
    for io, side, horses, summary in listed:
        print(f"horses on {side}: {_redact(summary)}", flush=True)
        still = [uuid for uuid, riders, _text in horses if uuid in known or name in riders.split()]
        if still:
            raise io.Failure(f"{name}'s horse is still on the {side} ({', '.join(still)}): {_redact(summary)}")


def _horse_snapshot(session, east):
    """Each side's horses from one `things`, and the summary line."""
    found = []
    for io, side in ((session, "west"), (east, "east")):
        horses, summary = _horses(io)
        for _, _, text in horses:
            print(f"horse on {side}: {_redact(text)}", flush=True)
        found.append((io, side, horses, summary))
    return found


def _kill_player_horses(listed, uuids):
    """`console kill <uuid>` for this player's horse on every side, then one second.

    The same horse is a different UUID on each side of the seam, and a listing on one side can be the other
    side's entity, so each UUID is sent to both. `kill @e[type=minecraft:horse]` is not used: it does not
    remove seam stand-ins, and the horses it leaves are not this player's.
    """
    for uuid in uuids:
        for io, _side, _horses, _summary in listed:
            io.step(f"console kill {uuid}")
    for io, _side, _horses, _summary in listed:
        io.step("wait 1")


def _horses(io):
    """Each horse this server still has, as (uuid, riders, line), and the summary line."""
    start = len(io.lines)
    io.step("things minecraft:horse")
    found = []
    summary = ""
    for text in io.lines[start:]:
        if "Server script: things minecraft:horse:" in text:
            summary = text
        match = _HORSE.search(text)
        if match:
            found.append((match.group(1).lower(), match.group(2).strip(), text))
    return found, summary


def _reject_mount(session, name, mount_from):
    """`mount` logs a warning and continues when the player does not get on."""
    session.pull()
    for text in session.lines[mount_from:]:
        if "could not get on the" in text:
            raise session.Failure(f"{name} could not get on the horse: {_redact(text)}")


def _require_riding(session, name):
    """`?riding` logs `met` or, after its limit, `not met`. The driver's ack matches either."""
    session.pull()
    want = f"Server script: ?riding {name} minecraft:horse "
    for text in reversed(session.lines):
        if want in text and text.rstrip().endswith("met") and "not met" not in text:
            return
        if want in text and "not met" in text:
            raise session.Failure(f"{name} is not riding a minecraft:horse: {_redact(text)}")
    raise session.Failure(f"{name} had no ?riding result")


def _reject_ride(session, east, name, walk_from):
    """A disconnect, a rejected move, a missed mount, or an arrival on foot. Checked before the cleanup quit."""
    session.pull()
    east.pull()
    problem = _problems(session.lines[walk_from:], east.lines, name)
    if problem:
        raise session.Failure(problem)
    kind, text = _arrival(east.lines, name)
    if kind == "foot":
        raise session.Failure(f"{name} arrived on foot: {_redact(text)}")


def _problems(west_lines, east_lines, name):
    disconnect = f"Headless client {name}: disconnected:"
    quick = f"{name} moved too quickly!"
    wrong = f"{name} moved wrongly!"
    for text in west_lines:
        if disconnect in text:
            return f"{name} disconnected during the ride: {_redact(text)}"
        if "could not get on the" in text:
            return f"{name} could not get on the horse: {_redact(text)}"
        if "arrive on foot" in text:
            return f"{name} arrived on foot: {_redact(text)}"
    for text in list(west_lines) + list(east_lines):
        if quick in text:
            return f"{name} moved too quickly: {_redact(text)}"
        if wrong in text:
            return f"{name} moved wrongly: {_redact(text)}"
        if "could not get on the" in text:
            return f"{name} could not get on the horse: {_redact(text)}"
        if "arrive on foot" in text:
            return f"{name} arrived on foot: {_redact(text)}"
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
        f"{name} had no logged place to ride from",
    )
    match = re.search(rf"Server script: show {re.escape(name)} at -?\d+\.\d+ (-?\d+\.\d+) -?\d+\.\d+", line)
    if not match:
        raise session.Failure(f"could not read {name}'s height from: {_redact(line)}")
    return match.group(1)


class _East:
    """The east server's own log and script, through the same Reach the west side uses.

    `note` marks the log before the ride, so a rejected move during the handoff is still in what this reads.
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


def _invariants():
    spawn = (-4.5, 107.0, 8.5)
    if _near(spawn, RELOCATE_X, STAND_Z) or _near(spawn, STAND_X, STAND_Z):
        raise RuntimeError("world spawn counts as the relocate target or the seam stand")
    if not _near((1900.0, 100.0, -30.0), RELOCATE_X, STAND_Z):
        raise RuntimeError("the relocate target does not count as near itself")
    if not _near((1990.5, 70.0, -29.5), STAND_X, STAND_Z):
        raise RuntimeError("the seam stand show logged does not count as the stand")
    if _near((1990.5, 70.0, -29.5), RELOCATE_X, STAND_Z):
        raise RuntimeError("the seam stand counts as the relocate target")
    name = "SeamRide"
    mount = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    mirror = "11111111-2222-3333-4444-555555555555"
    stand = "3d7832c5-7e24-41de-87ff-6054467840c7"
    if _line_vehicle_ids(f"view {name} after horse:{mount}@1", name) != {mount}:
        raise RuntimeError("the view line is not this player's horse")
    if _line_vehicle_ids(f"view {name} after horse:{mirror}@1,horse:{mount}@1", name) != {mount, mirror}:
        raise RuntimeError("a mirrored vehicle id on the view line was dropped")
    phrase = f"{name} plays on west (joined, with the vehicle they rode)"
    if _line_vehicle_ids(phrase, name) or _line_vehicle_ids(f"{name} ServerPlayer.startRiding:2293 ride", name):
        raise RuntimeError("the vehicle phrase was read as a horse uuid")
    standin = f"{name} standin minecraft:horse {stand} on west"
    idle = (
        "Server script: thing minecraft:horse "
        f"{stand} in minecraft:overworld at 1999, 69, -108: not held; riders: none; rides: nothing"
    )
    other = (
        "Server script: thing minecraft:horse "
        f"{stand} in minecraft:overworld at 2000, 70, -112: not held; riders: SeamOther; rides: nothing"
    )
    ridden = (
        "Server script: thing minecraft:horse "
        f"{mount} in minecraft:overworld at 2012, 70, -31: not held; riders: {name}; rides: nothing"
    )
    if _line_vehicle_ids(standin, name) or _line_vehicle_ids(idle, name) or _line_vehicle_ids(other, name):
        raise RuntimeError("a stand-in or another rider counts as this player's horse")
    if _line_vehicle_ids(ridden, name) != {mount}:
        raise RuntimeError("a horse with this rider was not counted")


_invariants()
