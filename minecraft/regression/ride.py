import re
import secrets
import sys

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_HORSE = re.compile(rf"Server script: thing minecraft:horse ({_UUID}) .*; riders: ([^;]*);")
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _redact(text):
    return _IP.sub("[address]", text)


def fresh_player():
    return "Seam" + secrets.token_hex(4)


PLAYER = fresh_player()


def run(mesh):
    name = mesh.player
    horse = None
    try:
        mesh.join()
        owner = mesh.owner
        start = len(owner.lines)
        owner.step(f"mount {name} minecraft:horse saddle tame")
        for text in owner.lines[start:]:
            if "could not get on the" in text:
                raise mesh.Failure(f"{name} could not get on the horse: {_redact(text)}")
        horse = _ridden(owner, name)
        print(f"mounted horse {horse} on {owner.host}", flush=True)
        mesh.cross()
        after = mesh.on_owner(lambda server: _ridden(server, name), "is not riding a horse")
        if after != horse:
            raise mesh.Failure(f"{name} rides horse {after} on {mesh.owner.host} after the walk, not {horse}")
        health = _health(mesh.owner, name)
        if health < 19:
            raise mesh.Failure(f"{name} has health {health} after the ride, expected at least 19")
        print(f"still riding horse {horse} on {mesh.owner.host} health {health}", flush=True)
    finally:
        cleanup = None
        if horse is not None:
            try:
                mesh.locate()
                _remove(mesh.owner, name, horse)
            except mesh.Failure as error:
                cleanup = error
        mesh.leave()
        if cleanup is not None and sys.exc_info()[1] is None:
            raise cleanup
        if cleanup is not None:
            print(f"could not remove horse {horse}: {_redact(str(cleanup))}", file=sys.stderr)


def _horses(server):
    start = len(server.lines)
    server.step("things minecraft:horse")
    server.wait(lambda text: "Server script: things minecraft:horse: " in text, 20, f"{server.host} did not list its horses")
    found = []
    for text in server.lines[start:server.mark]:
        match = _HORSE.search(text)
        if match:
            found.append((match.group(1).lower(), match.group(2).split(), text))
    return found


def _ridden(server, name):
    ridden = [row for row in _horses(server) if name in row[1]]
    for _, _, text in ridden:
        print(f"horse on {server.host}: {_redact(text)}", flush=True)
    if len(ridden) != 1:
        raise server.Failure(f"{name} is not riding a horse on {server.host} ({len(ridden)} ridden)" + server.evidence())
    return ridden[0][0]


def _health(server, name):
    server.step(f"show {name}")
    line = server.wait(lambda text: f"Server script: show {name} at " in text, 15, f"{name} had no logged health")
    match = re.search(r" health (\d+(?:\.\d+)?) ", line)
    if not match:
        raise server.Failure(f"could not read {name}'s health from: {_redact(line)}")
    return float(match.group(1))


def _remove(server, name, horse):
    server.step(f"getoff {name}")
    text = server.chat(f"console kill {horse}", ("Killed",), ("No entity was found",), f"did not kill horse {horse}")
    print(f"kill on {server.host}: {_redact(text)}", flush=True)
    still = [text for uuid, _, text in _horses(server) if uuid == horse]
    if still:
        raise server.Failure(f"horse {horse} is still on {server.host}: {_redact(still[0])}")
    print(f"removed horse {horse} on {server.host}", flush=True)
