#!/usr/bin/env python3
"""What a mesh's servers logged over a window, read from their fetched logs.

    python3 minecraft/mesh/holdlog.py --run <run> --logs <folder> --from HH:MM:SS --to HH:MM:SS
        [--seam-rounds <the mod's tools/seam-rounds.py>] [--fleet-watch <fleet-watch.py>] [--json <file>]

`<folder>` holds `<server id>.log` or `<server id>.log.gz`, each server's whole log (the times are the servers' own
clock, one day). It prints markdown:

- the two pace lines counted on every ten-second meter line of every game server (under 19.5 ticks a second; p95 at
  50 ms or over), the default server apart, and how many servers kept both;
- every line that missed, with what it is put down to: what the meter line itself names (`mesh.causes`), the ticks
  of 100 ms or more that fell in its ten seconds (`Crowded Kingdoms long tick: ...`, the mod's PR 67) with the
  largest part of each, the block cache's hand-overs of a millisecond or more in them, and how many players the
  server held;
- the long ticks counted and summed by cause, a server;
- fluids stored as sources (`feat9`, the mod's PR 61), the block cache and the stored edits: the reads, CK's mark
  (`blocks.editCompleteThrough`), a server's own reads (`blocks.editServerReads`), the rows a read leaves alone
  after an edit (`feat11`, each server's fullest count against the most it may hold), edits sent again;
- players a closed connection kept (the mod's PR 56), tokens that ran out, lookups that failed;
- fleet sessions and sign-ins, the hubs' calls, the order of the world's writes (`feat10`);
- players whose record was not saved (`feat12`, the mod's PR 122): what the gate stopped and what it cost, and the
  players the servers' own lines name;
- the seam, the servers by place;
- the feature meter's groups the servers wrote, and any group this version of the tooling has no line for, as a
  plain list of its keys and sums;
- the rings' rounds, when the mod's `tools/seam-rounds.py` is named, and the fleet agent's own report, when its
  script is.

It reads; it starts, stops and changes nothing."""
import argparse
import collections
import gzip
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mesh  # noqa: E402

LONG_TICK = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*Crowded Kingdoms long tick: (\d+) took (\d+(?:\.\d+)?) ms: game=(\d+(?:\.\d+)?)(.*)$")
LONG_MISSED = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*Crowded Kingdoms long tick: (\d+) more in that minute were not written, the longest (\d+(?:\.\d+)?) ms")
LONG_GROUP = re.compile(r"(parts|in|phases|before)\[([^\]]*)\]")
LONG_NUMBER = re.compile(r"\b(gc|gcMs|handover|chunks|players)=(\d+)")
HANDOVER = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*Block cache: handing (\d+) records to the writer took (\d+(?:\.\d+)?) ms of the server thread "
                      r"\((\d+(?:\.\d+)?) ms the new list, (\d+(?:\.\d+)?) ms the append\); (\d+ collection|no collection)")
LET_GO = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*redstone seam: (\S+)'s tick \d+ was late: tick \d+ went on without it after (\d+(?:\.\d+)?) ms")
WARMED = re.compile(r"warmed up for the first player from another server in (\d+) ms")
HEAD_ROOM = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*redstone seam: head room: cutTicks=(\d+) lastCutMs=(-?\d+(?:\.\d+)?) aheadMs=(-?\d+(?:\.\d+)?) movedMs=(-?\d+(?:\.\d+)?) skipped=(\d+)")
ASKED_AGAIN = re.compile(r"redstone seam: (\S+) tick=.* askedAgain=(\d+)")
LOST = re.compile(r"Crowded Kingdoms cluster: lost (\S+) to another server")
NOT_SAVED = re.compile(r"could not save (\S+?)'s record: NO_SESSION")
TIMED_OUT = re.compile(r"\]: (\S+) \(/[^)]*\) lost connection: Timed out")
# A joining player CK's sign-in could not take at once (the mod's ClusterPlayers): held at login and asked again, or
# turned away. A place in CK's sign-in line is named with how many are ahead and the wait CK estimated.
SIGN_IN_HELD = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*Crowded Kingdoms told (\S+) to wait at login: ")
SIGN_IN_REFUSED = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*Crowded Kingdoms refused (\S+) at login: .*\((\w+)(?:; (\d+) ahead in Crowded Kingdoms' sign-in line, about (\d+) s)?\)\s*$")
# A joining player told the shared world is full: the app at its compute ceiling (the mod's PR 127), or the
# organization at its player limit.
TOLD_FULL = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*\]: (\S+) \([^)]*\) lost connection: The shared world is full")
# A player disconnected by the server that holds their connection while it moves them to the next server, because
# their game left more waiting than it holds (the mod's PR 136): for one player, or for all the players it is
# moving at once, when theirs was the most.
TOO_MUCH_WAITING = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*Crowded Kingdoms cluster: while (\S+) was switched to \S+, (\d+) packets of their game waited, (\d+) bytes "
                              r"as they came, and the next was \d+ bytes: more than is held for (one player|all players)")
# A server begins to miss the p95 line at about this many players (the full mesh of 2026-12-01: 7.6% of the lines at
# 80 to 84 players, 22.9% at 85 or more, 2 of 26,060 under 70).
MANY_PLAYERS = 80
# Lines of the stored edits and the fluids that are kept and counted (the stored-edits agent's watch file): what
# each begins with or holds, and what it is called in the report.
EDIT_LINES = (("Crowded Kingdoms has not echoed the edit at", "un-echoed edits named"), ("that Crowded Kingdoms did not echo is settled", "un-echoed edits settled"),
              ("Crowded Kingdoms holds no edit at", "CK holds no edit at a player's block"), ("holds another edit at", "CK holds another edit at a player's block"),
              ("chunks for more than 300 s", "five-minute lines of waiting edits"), ("did not hold back", "orders given up as the read began"),
              ("kept the order of its edits near fluid sources for", "orders that ran out (should be none)"), ("Stored block edits: area", "area lines in all"),
              ("puts back what a fluid washes away", "washable things put in with a fluid still there"), ("and this server", "servers that store fluids the other way (must be none)"))


def seconds(at):
    return int(at[:2]) * 3600 + int(at[3:5]) * 60 + int(at[6:8])


def read_log(folder, sid):
    """A server's log as text, from <sid>.log.gz or <sid>.log; None when the folder has neither."""
    for name, opener in ((f"{sid}.log.gz", gzip.open), (f"{sid}.log", open)):
        if (Path(folder) / name).exists():
            with opener(Path(folder) / name, "rt", errors="replace") as file:
                return file.read()
    return None


def long_ticks(text, start="00:00:00", end="99:99:99"):
    """([{at, tick, ms, game, parts, in, phases, before, gc, gcMs, handover, chunks, players}], [{at, more, longest}])
    of a piece of log: the lines the meter writes for a tick of 100 ms or more, and the lines that say how many of a
    minute were not written (20 a minute at most are)."""
    ticks, missed = [], []
    for line in text.splitlines():
        if "long tick:" not in line:
            continue
        found = LONG_TICK.match(line)
        if found and start <= found.group(1) <= end:
            one = {"at": found.group(1), "tick": int(found.group(2)), "ms": float(found.group(3)), "game": float(found.group(4)),
                   "parts": {}, "in": {}, "phases": {}, "before": {}, "gc": 0, "gcMs": 0, "handover": 0}
            for name, body in LONG_GROUP.findall(found.group(5)):
                one[name] = {key: float(value) for key, value in (item.split("=") for item in body.split() if "=" in item)}
            for key, value in LONG_NUMBER.findall(found.group(5)):
                one[key] = int(value)
            ticks.append(one)
            continue
        found = LONG_MISSED.match(line)
        if found and start <= found.group(1) <= end:
            missed.append({"at": found.group(1), "more": int(found.group(2)), "longest": float(found.group(3))})
    return ticks, missed


def long_cause(tick):
    """What a long tick was mostly made of, as (cause, ms): the largest of the mod's parts and the game itself; the
    part that handles other servers' messages is named with its largest kind (`cluster-link: entities`), the game
    with its largest phase (`game: spawn`). A collection that took a third of the tick or more is the cause."""
    if tick["gcMs"] >= tick["ms"] / 3:
        return "collection", float(tick["gcMs"])
    name, ms = max(list(tick["parts"].items()) + [("game", tick["game"])], key=lambda item: item[1])
    inside = tick["in"] if name == "cluster-link" else tick["phases"] if name == "game" else {}
    if inside:
        name += ": " + max(inside.items(), key=lambda item: item[1])[0]
    return name, ms


def handovers(text, start="00:00:00", end="99:99:99"):
    """[{at, records, ms, list, append, collected}]: the block cache's hand-overs of a millisecond or more."""
    out = []
    for line in text.splitlines():
        if "Block cache: handing" not in line:
            continue
        found = HANDOVER.match(line)
        if found and start <= found.group(1) <= end:
            out.append({"at": found.group(1), "records": int(found.group(2)), "ms": float(found.group(3)), "list": float(found.group(4)),
                        "append": float(found.group(5)), "collected": not found.group(6).startswith("no")})
    return out


def kept_out(text, start="00:00:00", end="99:99:99"):
    """What a server's log says of players a handoff lost: {"kicked": [names told to join again], "standing": {name:
    lines} for a name whose record could not be saved for want of a session more than twice (a player left standing
    on a closed connection: no login of theirs gets in while the server runs), "timedOut": {name: logins that timed
    out} for three or more}."""
    kicked, standing, timed = [], collections.Counter(), collections.Counter()
    for line in text.splitlines():
        if not start <= line[1:9] <= end:
            continue
        found = LOST.search(line)
        if found:
            kicked.append(found.group(1))
            continue
        found = NOT_SAVED.search(line)
        if found:
            standing[found.group(1)] += 1
            continue
        found = TIMED_OUT.search(line)
        if found:
            timed[found.group(1)] += 1
    return {"kicked": kicked, "standing": {name: count for name, count in standing.items() if count > 2},
            "timedOut": {name: count for name, count in timed.items() if count >= 3}}


