"""Hotbar slot 3 survives a real seam transfer.

A player on the west of the line (block x = 2000) puts brick in hotbar slot 3, then replaces it with stone, by the
survival swap a game sends. They walk onto the east server and the client follows the transfer. Slot 3 must still be
stone. Brick, empty, or any other item is a failure, and the run stops there.

The pair's margin is 8 blocks, so the walk ends at x = 2012, which is fully on the east. Both servers listen on 25565;
the client dials that port and is not given another. The steps are appended through scenario.py's Reach, which this
command points at the pair's own script file. The client step names 25565. scenario.py's mesh scenarios still append
their client step with 25599, and still read /opt/mc-mesh/server.log unless a caller passes another log.
"""

import sys

BRICK = "minecraft:brick"
STONE = "minecraft:stone"
SLOT = 3
PORT = 25565
# West of the line, then far enough past it that the margin hands the player to the east server.
STAND_X = 1990
STAND_Z = -30
CROSS_X = 2012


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
    _put(session, name, BRICK, "after brick")
    _put(session, name, STONE, "after stone")
    session.step(f"tp {name} {STAND_X} {STAND_Z}")
    session.wait(
        lambda text: f"Headless client {name}: at {STAND_X} " in text,
        30,
        f"{name} was not standing at x={STAND_X} before the cross",
    )
    session.step(f"walkon {name} {CROSS_X} {STAND_Z}")
    session.wait(
        lambda text: f"Headless client {name}: transferred to " in text,
        90,
        f"{name} was not transferred onto the east server",
    )
    session.wait(
        lambda text: f"Headless client {name}: playing on " in text,
        60,
        f"{name} did not finish the transfer",
    )
    after = session.hotbar(name, SLOT, 30)
    print(f"hotbar slot {SLOT} after the cross: {after}", flush=True)
    if after != STONE:
        raise session.Failure(f"hotbar slot {SLOT} after the cross is {after}")


def _put(session, name, item, when):
    """Give one item, then survival-swap it into slot 3, and require the server to report it there."""
    session.step(f"give {name} {item} 1")
    session.wait(
        lambda text: f"Headless client {name}: hotbar " in text and text.split()[-1] == item,
        30,
        f"the server did not show {name} holding {item}",
    )
    session.step(f"swap {name} {item} {SLOT}")
    reported = session.hotbar(name, SLOT, 30)
    print(f"hotbar slot {SLOT} {when}: {reported}", flush=True)
    if reported != item:
        raise session.Failure(f"hotbar slot {SLOT} {when} is {reported}")
