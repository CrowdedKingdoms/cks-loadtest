import re
import time

PLAYER = "SeamBlock1207"
COLUMNS = (
    (-4, -6, "minecraft:stone"),
    (-2, -14, "minecraft:cobblestone"),
    (2, -6, "minecraft:oak_planks"),
    (4, -14, "minecraft:glass"),
)
UNLOADED = "That position is not loaded"
SETTLE = 25
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _redact(text):
    return _IP.sub("[address]", text)


def run(mesh):
    try:
        y = mesh.join() + 1
        spots = [(x, y, z, block) for x, z, block in COLUMNS]
        for spot in spots:
            print(f"block: {spot[3]} at {spot[0]} {spot[1]} {spot[2]}", flush=True)
        for spot in spots:
            mesh.on_owner(lambda owner: _place(owner, spot), UNLOADED)
        mesh.cross()
        mesh.back()
        for x, y, z, block in spots:
            mesh.on_owner(lambda owner: _holds(owner, x, y, z, block, f"{block} at {x} {y} {z}"), UNLOADED)
        for spot in spots:
            mesh.on_owner(lambda owner: _remove(owner, spot), UNLOADED)
        for x, y, z, block in spots:
            mesh.on_owner(lambda owner: _holds(owner, x, y, z, "minecraft:air", f"{block} at {x} {y} {z} after removal"), UNLOADED)
    finally:
        mesh.leave()


def _place(server, spot):
    x, y, z, block = spot
    _clear_column(server, x, y, z)
    phrase = f"Changed the block at {x}, {y}, {z}"
    text = server.chat(f"console setblock {x} {y} {z} {block}", (phrase,), ("Could not set the block", UNLOADED),
                       f"did not place {block} at {x} {y} {z}")
    print(f"placed {block} at {x} {y} {z} on {server.host}: {_redact(text)}", flush=True)


def _clear_column(server, x, y, z):
    phrase = f"Changed the block at {x}, {y}, {z}"
    text = server.chat(f"console setblock {x} {y} {z} minecraft:air", (phrase, "Could not set the block"), (UNLOADED,),
                       f"did not clear {x} {y} {z}")
    if phrase in text:
        print(f"cleared {x} {y} {z} on {server.host}: {_redact(text)}", flush=True)
        return
    check = server.chat(f"console execute if block {x} {y} {z} minecraft:air", ("Test passed",), ("Test failed", UNLOADED),
                        f"did not clear {x} {y} {z}")
    print(f"already air at {x} {y} {z} on {server.host}: {_redact(check)}", flush=True)


def _remove(server, spot):
    x, y, z, block = spot
    text = server.chat(f"console setblock {x} {y} {z} minecraft:air", (f"Changed the block at {x}, {y}, {z}",),
                       ("Could not set the block", UNLOADED), f"did not remove {block} at {x} {y} {z}")
    print(f"removed {block} at {x} {y} {z} on {server.host}: {_redact(text)}", flush=True)


def _holds(server, x, y, z, block, why):
    deadline = time.time() + SETTLE
    while True:
        text = server.chat(f"console execute if block {x} {y} {z} {block}", ("Test passed", "Test failed"), (UNLOADED,), why)
        if "Test passed" in text:
            print(f"{why} on {server.host}: {_redact(text)}", flush=True)
            return
        if time.time() >= deadline:
            raise server.Failure(f"{why} on {server.host}: {_redact(text)}")
        time.sleep(0.8)