def seam_lines(text, start="00:00:00", end="99:99:99"):
    """What the seam agent's watch file asks of a server's log beside the meter: {"letGos": [(at, neighbour, ms)],
    "headRoom": {cut, lastCutMs, aheadMs, movedMs, skipped} or None (the rise of cutTicks in the window and the last
    line's other numbers; a jar with the head room writes the line), "askedAgain": the last count for each
    neighbour added up, "differed": lines that say a copy of a neighbour's column differed, "warmedMs": the
    warm-up's time at start or None, "warmFailed": whether the warm-up failed}."""
    out = {"letGos": [], "headRoom": None, "askedAgain": 0, "differed": 0, "warmedMs": None, "warmFailed": False}
    first, asked = None, {}
    for line in text.splitlines():
        found = WARMED.search(line)
        if found:
            out["warmedMs"] = int(found.group(1))
        if "the warm-up for the first player from another server failed" in line:
            out["warmFailed"] = True
        if "redstone seam" not in line or not start <= line[1:9] <= end:
            continue
        found = LET_GO.match(line)
        if found:
            out["letGos"].append((found.group(1), found.group(2), float(found.group(3))))
            continue
        found = HEAD_ROOM.match(line)
        if found:
            cut = int(found.group(2))
            first = cut if first is None else first
            out["headRoom"] = {"cut": cut - first, "lastCutMs": float(found.group(3)), "aheadMs": float(found.group(4)), "movedMs": float(found.group(5)), "skipped": int(found.group(6))}
            continue
        found = ASKED_AGAIN.search(line)
        if found:
            asked[found.group(1)] = int(found.group(2))
        if "differed from it; copying it again" in line:
            out["differed"] += 1
    out["askedAgain"] = sum(asked.values())
    return out


def attribute(line, slot, near, ticks, slow_handovers):
    """Why a meter line missed, as words: what the line names itself, the long ticks of its ten seconds with their
    causes, the cache's slow hand-overs in them, and the players when there were many."""
    why = [words for _, words in mesh.causes(line, slot, near)]
    groups = line.get("groups") or {}

    def of(group, key):
        return (groups.get(group) or {}).get(key, 0)

    # Shorter pieces than `mesh.causes` names (it names one of a tick's length): a line at p95 50 ms is made of them.
    if of("feat2", "seamWaits") and of("feat2", "seamWaitUs") >= 100_000 and not any(words.startswith("seam wait") for words in why):
        why.append(f"{of('feat2', 'seamWaits')} seam waits, {of('feat2', 'seamWaitUs') / 1000:.0f} ms together, longest {of('feat2', 'seamWaitMaxUs') / 1000:.1f} ms")
    for group, key, name in (("feat7", "cacheOnMaxUs", "cache write"), ("feat7", "editApplyMaxUs", "edit read"), ("feat5", "keptWriteMaxUs", "kept write")):
        if 5_000 <= of(group, key) < mesh.SLOW_PIECE_US:
            why.append(f"{name} {of(group, key) / 1000:.1f} ms")
    end = seconds(line["at"])
    begin = end - int(mesh.METER_TICKS / max(line["tps"], 1.0)) - 1
    inside = [tick for tick in ticks if begin <= seconds(tick["at"]) <= end]
    if inside:
        by_cause = collections.Counter()
        for tick in inside:
            by_cause[long_cause(tick)[0]] += 1
        why.append(f"{len(inside)} tick(s) of 100 ms or more (longest {max(tick['ms'] for tick in inside):.0f} ms): "
                   + ", ".join(f"{cause} x{count}" if count > 1 else cause for cause, count in by_cause.most_common(4)))
    slow = [one for one in slow_handovers if begin <= seconds(one["at"]) <= end]
    if slow and not any(words.startswith("cache write") for words in why):
        why.append(f"{len(slow)} cache hand-over(s) of 1 ms or more (longest {max(one['ms'] for one in slow):.1f} ms)")
    if line["players"] >= MANY_PLAYERS:
        why.append(f"{line['players']} players (a server begins to miss at about {MANY_PLAYERS})")
    why.append("the mean tick's largest shares: " + shares(line))
    return why


PHASES = (("packetUs", "packets"), ("playerUs", "players"), ("entityUs", "entities"), ("spawnUs", "spawning"), ("trackUs", "tracking"), ("randomUs", "random ticks"),
          ("schedUs", "scheduled ticks"), ("blockEntUs", "block entities"), ("taskUs", "tasks"))


def shares(line, most=4):
    """What a meter line's mean tick was mostly made of, as words: the game's own phases (`feat5`, a tick) and the
    mod's parts, the largest first. Packets and tasks are the server thread's work before a tick, not in its length."""
    groups = line.get("groups") or {}
    found = [(name, (groups.get("feat5") or {}).get(key, 0) / mesh.METER_TICKS / 1000) for key, name in PHASES]
    found += [(name, value) for name, value in (groups.get("parts") or {}).items() if name != "game"]
    found = sorted((item for item in found if item[1] >= 0.5), key=lambda item: -item[1])[:most]
    return ", ".join(f"{name} {value:.1f} ms" for name, value in found) or "nothing of half a millisecond"


def turned_away(text, start="00:00:00", end="99:99:99"):
    """What a server's log says of joining players it could not take at once: {"held": {name: logins held at login
    while their sign-in was asked again}, "lined": {name: times turned away with a place in CK's sign-in line},
    "waits": [the seconds CK estimated, one a time], "ahead": the most that were ahead, "busy": {name: times turned
    away busy with no place}, "full": {name: times told the shared world is full}}."""
    out = {"held": collections.Counter(), "lined": collections.Counter(), "waits": [], "ahead": 0, "busy": collections.Counter(), "full": collections.Counter()}
    for line in text.splitlines():
        if "at login: " in line:
            found = SIGN_IN_HELD.match(line)
            if found and start <= found.group(1) <= end:
                out["held"][found.group(2)] += 1
                continue
            found = SIGN_IN_REFUSED.match(line)
            if found and start <= found.group(1) <= end:
                if found.group(4) is not None:
                    out["lined"][found.group(2)] += 1
                    out["waits"].append(int(found.group(5)))
                    out["ahead"] = max(out["ahead"], int(found.group(4)))
                elif found.group(3) == "PLATFORM_BUSY":
                    out["busy"][found.group(2)] += 1
        elif "lost connection: The shared world is full" in line:
            found = TOLD_FULL.match(line)
            if found and start <= found.group(1) <= end:
                out["full"][found.group(2)] += 1
    return out


def too_much_waiting(text, start="00:00:00", end="99:99:99"):
    """What a server's log says of players it disconnected for what their game left waiting while it moved them to the
    next server: {"one": {name: times, their own bound}, "all": {name: times, the bound for all players}, "bytes":
    [the bytes that had waited, one a time]}."""
    out = {"one": collections.Counter(), "all": collections.Counter(), "bytes": []}
    for line in text.splitlines():
        if "was switched to" in line and "more than is held for" in line:
            found = TOO_MUCH_WAITING.match(line)
            if found and start <= found.group(1) <= end:
                out["one" if found.group(5) == "one player" else "all"][found.group(2)] += 1
                out["bytes"].append(int(found.group(4)))
    return out


# A player whose record CK does not have as it is now (cks-minecraft-mod PR 122), by the server's own lines: the
# record found too big (said once as the state begins), a give that waited too long for a save, no save for want of
# a session; and what came back to them out of containers and was taken back out of the world as it began.
UNSAVED_TOO_BIG = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*Crowded Kingdoms cluster: (\S+?)'s record is (\d+) KB, over (\d+) KB: nothing leaves them")
UNSAVED_GIVE = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*Crowded Kingdoms cluster: a give of (\S+?)'s has waited too long for a save CK takes")
UNSAVED_SESSION = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*Crowded Kingdoms cluster: no save of (\S+?)'s record could be made for \d+ s")
UNSAVED_BACK = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*save order: (\S+?)'s record is not saved, and CK's copy still has what they put away since it was: (\d+) items came back")
UNSAVED_TAKEN = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*save order: (\S+?)'s record was not saved after they gave things to the world, and CK's copy still has them: "
                           r"(\d+) entities and (\d+) items taken back")


def unsaved_players(text, start="00:00:00", end="99:99:99"):
    """What a server's log says of players whose record was not saved: {"tooBig": {name: times}, "tooBigKb": the
    largest record named, "limitKb": the limit named, "giveWaited": {name: times}, "noSession": {name: times},
    "cameBack": {name: items that came back out of containers}, "takenBack": {name: things taken back out of the
    world}}."""
    out = {"tooBig": collections.Counter(), "tooBigKb": 0, "limitKb": 0, "giveWaited": collections.Counter(), "noSession": collections.Counter(),
           "cameBack": collections.Counter(), "takenBack": collections.Counter()}
    for line in text.splitlines():
        if "nothing leaves them" in line or "nothing more leaves them" in line:
            for regex, name in ((UNSAVED_TOO_BIG, "tooBig"), (UNSAVED_GIVE, "giveWaited"), (UNSAVED_SESSION, "noSession")):
                found = regex.match(line)
                if found and start <= found.group(1) <= end:
                    out[name][found.group(2)] += 1
                    if name == "tooBig":
                        out["tooBigKb"], out["limitKb"] = max(out["tooBigKb"], int(found.group(3))), int(found.group(4))
        elif "save order: " in line and "CK's copy still has" in line:
            found = UNSAVED_BACK.match(line)
            if found and start <= found.group(1) <= end:
                out["cameBack"][found.group(2)] += int(found.group(3))
            found = UNSAVED_TAKEN.match(line)
            if found and start <= found.group(1) <= end:
                out["takenBack"][found.group(2)] += int(found.group(3)) + int(found.group(4))
    return out


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))] if values else 0


