import re
import time

PLAYER = "SeamWest1126"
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
ABSENT = "No entity was found"
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _redact(text):
    return _IP.sub("[address]", text)


def _expected(replaced):
    items = list(FILLED)
    if replaced:
        items[CHANGED] = REPLACEMENT
    return items


def run(mesh):
    name = mesh.player
    print("filled:", ", ".join(f"hotbar.{index}={item}" for index, item in enumerate(FILLED)), flush=True)
    print(f"replacement: hotbar.{CHANGED}={REPLACEMENT}", flush=True)
    try:
        mesh.join()
        mesh.owner.step(f"console clear {name}")
        for index, item in enumerate(FILLED):
            _replace(mesh.owner, name, index, item)
        mesh.on_owner(lambda owner: _prove(owner, name, _expected(False), "filled"), (ABSENT, "No player was found"))
        if mesh.until == "A":
            print("stopped after A", flush=True)
            return
        _replace(mesh.owner, name, CHANGED, REPLACEMENT)
        mesh.on_owner(lambda owner: _prove(owner, name, _expected(True), "changed"), (ABSENT, "No player was found"))
        if mesh.until == "B":
            print("stopped after B", flush=True)
            return
        mesh.cross()
        mesh.on_owner(lambda owner: _prove(owner, name, _expected(True), "after"), (ABSENT, "No player was found"))
    finally:
        mesh.leave()


def _replace(server, name, index, item):
    start = len(server.lines)
    server.step(f"console item replace entity {name} hotbar.{index} with {item} 1")
    for text in server.lines[start:]:
        if "Can't find element" in text:
            raise server.Failure(f"the replace was rejected: {_redact(text)}")


def _prove(server, name, expected, label):
    bad = None
    for index, item in enumerate(expected):
        server.step(f"console data get entity {name} Inventory[{{Slot:{index}b}}]")
        text, got = _collect(server, index)
        print(f"{label} hotbar.{index} on {server.host}: {_redact(text)}", flush=True)
        if got is None:
            raise server.Failure(f"hotbar.{index} {label}: the player was not there: {_redact(text)}")
        if got != item and bad is None:
            bad = (index, got, item, text)
    if bad is not None:
        index, got, item, text = bad
        raise server.Failure(f"hotbar.{index} {label} is {got or 'empty'}, expected {item}: {_redact(text)}")


def _collect(server, index):
    blob = None
    started = None
    deadline = time.time() + 30
    while time.time() < deadline:
        server.pull()
        while server.mark < len(server.lines):
            text = server.lines[server.mark]
            server.mark += 1
            if "Can't find element" in text:
                raise server.Failure(f"the replace was rejected: {_redact(text)}")
            if "Server script:" in text and text.rstrip().endswith("failed"):
                raise server.Failure(f"the read failed: {_redact(text)}")
            if blob is None:
                if "System chat:" in text and (ABSENT in text or "No player was found" in text):
                    return text, None
                if "System chat:" in text and "has the following entity data:" in text:
                    blob = text
                    started = server.mark - 1
                    if _closed(blob):
                        return blob, _item(blob, index)
                elif _empty(text, index):
                    return text, ""
            else:
                blob += "\n" + text
                if _closed(blob) or server.mark - started > 30:
                    return blob, _item(blob, index)
        time.sleep(0.4)
    raise server.Failure(f"{server.host} did not print hotbar.{index}" + server.evidence())


def _closed(blob):
    return "{" in blob and blob.count("{") == blob.count("}")


def _empty(text, index):
    compact = text.replace(" ", "")
    return "System chat:" in text and f"Slot:{index}b" in compact and (
        "Found no elements matching" in text or "tag doesn't exist" in text or "Can't get" in text)


def _item(blob, index):
    if not re.search(rf"Slot:\s*{index}b\b", blob):
        return ""
    match = re.search(r'id:\s*"([^"]+)"', blob)
    return match.group(1) if match else ""