def read_window(grid, folder, start, end):
    """Every server's part of the window: {id: row or None}, and the lists of lines under the pace and over the
    p95 line, as (at, id, tps, p95, longest, players, why)."""
    places = {s["id"]: ("default" if s.get("default") else s.get("role") if mesh.is_dynamic(grid) else None)
              for s in grid["servers"]}
    near = mesh.neighbours(grid)
    for sid, beside in near.items():
        lines = sum(1 for side in ("west", "east", "north", "south") if beside.get(side))
        places[sid] = {4: "centre", 3: "edge", 2: "corner", 1: "end", 0: "alone"}.get(lines, "other")
    texts = {}
    for server in grid["servers"]:
        text = read_log(folder, server["id"])
        if text is not None:
            texts[server["id"]] = text
    slots = {sid: mesh.save_slot(text) for sid, text in texts.items()}
    rows, under, over, stopped = {}, [], [], []
    for sid, text in texts.items():
        meters = []
        for line in text.splitlines():
            if "Crowded Kingdoms meter:" in line:
                meter = mesh.parse_meter(line)
                if meter and meter["at"] and start <= meter["at"] <= end:
                    meters.append(meter)
            elif mesh.CRASHED.search(line) or mesh.STOPPING.search(line) or mesh.STARTED.search(line):
                if start <= line[1:9] <= end:
                    stopped.append(f"{line[1:9]} {sid}: {line[11:160]}")
        if not meters:
            rows[sid] = None
            continue
        ticks, missed = long_ticks(text, start, end)
        slow = handovers(text, start, end)
        seam = seam_lines(text, start, end)
        row = {"place": places[sid], "lines": len(meters), "players": sum(m["players"] for m in meters) / len(meters), "playersMost": max(m["players"] for m in meters),
               "lowest": min(m["tps"] for m in meters), "p95Worst": max(m["p95"] for m in meters), "p95Median": pct([m["p95"] for m in meters], 0.5),
               "tick": sum(m["avg"] for m in meters) / len(meters), "longest": max(m["max"] for m in meters),
               "under": sum(1 for m in meters if m["tps"] < mesh.SLOW_TPS), "over": sum(1 for m in meters if m["p95"] >= 50), "sum": {}, "most": {}, "now": {}, "since": {},
               "longTicks": len(ticks), "longTicksUnwritten": sum(one["more"] for one in missed), "longMs": round(sum(tick["ms"] for tick in ticks), 1),
               "longByCause": {}, "handovers": len(slow), "handoverLongest": max((one["ms"] for one in slow), default=0.0),
               "handoversCollected": sum(1 for one in slow if one["collected"]), "keptOut": kept_out(text, start, end),
               "seam": seam, "longAt": [seconds(tick["at"]) for tick in ticks],
               "longWaited": sum(1 for tick in ticks if tick["parts"].get("seam-wait", 0) >= 50), "longCollected": sum(1 for tick in ticks if tick["gc"]),
               "longCollectedMost": sum(1 for tick in ticks if tick["gcMs"] >= tick["ms"] / 2),
               "editLines": {name: sum(1 for line in text.splitlines() if key in line and start <= line[1:9] <= end
                                       and (key != "and this server" or "stores" in line)) for key, name in EDIT_LINES},
               "loadedHere": sum(1 for line in text.splitlines() if "chunks for more than 300 s" in line and "loaded here" in line and start <= line[1:9] <= end),
               "longEdit": sum(1 for tick in ticks if "edit-loader" in tick["parts"]),
               "readLines": mesh.edit_reads("\n".join(line for line in text.splitlines() if "block edits in area" in line and start <= line[1:9] <= end)) or {},
               # Said once, as a server starts: read from its last start, wherever the window begins. A read CK refused the
               # server is said when it happens: counted in the window.
               "switches": mesh.switch_said(mesh.since_start(text)),
               "switchesInWindow": mesh.switch_said("\n".join(line for line in text.splitlines() if "as itself" in line and start <= line[1:9] <= end)),
               "turnedAway": turned_away(text, start, end),
               "tooMuchWaiting": too_much_waiting(text, start, end),
               "unsaved": unsaved_players(text, start, end),
               "tokenExpired": sum(1 for line in text.splitlines() if "app token expired" in line and start <= line[1:9] <= end),
               "lookupsFailed": sum(1 for line in text.splitlines() if "Could not resolve hostname" in line and start <= line[1:9] <= end)}
        for tick in ticks:
            cause, _ = long_cause(tick)
            into = row["longByCause"].setdefault(cause, [0, 0.0])
            into[0] += 1
            into[1] = round(into[1] + tick["ms"], 1)
        for m in meters:
            for name, values in m["groups"].items():
                if isinstance(values, dict) and mesh.PER_LINE.match(name):
                    for key, value in values.items():
                        if key.endswith("Now"):
                            row["now"][key] = value
                            row["most"][key] = max(row["most"].get(key, value), value)
                        elif key.endswith(("MaxUs", "MaxMs")):
                            row["most"][key] = max(row["most"].get(key, 0), value)
                        else:
                            row["sum"][key] = row["sum"].get(key, 0) + value
            if (m["tps"] < mesh.SLOW_TPS or m["p95"] >= 50) and places[sid] != "default":
                # The default server holds no player and is reported apart: its lines are counted, not listed.
                beside = near.get(sid) or {}
                peers = {beside[side]: slots[beside[side]] for side in ("west", "east", "north", "south") if beside.get(side) and slots.get(beside[side])}
                why = attribute(m, slots.get(sid), peers, ticks, slow)
                (under if m["tps"] < mesh.SLOW_TPS else over).append((m["at"], sid, m["tps"], m["p95"], m["max"], m["players"], why))
        for name in ("fleet", "signin", "hubs"):
            first, last = (m["groups"].get(name) or {} for m in (meters[0], meters[-1]))
            for key, value in last.items():
                row["since"][f"{name}.{key}"] = value if key in mesh.NOW.get(name, ()) or mesh.READING.search(key) else value - first.get(key, 0)
        row["busy"] = row["tick"] + (row["sum"].get("packetUs", 0) + row["sum"].get("taskUs", 0)) / (len(meters) * mesh.METER_TICKS) / 1000
        # The feature meter's groups this server wrote in the window, by name; and those this version of the tooling
        # has no line for, each key by its kind (a count added up, what is there now, a longest).
        folded = mesh.fold(meters)["groups"]
        row["groups"] = sorted(folded)
        row["unknown"] = {name: values for name, values in folded.items() if name not in mesh.KNOWN_GROUPS}
        step, free = row["sum"].get("seamStepTicks", 0), row["sum"].get("seamFreeTicks", 0)
        row["stepPct"] = None if not step + free else 100.0 * step / (step + free)
        rows[sid] = row
    for server in grid["servers"]:
        rows.setdefault(server["id"], None)
    return rows, sorted(under), sorted(over), stopped


def unsaved_report(everyone, record):
    """A player whose record is not saved gives nothing and takes nothing (cks-minecraft-mod PR 122): the gate's own
    group of the meter (`feat12`), and the players the servers' lines name. `everyone`: {id: row} of the servers
    that wrote a meter line in the window; `record`: the run's run.json."""
    out = ["\n### Players whose record was not saved (`feat12`, the mod's PR 122)\n"]

    def total(key):
        return sum(r["sum"].get(key) or 0 for r in everyone.values())

    def asked(times, micros):
        return f"{total(times):,}" + (f" at {total(micros) / total(times):.0f} millionths of a second each" if total(times) else "")

    out.append("- What to look for: on a mesh whose players carry little and whose records CK takes, nothing is stopped, nothing comes back, no swap is "
               "refused and no record is encoded to be measured: those four read 0, and no player is named below. Above 0 they say players were stopped; "
               "the lines under them say who, and why. The rest is what asking costs every player's packets, to read against the tick.")
    asked_off = (record.get("config") or {}).get("cluster.refuseTooBigTakes", (record.get("cluster") or {}).get("refuseTooBigTakes")) is False
    writing = sorted(sid for sid, r in everyone.items() if "unsavedGates" in r["sum"])
    if writing:
        most_stops, stops_at = max(((r["sum"].get("unsavedStops") or 0, sid) for sid, r in everyone.items()), default=(0, "-"))
        out.append(f"- the gate (`feat12`, on {len(writing)} of {len(everyone)} servers"
                   + (f"; not on {', '.join(sorted(set(everyone) - set(writing))[:12])}: a jar from before 2026-12-07" if len(writing) < len(everyone) else "")
                   + f"): **things stopped (`unsavedStops`) {total('unsavedStops'):,}**" + (f", most on {stops_at} ({most_stops:,})" if most_stops else "")
                   + f"; **items that came back to a player out of containers (`unsavedCameBack`) {total('unsavedCameBack'):,}; swaps not made because what "
                   f"would have come back would have made the record too big (`unsavedSwaps`) {total('unsavedSwaps'):,}; records encoded on the server's "
                   f"thread to learn whether they still fit (`unsavedMeasures`) {asked('unsavedMeasures', 'unsavedMeasureUs')}** (only for a player who "
                   "carries more than 65 KB in stacks that hold more than their kind)")
        gate = sorted(((r["sum"].get("unsavedGateUs") or 0) / (r["lines"] * mesh.METER_TICKS) / 1000, sid) for sid, r in everyone.items() if sid in writing)
        out.append(f"- what asking cost: packets that can take or give asked whether their player is unsaved (`unsavedGates`) {asked('unsavedGates', 'unsavedGateUs')}, "
                   f"{gate[-1][0]:.3f} ms a tick of the server's thread where it was most ({gate[-1][1]}) and {pct([ms for ms, _ in gate], 0.5):.3f} at the median; "
                   f"pick-ups asked about before the game makes them (`unsavedTakeAsks`) {asked('unsavedTakeAsks', 'unsavedTakeAskUs')}; stacks encoded to learn "
                   f"their weight (`unsavedWeighings`) {total('unsavedWeighings'):,}")
        out.append("- not in the meter: a pick-up left lying because the record would be too big with it has no key (`unsavedTakeAsks` counts the asking, "
                   "whatever the answer; a take out of a chest that is not made is a swap not made); and each player's asking has a share of the server's "
                   "thread of its own, five thousandths of a second a second, with no key for a player who used it up: their packet is then among the "
                   "things stopped; and a plain stack a player threw that is put back because its save was not taken is told to the player and not counted "
                   "here. The load client counts what its own bots were told (`told_too_much`, `told_unsaved`, `told_take_refused` in its `stats`)")
    else:
        out.append("- No `feat12` group in the window: a jar from before 2026-12-07 (the mod's PR 122), or the meter off.")
    big, gave, session, back, taken = (collections.Counter() for _ in range(5))
    largest = limit = 0
    for r in everyone.values():
        said = r["unsaved"]
        big.update(said["tooBig"])
        gave.update(said["giveWaited"])
        session.update(said["noSession"])
        back.update(said["cameBack"])
        taken.update(said["takenBack"])
        largest, limit = max(largest, said["tooBigKb"]), max(limit, said["limitKb"])

    def named(counts):
        return f"{len(counts):,} player(s)" + (f" ({', '.join(sorted(counts)[:8])}{', ...' if len(counts) > 8 else ''})" if counts else "")

    out.append(f"- **players the servers' own lines name as unsaved in the window: record too big {named(big)}**"
               + (f", the largest {largest:,} KB of {limit:,} KB" if big else "")
               + f"; **a give that waited too long for a save CK takes {named(gave)}; no save for want of a session {named(session)}**; items that came back "
               f"to them out of containers {sum(back.values()):,} of {len(back):,} player(s); things taken back out of the world as a player left unsaved "
               f"{sum(taken.values()):,} of {len(taken):,} player(s)")
    out.append("- the payload: " + ("`cluster.refuseTooBigTakes` asked OFF (a comparison run): a take that would make a record too big is made, and its player "
                                    "is then unsaved until they have thrown enough down" if asked_off else
                                    "`cluster.refuseTooBigTakes` as the jar has it (on by default since the mod's PR 122): a take that would make a record too "
                                    "big is refused, and its player stays saved") + ". `mesh.py switches` says what each server runs.")
    return out


def groups_report(everyone):
    """The feature meter's groups the servers wrote in the window, and any this version of the tooling has no line
    for, as a plain list of its keys and sums."""
    out = ["\n### The feature meter's groups\n"]
    wrote = collections.defaultdict(list)
    for sid, r in everyone.items():
        for name in r["groups"]:
            wrote[name].append(sid)
    order = sorted(wrote, key=lambda name: (int(name[4:] or 1), name))
    short = [name for name in order if len(wrote[name]) < len(everyone)]
    out.append(f"- groups in the window's meter lines: {', '.join(f'`{name}`' for name in order) or 'none'}"
               + ("; not on every server: " + "; ".join(f"`{name}` on {len(wrote[name])} of {len(everyone)} (not on "
                                                        f"{', '.join(sorted(set(everyone) - set(wrote[name]))[:8])})" for name in short) if short else
                  f", each on all {len(everyone)} servers" if order else ""))
    missing = sorted(mesh.KNOWN_GROUPS - set(wrote), key=lambda name: int(name[4:] or 1))
    if missing:
        out.append(f"- groups this version of the tooling knows that no server wrote: {', '.join(f'`{name}`' for name in missing)} (an older jar, or the meter off)")
    unknown = [name for name in order if name not in mesh.KNOWN_GROUPS]
    if not unknown:
        out.append("- unknown to this version of the tooling: none (it has a line for `feat` to `feat12`)")
    for name in unknown:
        keys = []
        for sid in wrote[name]:
            for key in everyone[sid]["unknown"][name]:
                if key not in keys:
                    keys.append(key)
        parts = []
        for key in keys:
            values = [everyone[sid]["unknown"][name][key] for sid in wrote[name] if key in everyone[sid]["unknown"][name]]
            how = mesh.kind(name, key)
            parts.append(f"{key} {mesh.show(max(values) if how == 'most' else sum(values), True)}")
        out.append(f"- **`{name}`: unknown to this version of the tooling** (it has no line for it; read the mod's docs/mesh-feature-meter.md), on {len(wrote[name])} of "
                   f"{len(everyone)} servers. Its keys as the meter wrote them, a count added up over the window and the servers, a key ending `Now` as it "
                   f"was at the window's end added up over the servers, one ending `MaxUs` or `MaxMs` the most: {', '.join(parts) or 'no key'}")
    return out


def rounds_report(script, folder, grid, start, end, every=56):
    """The rings' rounds, from the mod's tools/seam-rounds.py over every server's log: its own lines, and what they
    add up to. [{watch, rounds, exact, longest, others}] and the lines it printed."""
    lines, out = [], []
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for server in grid["servers"]:
            text = read_log(folder, server["id"])
            if text is None or "Redstone watch" not in text:
                continue
            path = Path(tmp) / f"{server['id']}.log"
            path.write_text("\n".join(line for line in text.splitlines() if "Redstone watch" in line) + "\n")
            paths.append(str(path))
        for at in range(0, len(paths), 40):
            result = subprocess.run([sys.executable, str(script)] + paths[at:at + 40] + ["--from", start, "--to", end, "--every", str(every)], capture_output=True, text=True, timeout=600)
            lines += [line.split("/")[-1] for line in result.stdout.splitlines()]
    for line in lines:
        found = re.match(r"\S+: (\S+): (\d+) rounds, (\d+) of them \d+ ticks \(.*?\), longest (\d+)(?:, others: (.*))?$", line)
        if found:
            out.append({"watch": found.group(1), "rounds": int(found.group(2)), "exact": int(found.group(3)), "longest": int(found.group(4)), "others": found.group(5) or ""})
        else:
            found = re.match(r"\S+: (\S+): seen (\d+) time", line)
            if found:
                out.append({"watch": found.group(1), "rounds": 0, "exact": 0, "longest": 0, "others": "no round"})
    return out, lines


def _natural_sort_key(name):
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def _discover_chunkstore_logs(grid, folder, exclude_ids=()):
    """Locate all ChunkStore shard logs from mesh.json `chunkstores` and conventional `chunkstore*.log[.gz]` files."""
    found = []
    seen = set(exclude_ids)
    for cs in mesh.mesh_chunkstores(grid):
        sid = cs.get("id")
        if not sid or sid in seen:
            continue
        text = read_log(folder, sid)
        if text is not None:
            found.append((sid, text))
            seen.add(sid)

    log_dir = Path(folder)
    if log_dir.is_dir():
        extra_ids = set()
        for entry in log_dir.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if not name.startswith("chunkstore"):
                continue
            if name.endswith(".log.gz"):
                sid = name[:-7]
            elif name.endswith(".log"):
                sid = name[:-4]
            else:
                continue
            if sid and sid not in seen:
                extra_ids.add(sid)
        for sid in sorted(extra_ids, key=_natural_sort_key):
            text = read_log(folder, sid)
            if text is not None:
                found.append((sid, text))
                seen.add(sid)
    return found


def dynamic_metrics(grid, folder, start="00:00:00", end="99:99:99"):
    """Parse dynamic meshing metrics from coordinator, all chunkstore shards, sim, and proxy logs in [start, end].

    Returns a dict with: activeCells, standbySims, loadedChunks (per-sim dict), loadedChunksTotal, loadedChunksMax,
    cellMigrations, cutoverMs (list + p50/p95/max), chunkStoreCommitP99Ms, staleEpochCount (and by-source/lines),
    walBytesMax, walCheckpoints, walEscalations, chunkstoreShards, proxyConnectedClients,
    plus failed=True whenever staleEpochCount > 0."""
    is_dyn = mesh.is_dynamic(grid)
    coord = grid.get("coordinator") or {}
    coord_id = coord.get("id")

    # Locate coordinator and all chunkstore shard logs (also detect conventional filenames even on an untagged plan).
    coord_text = None
    for cand in ([coord_id] if coord_id else []) + ["coordinator", "coord-1"]:
        t = read_log(folder, cand)
        if t is not None:
            coord_id = cand
            coord_text = t
            break

    sims = list(grid.get("sims") or [s for s in grid.get("servers") or [] if s.get("role") != "proxy" and not s.get("default")])
    proxies = list(grid.get("proxies") or [s for s in grid.get("servers") or [] if s.get("role") == "proxy"])
    exclude = {s["id"] for s in sims + proxies}
    if coord_id:
        exclude.add(coord_id)
    cs_logs = _discover_chunkstore_logs(grid, folder, exclude_ids=exclude)

    present = is_dyn or coord_text is not None or bool(cs_logs)
    active_cells = None
    active_cells_max = None
    standby_sims = None
    standby_sims_min = None
    loaded_chunks = {}
    proxy_clients = {}
    cutover_ms = []
    commit_p99_samples = []
    commit_single_samples = []
    stale_by_source = {}
    stale_lines = []
    coord_migrations = 0
    sim_migrations = 0
    wal_bytes_max = None
    wal_checkpoints = 0
    wal_escalations = 0
    chunkstore_shards = {}

    def note_stale(source_id, parsed):
        if parsed["staleEpochCount"] > 0:
            stale_by_source[source_id] = stale_by_source.get(source_id, 0) + parsed["staleEpochCount"]
            for line in parsed["staleEpochLines"]:
                stale_lines.append(f"{source_id}: {line}")

    if coord_text is not None:
        cp = mesh.parse_dynamic_log(coord_text, role="coordinator", start=start, end=end)
        active_cells = cp["activeCells"]
        active_cells_max = cp["activeCellsMax"]
        standby_sims = cp["standbySims"]
        standby_sims_min = cp["standbySimsMin"]
        coord_migrations = cp["cellMigrations"]
        cutover_ms.extend(cp["cutoverMs"])
        note_stale(coord_id, cp)

    for cs_sid, cs_text in cs_logs:
        csp = mesh.parse_dynamic_log(cs_text, role="chunkstore", start=start, end=end)
        commit_p99_samples.extend(csp["commitP99Samples"])
        commit_single_samples.extend(csp["commitSingleSamples"])
        note_stale(cs_sid, csp)
        if csp["walBytesMax"] is not None:
            wal_bytes_max = csp["walBytesMax"] if wal_bytes_max is None else max(wal_bytes_max, csp["walBytesMax"])
        if csp["walCheckpoints"] is not None:
            wal_checkpoints += csp["walCheckpoints"]
        if csp["walEscalations"] is not None:
            wal_escalations += csp["walEscalations"]
        chunkstore_shards[cs_sid] = {
            "chunkStoreCommitP99Ms": csp["chunkStoreCommitP99Ms"],
            "staleEpochCount": csp["staleEpochCount"],
            "walBytesMax": csp["walBytesMax"],
            "walCheckpoints": csp["walCheckpoints"],
            "walEscalations": csp["walEscalations"],
        }

    for sim in sims:
        sid = sim["id"]
        text = read_log(folder, sid)
        if text is None:
            continue
        sp = mesh.parse_dynamic_log(text, role="sim", start=start, end=end)
        if sp["loadedChunks"] is not None:
            loaded_chunks[sid] = sp["loadedChunks"]
        if sp["activeCells"] is not None or sp["standbySims"] is not None or sp["cellMigrations"] or sp["cutoverMs"] or sp["staleEpochCount"]:
            present = True
        if active_cells is None and sp["activeCells"] is not None:
            active_cells = sp["activeCells"]
            active_cells_max = sp["activeCellsMax"]
        if standby_sims is None and sp["standbySims"] is not None:
            standby_sims = sp["standbySims"]
            standby_sims_min = sp["standbySimsMin"]
        sim_migrations += sp["cellMigrations"]
        cutover_ms.extend(sp["cutoverMs"])
        commit_p99_samples.extend(sp["commitP99Samples"])
        commit_single_samples.extend(sp["commitSingleSamples"])
        note_stale(sid, sp)

    for proxy in proxies:
        pid = proxy["id"]
        text = read_log(folder, pid)
        if text is None:
            continue
        pp = mesh.parse_dynamic_log(text, role="proxy", start=start, end=end)
        if pp["proxyConnectedClients"] is not None:
            proxy_clients[pid] = pp["proxyConnectedClients"]
        note_stale(pid, pp)

    if active_cells is None and is_dyn:
        active_cells = len((grid.get("sim_pool") or {}).get("active") or [])
        active_cells_max = active_cells
    if standby_sims is None and is_dyn:
        standby_sims = len((grid.get("sim_pool") or {}).get("standby") or [])
        standby_sims_min = standby_sims

    cell_migrations = coord_migrations if coord_migrations else sim_migrations
    if cell_migrations == 0 and cutover_ms:
        cell_migrations = len(cutover_ms)

    if commit_p99_samples:
        commit_p99 = round(max(commit_p99_samples), 2)
    elif commit_single_samples:
        commit_p99 = round(pct(commit_single_samples, 0.99), 2)
    else:
        commit_p99 = None

    stale_total = sum(stale_by_source.values())
    failures = []
    if stale_total > 0:
        sources = ", ".join(f"{src}={cnt}" for src, cnt in sorted(stale_by_source.items()))
        failures.append(f"STALE_EPOCH violation: staleEpochCount={stale_total} (must be 0; sources: {sources})")

    return {
        "present": present,
        "activeCells": active_cells or 0,
        "activeCellsMax": active_cells_max or 0,
        "standbySims": standby_sims or 0,
        "standbySimsMin": standby_sims_min if standby_sims_min is not None else (standby_sims or 0),
        "loadedChunks": loaded_chunks,
        "loadedChunksTotal": sum(loaded_chunks.values()),
        "loadedChunksMax": max(loaded_chunks.values(), default=0),
        "cellMigrations": cell_migrations,
        "cutoverMs": cutover_ms,
        "cutoverMsP50": round(pct(cutover_ms, 0.5), 2) if cutover_ms else None,
        "cutoverMsP95": round(pct(cutover_ms, 0.95), 2) if cutover_ms else None,
        "cutoverMsMax": round(max(cutover_ms), 2) if cutover_ms else None,
        "chunkStoreCommitP99Ms": commit_p99,
        "chunkStoreCommitP99Samples": commit_p99_samples,
        "chunkstoreShards": chunkstore_shards,
        "walBytesMax": wal_bytes_max,
        "walCheckpoints": wal_checkpoints,
        "walEscalations": wal_escalations,
        "staleEpochCount": stale_total,
        "staleEpochBySource": stale_by_source,
        "staleEpochLines": stale_lines[:50],
        "proxyConnectedClients": proxy_clients,
        "proxyConnectedClientsTotal": sum(proxy_clients.values()),
        "failed": bool(failures),
        "failures": failures,
    }


def dynamic_report(dyn):
    """Markdown section for dynamic meshing metrics; flags any staleEpochCount > 0 as a failure."""
    out = ["\n### Dynamic meshing\n"]
    chunks_detail = ", ".join(f"{sid} {cnt:,}" for sid, cnt in sorted(dyn["loadedChunks"].items())) or "none"
    proxy_detail = ", ".join(f"{pid} {cnt:,}" for pid, cnt in sorted(dyn["proxyConnectedClients"].items())) or "none"
    out.append(f"- **activeCells**: {dyn['activeCells']:,} (max {dyn['activeCellsMax']:,}); "
               f"**standbySims**: {dyn['standbySims']:,} (min {dyn['standbySimsMin']:,})")
    out.append(f"- **loadedChunks**: total {dyn['loadedChunksTotal']:,}, max per sim {dyn['loadedChunksMax']:,} ({chunks_detail})")
    out.append(f"- **proxyConnectedClients**: total {dyn['proxyConnectedClientsTotal']:,} ({proxy_detail})")
    if dyn["cutoverMs"]:
        out.append(f"- **cellMigrations**: {dyn['cellMigrations']:,}; "
                   f"**cutoverMs**: {len(dyn['cutoverMs'])} sample(s), p50 {dyn['cutoverMsP50']} ms, p95 {dyn['cutoverMsP95']} ms, max {dyn['cutoverMsMax']} ms")
    else:
        out.append(f"- **cellMigrations**: {dyn['cellMigrations']:,}; **cutoverMs**: no samples in window")
    commit_s = f"{dyn['chunkStoreCommitP99Ms']} ms" if dyn["chunkStoreCommitP99Ms"] is not None else "n/a"
    shards = dyn.get("chunkstoreShards") or {}
    if len(shards) > 1:
        shard_p99 = ", ".join(
            f"{sid} {info['chunkStoreCommitP99Ms']} ms" if info.get("chunkStoreCommitP99Ms") is not None else f"{sid} n/a"
            for sid, info in sorted(shards.items(), key=lambda kv: _natural_sort_key(kv[0]))
        )
        out.append(f"- **chunkStoreCommitP99Ms**: {commit_s} ({len(shards)} shards: {shard_p99})")
    else:
        out.append(f"- **chunkStoreCommitP99Ms**: {commit_s}")
    if dyn.get("walBytesMax") is not None or dyn.get("walCheckpoints") or dyn.get("walEscalations"):
        wal_max_s = f"{dyn['walBytesMax']:,} B" if dyn.get("walBytesMax") is not None else "n/a"
        out.append(f"- **chunkStore WAL**: `walBytesMax` {wal_max_s}, `walCheckpoints` {dyn.get('walCheckpoints', 0):,}, "
                   f"`walEscalations` {dyn.get('walEscalations', 0):,}")
    if dyn["staleEpochCount"] > 0:
        sources = ", ".join(f"{src} {cnt}" for src, cnt in sorted(dyn["staleEpochBySource"].items()))
        out.append(f"- **FAILURE: STALE_EPOCH count (`staleEpochCount`): {dyn['staleEpochCount']:,} (must be 0; {sources})**")
        for line in dyn["staleEpochLines"][:20]:
            out.append(f"  - `{line}`")
    else:
        out.append("- **STALE_EPOCH count (`staleEpochCount`)**: 0 (PASS)")
    return out


def report(grid, rows, under, over, stopped, start, end, rounds=None, record=None, dynamic=None):
    """The window as markdown lines. `record` is the run's run.json, for what the payload asked of a switch."""
    out = []
    game = {sid: r for sid, r in rows.items() if r and r["place"] != "default"}
    silent = [sid for sid, r in rows.items() if r is None]
    out.append(f"## {start} to {end}: {len(game)} game servers read (no meter line in the window: {', '.join(silent) or 'none'})\n")
    if not game:
        if dynamic and dynamic.get("present"):
            out.extend(dynamic_report(dynamic))
        return out
    clean = [sid for sid, r in game.items() if not r["under"] and not r["over"]]
    missed = sorted(((sid, r) for sid, r in game.items() if r["under"] or r["over"]), key=lambda item: -(item[1]["under"] + item[1]["over"]))
    out.append(f"- **Pace lines kept on {len(clean)} of {len(game)} game servers** (no ten-second line under 19.5, none at p95 50 ms or over); **missed on {len(missed)}**"
               + (": " + ", ".join(f"{sid} ({r['under']} under, {r['over']} over)" for sid, r in missed[:12]) if missed else "") + ".")
    out.append(f"- Lines read: {sum(r['lines'] for r in game.values()):,}; under 19.5: {sum(r['under'] for r in game.values())} on {sum(1 for r in game.values() if r['under'])} server(s); "
               f"p95 at or over 50 ms: {sum(r['over'] for r in game.values())} on {sum(1 for r in game.values() if r['over'])} server(s).")
    out.append(f"- Players a game server: mean {sum(r['players'] for r in game.values()) / len(game):.1f}, least {min(r['players'] for r in game.values()):.0f}, "
               f"median {pct([r['players'] for r in game.values()], 0.5):.0f}, most {max(r['players'] for r in game.values()):.0f} (most in any line {max(r['playersMost'] for r in game.values())}).")
    out.append(f"- Servers that stopped, crashed or started in the window: {len(stopped)}" + "".join(f"\n  - {line}" for line in stopped[:20]))
    out.append("\n| server | place | players mean (most) | lines | lowest | under 19.5 | p95 median, worst | at 50+ | tick / busy ms | longest tick ms | ticks of 100 ms+ |\n"
               "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    worst = missed + sorted(((sid, r) for sid, r in game.items() if sid in clean), key=lambda item: -item[1]["p95Worst"])[:8]
    worst += [(sid, r) for sid, r in rows.items() if r and r["place"] == "default"]
    for sid, r in worst:
        out.append(f"| {sid} | {r['place']} | {r['players']:.0f} ({r['playersMost']}) | {r['lines']} | {r['lowest']} | {r['under']} | {r['p95Median']}, {r['p95Worst']} | {r['over']} | "
                   f"{r['tick']:.1f} / {r['busy']:.1f} | {r['longest']:.0f} | {r['longTicks']} |")
    out.append("\nEvery line that missed, with what it is put down to:")
    both = sorted(under + over)
    for at, sid, tps, p95, longest, players, why in both[:120]:
        out.append(f"- {at} {sid} ({rows[sid]['place']}) tps {tps} p95 {p95} longest {longest:.0f} ms players {players}: {'; '.join(why) or 'no cause named'}")
    if len(both) > 120:
        out.append(f"- ... and {len(both) - 120} more (the json)")
    unnamed = sum(1 for line in both if len(line[6]) <= 1)
    out.append(f"\nOf {len(both)} line(s) that missed on game servers, {len(both) - unnamed} name a cause beside the tick's shares and {unnamed} do not.")
    for sid, r in rows.items():
        if r and r["place"] == "default":
            out.append(f"\nThe default server `{sid}` (no player; judged apart): {r['under']} line(s) under 19.5 and {r['over']} at p95 50 ms or over of {r['lines']}; "
                       f"tick {r['tick']:.1f} ms, chunks loaded now {r['now'].get('chunksNow', 0):,}, copies of players now {r['now'].get('playerCopiesNow', 0):,}; a tick's phases: "
                       + ", ".join(f"{name} {r['sum'].get(key, 0) / (r['lines'] * mesh.METER_TICKS) / 1000:.1f} ms" for key, name in PHASES if r["sum"].get(key, 0) / (r["lines"] * mesh.METER_TICKS) / 1000 >= 0.5))

    everyone = {sid: r for sid, r in rows.items() if r}
    out.append("\n### Ticks of 100 ms or more (`long tick` lines), by cause\n")
    total_long = sum(r["longTicks"] for r in everyone.values())
    unwritten = sum(r["longTicksUnwritten"] for r in everyone.values())
    out.append(f"- {total_long:,} written on {sum(1 for r in everyone.values() if r['longTicks'])} server(s), {sum(r['longMs'] for r in everyone.values()):,.0f} ms together; "
               f"{unwritten:,} more not written (20 a minute are)." if total_long or unwritten else "- None in the window (a jar without the line writes none).")
    by_cause = collections.defaultdict(lambda: [0, 0.0, set()])
    for sid, r in everyone.items():
        for cause, (count, ms) in r["longByCause"].items():
            by_cause[cause][0] += count
            by_cause[cause][1] += ms
            by_cause[cause][2].add(sid)
    if by_cause:
        out.append("\n| cause (the tick's largest part) | ticks | ms together | servers |\n| --- | --- | --- | --- |")
        for cause, (count, ms, servers) in sorted(by_cause.items(), key=lambda item: -item[1][1]):
            out.append(f"| {cause} | {count:,} | {ms:,.0f} | {len(servers)} |")
        out.append("\n| server | ticks of 100 ms+ | ms together | by cause |\n| --- | --- | --- | --- |")
        for sid, r in sorted(everyone.items(), key=lambda item: -item[1]["longMs"])[:15]:
            if r["longTicks"]:
                out.append(f"| {sid} | {r['longTicks']} | {r['longMs']:,.0f} | "
                           + ", ".join(f"{cause} {count} ({ms:,.0f} ms)" for cause, (count, ms) in sorted(r["longByCause"].items(), key=lambda item: -item[1][1])[:5]) + " |")

    def total(key, where="sum", of=None):
        return sum((r[where].get(key) or 0) for r in (of or game).values())

    out.append("\n### Fluids stored as sources (`feat9`)\n")
    fluid_keys = sorted({key for r in everyone.values() for key in r["sum"] if key.startswith("fluid") and key not in ("fluidTicks", "fluidEdge", "fluidOver")})
    if fluid_keys:
        out.append("- " + ", ".join(f"{key} {total(key, 'sum', everyone):,}" for key in fluid_keys)
                   + f"; waiting their turn now {total('fluidWaitingNow', 'now', everyone):,} (most {max((r['most'].get('fluidWaitingNow') or 0) for r in everyone.values()):,}); "
                   f"linked servers that store fluids the other way now {total('fluidPeersOtherNow', 'now', everyone):,}; fluid ticks run {total('fluidTicks', 'sum', everyone):,}")
        stored = total("fluidSources", "sum", everyone) + total("fluidConsequences", "sum", everyone)
        flows = total("fluidFlows", "sum", everyone)
        out.append(f"- Rows this stored for fluids: {stored:,} (sources and what flows made); flowing blocks left out: {flows:,}"
                   + (f", {flows / stored:.1f} for each row stored" if stored else "") + f". Edits sent to CK in all (`voxOut`): {total('voxOut', 'sum', everyone):,}.")
    else:
        out.append("- No `feat9` group in the window: a jar without sources-only fluid storage, or the meter off.")

    out.append("\n### Block cache and stored edits\n")
    on_most = sorted(((r["most"].get("cacheOnMaxUs", 0), sid) for sid, r in game.items()), reverse=True)
    out.append(f"- cache hand-over on the server thread: longest in a meter line {on_most[0][0] / 1000:.2f} ms ({on_most[0][1]}); "
               f"`Block cache: handing ...` lines (1 ms or more): {sum(r['handovers'] for r in everyone.values())} on {sum(1 for r in everyone.values() if r['handovers'])} server(s), "
               f"longest {max(r['handoverLongest'] for r in everyone.values()):.1f} ms, {sum(r['handoversCollected'] for r in everyone.values())} with a collection in them")
    out.append(f"- stored-edit reads {total('editReads'):,} (whole {total('editWhole'):,}), rows read {total('editRows'):,}, news {total('editNews'):,}, put in {total('editSet'):,}, "
               f"sent on to owners {total('editSent'):,}, taken {total('editTaken'):,}, reads failed {total('editFailed'):,}; "
               f"longest tick's share of putting rows in {max((r['most'].get('editApplyMaxUs') or 0) for r in game.values()) / 1000:.2f} ms")
    read_lines = {key: sum(r["readLines"].get(key, 0) for r in everyone.values()) for key in ("reads", "whole", "rows", "new", "putIn", "waiting", "sent", "forOthers", "forOthersRows")}
    out.append(f"- the reads' own lines (a read that brought rows): {read_lines['reads']:,} ({read_lines['whole']:,} whole), {read_lines['rows']:,} rows, {read_lines['new']:,} new, "
               f"{read_lines['putIn']:,} put in, {read_lines['sent']:,} sent to the servers that run them; **read for another server (`@<id>` in the area's name): "
               f"{read_lines['forOthers']:,} reads, {read_lines['forOthersRows']:,} rows** on {sum(1 for r in everyone.values() if r['readLines'].get('forOthers'))} server(s)")
    waiting = sorted(((r["now"].get("editWaitingNow") or 0, sid) for sid, r in everyone.items()), reverse=True)
    out.append(f"- edits waiting for their chunks: at the window's end {sum(count for count, _ in waiting):,}"
               + (" (" + ", ".join(f"{sid} {count}" for count, sid in waiting[:8] if count) + ")" if waiting[0][0] else "")
               + f", most on one server in the window {max((r['most'].get('editWaitingNow') or 0) for r in everyone.values()):,}; late {total('editLate')}, missed {total('editMissed')}, "
               f"un-echoed {total('editUnechoed')} (now {total('editUnechoedNow', 'now')})")

    def has(key, where="sum"):
        return sum(1 for r in everyone.values() if key in r[where])

    def most(key, where="most"):
        value, sid = max(((r[where].get(key) or 0, sid) for sid, r in everyone.items()), default=(0, "-"))
        return value, sid

    # CK's mark (blocks.editCompleteThrough, the mod's PR 100): off in the mod unless a payload asks.
    marked = sum(1 for r in everyone.values() if r["switches"]["mark"])
    unanswered = sorted(sid for sid, r in everyone.items() if r["switches"]["markUnanswered"])
    if has("editMarked"):
        out.append(f"- CK's mark (`blocks.editCompleteThrough`): {marked} of {len(everyone)} servers say they read from it; reads that asked from the mark "
                   f"{total('editMarked', 'sum', everyone):,}, checks by the server's own rule {total('editOwnRule', 'sum', everyone):,}, **rows behind the mark "
                   f"(`editBehindMark`, must read 0): {total('editBehindMark', 'sum', everyone):,}**, the furthest {most('editBehindMarkMsNow')[0]:,} ms"
                   + (f"; CK does not answer the mark on {', '.join(unanswered[:12])}" if unanswered else ""))
    else:
        out.append("- CK's mark: no `editMarked` in the window's `feat8[...]` (a jar from before 2026-12-03, or the meter off)")
    # A server's own reads (blocks.editServerReads, PR 128). A jar from the mod's PR 133 on counts them in the meter
    # (feat11: editAsServer, editAsServerRefused, editAsServerFailed, editFellBack, editAsServerNow), and those keys
    # are read where a server writes them. A jar before it does not: what it says of them is in its log, and in the
    # reads its neighbours no longer make for it. The line says which it used.
    reading = sum(1 for r in everyone.values() if r["switches"]["reads"])
    started = [r for r in everyone.values() if r["switches"]["startRead"]]
    no_fleet = sorted(sid for sid, r in everyone.items() if r["switches"]["readsNoFleet"])
    refused = sorted(sid for sid, r in everyone.items() if r["switchesInWindow"]["readsRefused"])
    codes = collections.Counter()
    for r in everyone.values():
        codes.update(r["switchesInWindow"]["refusedCodes"])
    out.append(f"- a server's own reads (`blocks.editServerReads`): {reading} of {len(everyone)} servers say they read as themselves; {len(started)} read their own "
               f"ground as they started ({sum(r['switches']['startAreas'] for r in started):,} areas); **CK refused a server's read in the window: "
               f"{sum(r['switchesInWindow']['readsRefused'] for r in everyone.values())} time(s) on {len(refused)} server(s)**"
               + (f" ({', '.join(f'{code} {count}' for code, count in sorted(codes.items()))}: {', '.join(refused[:12])})" if refused else "")
               + f", taken again {sum(r['switchesInWindow']['readsAgain'] for r in everyone.values())}; the switch on with no fleet session on {len(no_fleet)}"
               + (f" ({', '.join(no_fleet[:12])})" if no_fleet else "")
               + f"; reads made for another server (`editReadsFor`) {total('editReadsFor', 'sum', everyone):,}, not made because it read its own "
               f"(`editReadsNotMade`) {total('editReadsNotMade', 'sum', everyone):,}. "
               + (f"**From the meter (`feat11`, on {has('editAsServer')} of {len(everyone)} servers): pages asked as itself {total('editAsServer', 'sum', everyone):,}, "
                  f"refused by CK {total('editAsServerRefused', 'sum', everyone):,}, failed {total('editAsServerFailed', 'sum', everyone):,}, reads that fell back to a "
                  f"player's token (`editFellBack`) {total('editFellBack', 'sum', everyone):,}; reading their own ground with no player at the window's end "
                  f"(`editAsServerNow`) {total('editAsServerNow', 'now', everyone):,} server(s)**"
                  + ("; the servers without these keys are counted from their log lines above" if has("editAsServer") < len(everyone) else "; the counts before it are from "
                     "the servers' log lines")
                  if has("editAsServer") else "Counted from the servers' log lines: this jar's meter does not count the pages a server asked as itself (the mod's PR 133 does)"))
    # The row a read leaves alone for 35 seconds after an edit (feat11, PRs 130 and 132): a server remembers up to
    # mesh.HELD_CAP edits of each kind, and one that is full judges the rows of the edits it dropped as before.
    if has("editHeardKeptNow", "now") or has("editReplacedKeptNow", "now"):
        own, own_at = most("editReplacedKeptNow")
        heard, heard_at = most("editHeardKeptNow")
        reporting = max(has("editHeardKeptNow", "now"), has("editReplacedKeptNow", "now"))
        out.append(f"- rows a read left alone after an edit (`feat11`, on {reporting} of {len(everyone)} servers): after an own edit "
                   f"{total('editReplacedLeft', 'sum', everyone):,}, after a heard one {total('editHeardLeft', 'sum', everyone):,}; heard edits noted "
                   f"{total('editHeardNoted', 'sum', everyone):,}; **own edits remembered: most on one server {own:,} of {mesh.HELD_CAP:,} ({100 * own / mesh.HELD_CAP:.1f}%"
                   f"{', ' + own_at if own else ''}), at the window's end {total('editReplacedKeptNow', 'now', everyone):,} in all; heard edits remembered: most on one server {heard:,} of "
                   f"{mesh.HELD_CAP:,} ({100 * heard / mesh.HELD_CAP:.1f}%{', ' + heard_at if heard else ''}), at the window's end {total('editHeardKeptNow', 'now', everyone):,} in all**")
    else:
        out.append("- rows a read left alone after an edit: no `feat11` group in the window (a jar from before 2026-12-06, or the meter off)")
    if has("editSentAgain"):
        out.append(f"- edits CK held none of when they were looked up: sent again {total('editSentAgain', 'sum', everyone):,}, still not held after three tries "
                   f"(`editNotHeld`) {total('editNotHeld', 'sum', everyone):,}")

    lines_of = {name: sum(r["editLines"][name] for r in everyone.values()) for _, name in EDIT_LINES}
    out.append("- lines kept: " + ", ".join(f"{name} {count:,}" for name, count in lines_of.items()) + f"; five-minute lines that name a chunk `loaded here` (a defect): "
               f"{sum(r['loadedHere'] for r in everyone.values())}; long ticks the reads had a part in (`edit-loader=`): {sum(r['longEdit'] for r in everyone.values())}")
    trouble = []
    for sid, r in everyone.items():
        for key, limit, words in (("editApplyMaxUs", 25_000, "a tick's share of putting rows in over 25 ms"), ("cacheOnMaxUs", 1_000, "a cache hand-over of 1 ms or more"),
                                  ("cacheQueueMaxUs", 1_000, "the cache's append of 1 ms or more"), ("editLateMsNow", 30_000, "an edit 30 s or more behind its read")):
            if (r["most"].get(key) or 0) >= limit:
                trouble.append(f"{sid}: {words} ({(r['most'][key]) / 1000:.1f} ms)")
        for key, words in (("editMissed", "edits only a whole read brought"), ("fluidOrderRanOut", "orders that ran out"), ("fluidAreasRanOut", "areas whose order ran out"),
                           ("editBehindMark", "rows CK recorded later than its mark allows"), ("editNotHeld", "edits CK still held none of after three tries")):
            if r["sum"].get(key):
                trouble.append(f"{sid}: {words} {r['sum'][key]}")
        for key, words in (("editPeersOldNow", "linked servers on an older jar"), ("fluidPeersOtherNow", "linked servers that store fluids the other way")):
            if r["now"].get(key):
                trouble.append(f"{sid}: {words} {r['now'][key]}")
        for key, words in (("editReplacedKeptNow", "own edits"), ("editHeardKeptNow", "heard edits")):
            if (r["most"].get(key) or 0) >= mesh.HELD_CAP:
                trouble.append(f"{sid}: as many {words} remembered as it may hold ({mesh.HELD_CAP:,}): the oldest are dropped, and their rows judged as before the rule")
        # A read CK refused the server: from the meter where the jar counts it, else from its log (said once a refusal).
        refusals = r["sum"]["editAsServerRefused"] if "editAsServerRefused" in r["sum"] else r["switchesInWindow"]["readsRefused"]
        if refusals:
            trouble.append(f"{sid}: CK refused its read as itself {refusals} time(s)")
    out.append(f"- what the stored-edits agent's watch file calls trouble: {len(trouble)}" + ("".join(f"\n  - {line}" for line in trouble[:40]) + (f"\n  - ... and {len(trouble) - 40} more" if len(trouble) > 40 else "")))

    out.append("\n### Players a handoff lost, tokens, lookups\n")
    kicked = sum(len(r["keptOut"]["kicked"]) for r in everyone.values())
    standing = [(sid, name, count) for sid, r in everyone.items() for name, count in r["keptOut"]["standing"].items()]
    timed = [(sid, name, count) for sid, r in everyone.items() for name, count in r["keptOut"]["timedOut"].items()]
    out.append(f"- `lost <player> to another server` (a player told to join again): {kicked}")
    out.append(f"- players whose record could not be saved for want of a session more than twice on one server (left standing on a closed connection): {len(standing)}"
               + (": " + ", ".join(f"{name} on {sid} ({count} lines)" for sid, name, count in standing[:12]) if standing else ""))
    out.append(f"- names with three or more logins that timed out on one server: {len(timed)}" + (": " + ", ".join(f"{name} on {sid} ({count})" for sid, name, count in timed[:12]) if timed else ""))
    out.append(f"- `app token expired`: {sum(r['tokenExpired'] for r in everyone.values())}; `Could not resolve hostname`: {sum(r['lookupsFailed'] for r in everyone.values())} "
               f"on {sum(1 for r in everyone.values() if r['lookupsFailed'])} server(s); token refreshes {total('fleet.tokenRefreshes', 'since', everyone):,}, "
               f"failed {total('fleet.tokenRefreshFailed', 'since', everyone):,}; sign-ins sent {total('signin.sent', 'since', everyone):,}")

    out.append("\n### Fleet sessions and sign-ins (what the window added, the default server too)\n")
    out.append("- " + ", ".join(f"{key.split('.')[1]} {total(key, 'since', everyone):,}" for key in (
        "fleet.up", "fleet.here", "fleet.carried", "fleet.uncarried", "fleet.idle", "fleet.carries", "fleet.carryOk", "fleet.carryFailed", "fleet.recarried", "fleet.released",
        "fleet.releasedLate", "fleet.left", "fleet.refreshes", "fleet.refreshFailed", "fleet.reopened", "fleet.hubReconnects", "fleet.sendRefused", "fleet.noRoom", "fleet.tableFull",
        "fleet.lostReports", "fleet.withdrawn", "fleet.gqlBusy")))
    out.append("- a player's calls and tokens (the jar of 2026-12-02; all should read 0 while CK's addresses stand): " + ", ".join(
        f"{key.split('.')[1]} {total(key, 'since', everyone):,}" for key in (
            "fleet.tokenRefreshes", "fleet.tokenRefreshFailed", "fleet.tokenRefreshUnreachable", "fleet.tokenRefreshRefused", "fleet.tokenExpired", "fleet.apiUnreachable",
            "fleet.rediscovered", "fleet.fellBack", "fleet.wentBack", "fleet.leftAhead", "fleet.strays", "fleet.displaced", "fleet.releasedOther", "fleet.notPresent",
            "fleet.reassertLost", "fleet.gqlArrival", "fleet.gqlJoin", "fleet.gqlSteady", "fleet.hubCalls", "fleet.apiCalls", "fleet.reasserts")))
    # What each fleet session's socket did not take (the mod's jar of 2026-12-06, the last three keys of fleet[...]): a
    # send deferred went late and was kept; a send that failed lost the messages in it, an edit among them.
    socket_keys = ("fleet.sendsDeferred", "fleet.sendsFailed", "fleet.messagesDropped")
    if any(key in r["since"] for r in everyone.values() for key in socket_keys):
        moved = sorted(sid for sid, r in everyone.items() if any(r["since"].get(key) for key in socket_keys[1:]))
        late = sorted(((r["since"].get(socket_keys[0]) or 0, sid) for sid, r in everyone.items() if r["since"].get(socket_keys[0])), reverse=True)
        out.append("- what the sessions' sockets did not take (sendsFailed and messagesDropped should read 0; a send deferred went late and was kept): "
                   + ", ".join(f"{key.split('.')[1]} {total(key, 'since', everyone):,}" for key in socket_keys)
                   + f"; servers that failed a send: {', '.join(moved) or 'none'}; most deferred: " + (", ".join(f"{sid} {count:,}" for count, sid in late[:6]) or "none"))
    else:
        out.append("- what the sessions' sockets did not take: no `sendsDeferred` in the window's `fleet[...]` (a jar from before 2026-12-06, or no fleet session)")
    out.append("- sign-ins: " + ", ".join(f"{key.split('.')[1]} {total(key, 'since', everyone):,}" for key in ("signin.sent", "signin.ok", "signin.told", "signin.retried", "signin.gaveUp",
                                                                                                             "signin.openFailed", "signin.waitedMs")))
    # The sign-in line and the sign-in made ahead of the old one's end (the mod's jars of 2026-12-04 and 2026-12-06).
    line_keys = ("signin.lined", "signin.ticketed", "signin.early")
    if any(key in r["since"] for r in everyone.values() for key in line_keys):
        out.append("- CK's sign-in line and early sign-ins (lined: answers that named a place in the line; ticketed stays 0 while `signIn.queueTicket` is off; early: "
                   "sessions changed over ahead of a sign-in's 23 hours, 0 on a shorter run): "
                   + ", ".join(f"{key.split('.')[1]} {total(key, 'since', everyone):,}" for key in line_keys))
    # Joining players a server could not take at once, from its own lines: held at login, turned away with a place in
    # CK's sign-in line, turned away busy, told the world is full. A player turned away with a place is told when to
    # join again; one who is turned away again and again came back sooner than told, and each time cost CK a sign-in.
    held, lined, busy, full = collections.Counter(), collections.Counter(), collections.Counter(), collections.Counter()
    waits, ahead = [], 0
    for r in everyone.values():
        away = r["turnedAway"]
        held.update(away["held"])
        lined.update(away["lined"])
        busy.update(away["busy"])
        full.update(away["full"])
        waits += away["waits"]
        ahead = max(ahead, away["ahead"])

    def most_often(counts):
        name, times = counts.most_common(1)[0]
        return f"{times} time(s) ({name})"

    out.append(f"- joins CK's sign-in line held: at login, their sign-in asked again, {sum(held.values()):,} of {len(held):,} player(s); **turned away with a place in the "
               f"line: {sum(lined.values()):,} join(s) of {len(lined):,} player(s)**"
               + (f", told to wait {pct(waits, 0.5)} s at the median and {max(waits)} s at the longest, {ahead:,} ahead at the most; one player at the most "
                  f"{most_often(lined)}, {sum(1 for times in lined.values() if times > 2):,} player(s) more than twice (a player who waits as told is turned away once "
                  f"or twice)" if lined else "")
               + f"; turned away busy with no place {sum(busy.values()):,} of {len(busy):,} player(s)")
    out.append(f"- **joins told the shared world is full: {sum(full.values()):,} of {len(full):,} player(s)**"
               + (f", one player at the most {most_often(full)}" if full else "") + " (the app at its compute ceiling, or the organization at its player limit; "
               "`hubs full` below counts the calls)")
    # Players a server disconnected for what their game left waiting while it moved them to the next server (the
    # relay's bound, the mod's PR 136). A bot's own traffic does that, not the mesh: it should read 0, and the load
    # clients count the same as `told_too_much_waiting`.
    one, every = collections.Counter(), collections.Counter()
    waited = []
    for r in everyone.values():
        much = r.get("tooMuchWaiting") or {"one": {}, "all": {}, "bytes": []}
        one.update(much["one"])
        every.update(much["all"])
        waited += much["bytes"]
    out.append(f"- **players disconnected for what their game left waiting while a server moved them on: {sum(one.values()) + sum(every.values()):,} time(s), "
               f"{len(set(one) | set(every)):,} player(s)** (past their own bound {sum(one.values()):,}, past the bound for all players and theirs the most "
               f"{sum(every.values()):,}"
               + (f"; {max(waited):,} bytes had waited at the most; one player at the most {most_often(one + every)}" if waited else "")
               + "; should read 0: it is the player's own game that sent too much, `told_too_much_waiting` in the load clients' `stats`)")
    # The hubs' calls (hubs[...], since each server started): a hub that could not start, and the app's compute ceiling,
    # at which a player is told the world is full (the mod's PR 127).
    hub_keys = ("hubs.calls", "hubs.told", "hubs.unanswered", "hubs.startFailed", "hubs.full")
    if any(key in r["since"] for r in everyone.values() for key in hub_keys):
        ceiling = sorted(sid for sid, r in everyone.items() if r["since"].get("hubs.full") or r["since"].get("hubs.startFailed"))
        out.append("- hub calls (startFailed: a hub that could not start; full: the app's compute ceiling, where a player is told the world is full; both should read 0): "
                   + ", ".join(f"{key.split('.')[1]} {total(key, 'since', everyone):,}" for key in hub_keys if any(key in r["since"] for r in everyone.values()))
                   + f"; servers with a start that failed or the ceiling met: {', '.join(ceiling[:12]) or 'none'}")
    # Stacks a player threw (feat4): shared through CK's region, or kept on the thrower's own server because the region
    # holds as many as it may (the mod's PR 105).
    if has("dropShared"):
        out.append(f"- stacks players threw (`feat4`): shared {total('dropShared', 'sum', everyone):,}, kept on their own server's ground because the region was full "
                   f"(`dropKept`) {total('dropKept', 'sum', everyone):,}, refused {total('dropRefused', 'sum', everyone):,}")
    # The order of the world's writes and a player's record (feat10, the mod's jar of 2026-12-04 and its PR 119).
    if has("orderGives"):
        out.append(f"- the world's writes and a player's record (`feat10`): things given to the world {total('orderGives', 'sum', everyone):,}, answered for by CK "
                   f"{total('orderHeld', 'sum', everyone):,}, taken back {total('orderTakenBack', 'sum', everyone):,}, **records that went on with a give unanswered "
                   f"(`orderWentOn`, should read 0): {total('orderWentOn', 'sum', everyone):,}**; longest hold {most('orderHeldMaxUs')[0] / 1000:,.0f} ms"
                   f"{' (' + most('orderHeldMaxUs')[1] + ')' if most('orderHeldMaxUs')[0] else ''}; records that waited for a write {total('orderWaits', 'sum', everyone):,}, the longest {most('orderWaitMaxUs')[0] / 1000:,.0f} ms")

    out.extend(unsaved_report(everyone, record or {}))

    out.append("\n### Seam\n")
    steps = sorted((r["stepPct"], sid) for sid, r in game.items() if r["stepPct"] is not None)
    out.append((f"- servers with timed ticks over a line: {len(steps)}; ticks in step: median {pct([s for s, _ in steps], 0.5):.1f}%, under half on {sum(1 for s, _ in steps if s < 50)}; least "
                + ", ".join(f"{sid} {share:.1f}%" for share, sid in steps[:6])) if steps else "- no timed tick")
    out.append(f"- let-gos {total('seamLetGos'):,}, take-backs {total('seamTakeBacks'):,}, tick numbers skipped {total('seamSkipped'):,}, schedule moved {total('seamMovedUs') / 1000:,.0f} ms, "
               f"refused {total('seamRefused'):,}, longest single wait {max((r['most'].get('seamWaitMaxUs') or 0) for r in game.values()) / 1000:.1f} ms, piston moves {total('pistonMoves'):,}")
    waited = sum(r["longWaited"] for r in everyone.values())
    collected = sum(r["longCollected"] for r in everyone.values())
    capped = sorted(sid for sid, r in everyone.items() if r["longTicksUnwritten"])
    out.append(f"- long ticks that waited 50 ms or more for a neighbour: {waited}; with a collection in them: {collected} (half the tick or more: "
               f"{sum(r['longCollectedMost'] for r in everyone.values())}); servers with more than 20 in a minute: {', '.join(capped) or 'none'}")
    # A let-go with the neighbour's own long tick within a second before it is the neighbour's slowness; one without is the rule's or the link's.
    with_tick = without = 0
    for sid, r in everyone.items():
        for at, peer, _ in r["seam"]["letGos"]:
            there = (rows.get(peer) or {}).get("longAt") or []
            if any(0 <= seconds(at) - tick <= 1 for tick in there):
                with_tick += 1
            else:
                without += 1
    out.append(f"- let-gos the logs tell (`went on without it after N ms`): {with_tick + without}; the neighbour had a tick of 100 ms or more within the second before: {with_tick}; "
               f"it had none: {without}")
    warmed = sorted(r["seam"]["warmedMs"] for r in everyone.values() if r["seam"]["warmedMs"] is not None)
    out.append(f"- warmed up at start (a ghost and a copy made and taken away): {len(warmed)} of {len(everyone)} servers" + (f", {warmed[0]} to {warmed[-1]} ms" if warmed else "")
               + f"; the warm-up failed on {sum(1 for r in everyone.values() if r['seam']['warmFailed'])}")
    roomy = {sid: r["seam"]["headRoom"] for sid, r in everyone.items() if r["seam"]["headRoom"]}
    if roomy:
        cut = sorted(((room["cut"], sid) for sid, room in roomy.items() if room["cut"]), reverse=True)
        out.append(f"- head room (`cutTicks`): {len(roomy)} server(s) write the line; a move was held back in the window on {len(cut)}"
                   + (": " + ", ".join(f"{sid} {count} (last cut {roomy[sid]['lastCutMs']:g} ms, ahead {roomy[sid]['aheadMs']:g} ms"
                                       + (f", in step {rows[sid]['stepPct']:.0f}%" if rows[sid]["stepPct"] is not None else "") + ")" for count, sid in cut[:16]) if cut else ""))
    else:
        out.append("- head room: no `head room: cutTicks=` line (a jar without it)")
    out.append(f"- columns copies asked a neighbour for again (`askedAgain`, the last count of each neighbour added up): {sum(r['seam']['askedAgain'] for r in everyone.values()):,}; "
               f"`differed from it; copying it again`: {sum(r['seam']['differed'] for r in everyone.values()):,}")
    if rounds is not None:
        counted = [one for one in rounds if one["rounds"]]
        out.append(f"- rings' rounds (the mod's tools/seam-rounds.py): {len(rounds)} watched block(s), {len(counted)} with a round; "
                   + (f"{sum(one['exact'] for one in counted):,} of {sum(one['rounds'] for one in counted):,} rounds the usual length "
                      f"({100 * sum(one['exact'] for one in counted) / max(1, sum(one['rounds'] for one in counted)):.1f}%); every round exact on {sum(1 for one in counted if one['exact'] == one['rounds'])} "
                      f"block(s); longest round {max(one['longest'] for one in counted)} ticks ({max(counted, key=lambda one: one['longest'])['watch']})" if counted else "none counted"))
        still = [one["watch"] for one in rounds if not one["rounds"]]
        if still:
            out.append(f"- watched and no round in the window: {', '.join(still[:20])}{', ...' if len(still) > 20 else ''}")

    out.extend(groups_report(everyone))

    out.append("\n### By place\n\n| place | servers | players a server | tick ms | busy ms | busy ms a player | lowest line | p95 median of medians, worst | ticks in step % (median, least) |\n"
               "| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for place in ("centre", "edge", "corner", "end", "alone"):
        part = [r for r in game.values() if r["place"] == place]
        if not part:
            continue
        players = sum(r["players"] for r in part) / len(part)
        busy = sum(r["busy"] for r in part) / len(part)
        share = [r["stepPct"] for r in part if r["stepPct"] is not None]
        out.append(f"| {place} | {len(part)} | {players:.1f} | {sum(r['tick'] for r in part) / len(part):.2f} | {busy:.2f} | {busy / max(1e-9, players):.3f} | {min(r['lowest'] for r in part)} | "
                   f"{pct([r['p95Median'] for r in part], 0.5)}, {max(r['p95Worst'] for r in part)} | " + (f"{pct(share, 0.5):.1f}, {min(share):.1f} ({len(share)} with timed ticks)" if share else "no timed tick") + " |")
    if dynamic and dynamic.get("present"):
        out.extend(dynamic_report(dynamic))
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", required=True)
    parser.add_argument("--logs", required=True, help="a folder of <server id>.log or .log.gz")
    parser.add_argument("--from", dest="start", default="00:00:00")
    parser.add_argument("--to", dest="end", default="99:99:99")
    parser.add_argument("--seam-rounds", help="the mod's tools/seam-rounds.py: the rings' rounds are counted from the `Redstone watch` lines")
    parser.add_argument("--fleet-watch", help="the fleet agent's fleet-watch.py: its own report for the window is added at the end")
    parser.add_argument("--json", help="write the window's rows and the lines that missed here")
    args = parser.parse_args(argv)
    grid = mesh.load(args.run)
    rows, under, over, stopped = read_window(grid, args.logs, args.start, args.end)
    dyn = dynamic_metrics(grid, args.logs, args.start, args.end)
    rounds = lines = None
    if args.seam_rounds:
        rounds, lines = rounds_report(args.seam_rounds, args.logs, grid, args.start, args.end)
    print("\n".join(report(grid, rows, under, over, stopped, args.start, args.end, rounds, mesh.run_record(args.run), dynamic=dyn)))
    if lines:
        print("\n### The rings' rounds, a watched block a line (tools/seam-rounds.py)\n\n```\n" + "\n".join(lines) + "\n```")
    if args.fleet_watch:
        with tempfile.TemporaryDirectory() as tmp:
            # The fleet agent's script reads <id>.log: logs kept packed are unpacked for it.
            for server in grid["servers"]:
                text = read_log(args.logs, server["id"])
                if text is not None:
                    (Path(tmp) / f"{server['id']}.log").write_text(text)
            result = subprocess.run([sys.executable, args.fleet_watch, tmp, args.start, args.end], capture_output=True, text=True, timeout=1800)
        print("\n### Fleet sessions, by the fleet agent's own script\n\n" + (result.stdout.strip() or f"(it printed nothing; exit {result.returncode}: {result.stderr.strip()[-300:]})"))
    if args.json:
        payload_out = {"from": args.start, "to": args.end, "rows": rows, "under": under, "over": over, "stopped": stopped, "rounds": rounds}
        if dyn["present"]:
            payload_out["dynamic"] = dyn
        Path(args.json).write_text(json.dumps(payload_out, indent=1))
    if dyn["failed"]:
        for msg in dyn["failures"]:
            print(f"holdlog: FAILURE: {msg}", file=sys.stderr)
        return 1
    game = [r for r in rows.values() if r and r["place"] != "default"]
    return 0 if (game or dyn["present"]) else 1


if __name__ == "__main__":
    sys.exit(main())
