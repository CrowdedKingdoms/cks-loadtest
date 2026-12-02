#!/usr/bin/env python3
"""Walks the measurement steps on a mesh that is up and whose bots have joined, one step at a time.

    ladder.py --run <mesh run> [--name <ladder>] [--hold 10] [--every 30] [--settle 60] [--steps flying,ground,...]

The steps, in order: flying wander (the baseline), ground wander, blocks, fluids, redstone, mobs, all together. A
step tells every load client what its bots do (`altitude`, `activity-points`, `activity-rate`, `activity`), lets
that settle, then holds for --hold minutes and reads the whole mesh every --every seconds: every server's meter line
and the bots' `stats`, one JSON object a reading, added to <run>/ladder/<name>/samples/<step>.jsonl (what
`mesh.py watch --out --with-bots` writes). When the hold ends the step's row is worked out from its readings and
written to steps/<step>.json, and ladder.md (a table) and ladder.json are written again.

A row: when, players in play, crossings, bots that joined again, the lowest ticks a second of any server in any
reading and in any ten-second meter line between the readings, the whole tick's p95 (the median over servers, least
to most over the readings, and the worst server), the server thread's work a tick (`busy`: the mean tick plus the
players' packets handled before it and the tasks run between ticks, which the tick's time leaves out; the servers'
mean and the worst server; a jar whose meter has no feat5 group has none), readings with a server at or over 50 ms, the fleet session's and the features' counters (what the step added to
them), and the bots' actions taken and refused. And whether it passed the lines: every server at 19.5 ticks a
second or more and under 50 ms p95 in every reading, and under 1% of the bots out of play at any reading. A
scenario played during the hold (--scenario) must pass too, and is played --strict.

Steps that have a result are not run again: start the same command again after a stop and it goes on with the
first step without one (--redo names steps to run again, --from the step to start at). One ladder at a time in a
run folder: <run>/ladder.lock names the one that is running, and a second one stops at once.

A step that acts gives --share of the bots each of its roles (a fifth, so the last step is every role at once and
the steps before it added together) and tells the load client every place the stages named: the points to click,
and the stages' floors, which keeps the bots from taking a stage apart.

--steps-file is a JSON list of other steps: each {"name", "what", "altitude" ("fly", "off" or a height), "roles"
(each gets --share) or "activity" (as the load client takes it: "off" or role=share,...), "rate", "flow", "points"
(roles the step cannot do without places for: `mesh.py stage` names them), "hold", "settle", "hazards" ("on" or "off":
the load client's walk), "lines" (more control lines)}.

A row also says what each server did (ladder.json's `servers`) and the places apart (`places`: the centre, the edges
and the corners of the grid), every meter line under the pace with what it is put down to (`slow`: a cache write, an
edit read, a save, a let-go at the seam), the stored-edit reads the logs name, and any server that stopped or started
in the hold, which fails the step. --judge lines judges the pace on every meter line rather than on the readings.

Dev only, one load at a time. The platform may be rolled while a ladder runs: --versions-cmd reads its versions
at every step's start and end, a step whose two readings differ is marked rolled, does not count and is run again.
"""
import argparse
import atexit
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mesh as meshlib  # noqa: E402

# The roles are the load client's (`activity <role=share,...>`: the share of the bots given each role, 1 in all at
# most). A step names its roles and each gets --share of the bots, so the last step, every role at once, is the
# steps before it added together. --steps-file replaces these.
STEPS = [
    {"name": "flying", "what": "flying wander (the baseline)", "altitude": "fly", "roles": []},
    {"name": "ground", "what": "ground wander", "altitude": "off", "roles": []},
    {"name": "blocks", "what": "blocks dug and built", "altitude": "off", "roles": ["blocks"]},
    {"name": "fluids", "what": "water and lava poured and taken up", "altitude": "off", "roles": ["fluids"]},
    {"name": "redstone", "what": "levers and buttons used, dust laid", "altitude": "off", "roles": ["redstone"], "points": ["redstone"]},
    {"name": "mobs", "what": "mobs hit", "altitude": "off", "roles": ["mobs"]},
    {"name": "all", "what": "all together, items dropped and picked up too", "altitude": "off", "roles": ["blocks", "fluids", "redstone", "mobs", "items"],
     "points": ["redstone"]},
]
LINES = {"minTps": 19.5, "maxP95Ms": 50.0, "maxDisconnectedPct": 1.0}


# ----- one ladder at a time -----

def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Lock:
    """<run>/ladder.lock: made only if it is not there, holding who made it. A lock whose maker is a process of this
    machine that no longer runs is taken over; any other is left alone and the ladder does not start."""

    def __init__(self, path, name):
        self.path, self.name, self.held = Path(path), name, False

    def acquire(self):
        mine = {"pid": os.getpid(), "host": socket.gethostname(), "at": meshlib.utc(), "ladder": self.name}
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                try:
                    theirs = json.loads(self.path.read_text())
                except (OSError, ValueError):
                    theirs = {}
                if theirs.get("host") == mine["host"] and isinstance(theirs.get("pid"), int) and not pid_alive(theirs["pid"]):
                    print(f"ladder: {self.path} was left by process {theirs['pid']}, which is not running; taking it over", file=sys.stderr)
                    try:
                        self.path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                return theirs or {"unreadable": True}
            with os.fdopen(fd, "w") as file:
                file.write(json.dumps(mine) + "\n")
            self.held = True
            return None
        return {"unreadable": True}

    def release(self):
        if self.held:
            self.held = False
            try:
                if json.loads(self.path.read_text()).get("pid") == os.getpid():
                    self.path.unlink()
            except (OSError, ValueError):
                pass


# ----- a step's row, from its readings -----

def delta(first, last):
    """What a count since a server started grew by between two readings; a server that started again counts from 0."""
    return last - first if last >= first else last


def group_change(samples, name):
    """What a step did to one meter group, over every server, each key by its kind (mesh.kind):

    count  what it grew by between the first reading and the last: the sum, and the server where it grew most
    tally  the meter lines after the first reading added up: the sum, and the server with the most
    now    the last reading's sum over servers
    most   a percentile: the last reading's median over servers and the worst of any server in any reading; a
           longest of an interval: each server's longest of any line after the first reading, as the median over
           servers and the worst"""
    per_line = bool(meshlib.PER_LINE.match(name))
    first, last, worst_seen, longest, tallies, keys, most_now = {}, {}, {}, {}, {}, [], {}
    for index, one in enumerate(samples):
        # What is there now, added up over the servers of one reading: the most it was at any reading of the step
        # (players a session does not carry just now are 0 at the end and may not have been all along).
        at_once = {}
        for row in one["servers"]:
            for key, value in ((row.get("groups") or {}).get(name) or {}).items():
                if meshlib.kind(name, key) == "now":
                    at_once[key] = at_once.get(key, 0) + value
        for key, value in at_once.items():
            most_now[key] = max(most_now.get(key, 0), value)
        for row in one["servers"]:
            values = (row.get("groups") or {}).get(name)
            if values:
                first.setdefault(row["id"], values)
                last[row["id"]] = values
            if per_line:
                # The first reading's lines are from before the step: the bots were still being told.
                values = (((row.get("interval") or {}).get("groups") or {}).get(name) or {}) if index else {}
            for key, value in (values or {}).items():
                if key not in keys:
                    keys.append(key)
                how = meshlib.kind(name, key)
                if how == "most":
                    if value >= worst_seen.get(key, (float("-inf"), ""))[0]:
                        worst_seen[key] = (value, row["id"])
                    longest.setdefault(key, {})
                    longest[key][row["id"]] = max(longest[key].get(row["id"], value), value)
                elif how == "tally":
                    tallies.setdefault(key, {})
                    tallies[key][row["id"]] = tallies[key].get(row["id"], 0) + value
    for values in last.values():
        for key in values:
            if key not in keys:
                keys.append(key)
    out = {}
    for key in keys:
        how = meshlib.kind(name, key)
        if how == "most":
            values = [value for value in longest.get(key, {}).values() if value > 0] if per_line else [values[key] for values in last.values() if values.get(key, 0) > 0]
            worst = worst_seen.get(key, (0, ""))
            out[key] = {"median": meshlib.median(values) if values else 0, "worst": worst[0], "worstServer": worst[1]}
        elif how == "now":
            out[key] = {"now": sum(values.get(key, 0) for values in last.values()), "most": most_now.get(key, 0)}
        else:
            grew = tallies.get(key, {}) if how == "tally" else {server: delta(first[server].get(key, 0), values.get(key, 0)) for server, values in last.items()}
            most = max(grew.items(), key=lambda item: item[1]) if grew else ("", 0)
            out[key] = {"sum": sum(grew.values()), "worst": most[1], "worstServer": most[0]}
    return out


def summarize_step(step, samples, lines=None):
    """One row of the ladder from a step's readings (the objects mesh.sample makes, with the bots' stats)."""
    lines = dict(LINES, **(lines or {}))
    row = {"step": step["name"], "what": step.get("what", ""), "samples": len(samples), "lines": lines}
    if not samples:
        row["pass"] = {"all": False, "why": ["no reading was taken"]}
        return row
    row.update(start=samples[0]["t"], end=samples[-1]["t"])
    lowest, longest = None, None
    medians, silent, under, over, served = [], 0, 0, 0, []
    for one in samples:
        live = [r for r in one["servers"] if r.get("tps") is not None]
        silent = max(silent, len(one["servers"]) - len(live))
        if not live:
            continue
        slow = min(live, key=lambda r: r["tps"])
        long_ = max(live, key=lambda r: r["p95"])
        if lowest is None or slow["tps"] < lowest[0]:
            lowest = (slow["tps"], slow["id"], one["t"])
        if longest is None or long_["p95"] > longest[0]:
            longest = (long_["p95"], long_["id"], one["t"])
        medians.append(meshlib.median([r["p95"] for r in live]))
        under += any(r["tps"] < lines["minTps"] for r in live)
        over += any(r["p95"] >= lines["maxP95Ms"] for r in live)
        served.append(sum(r["players"] for r in live))
    row.update(serversSilentMost=silent, lowestTps=lowest[0] if lowest else None, lowestTpsServer=lowest[1] if lowest else None,
               p95MedianLow=min(medians) if medians else None, p95MedianHigh=max(medians) if medians else None,
               p95Worst=longest[0] if longest else None, p95WorstServer=longest[1] if longest else None,
               samplesUnderTps=under, samplesOverP95=over,
               playersOnServers={"least": min(served), "most": max(served)} if served else None)
    # Every meter line between the readings, not only the one each reading ended on.
    between = [r["interval"] for one in samples[1:] for r in one["servers"] if (r.get("interval") or {}).get("lines")]
    if between:
        row.update(meterLines=sum(i["lines"] for i in between), lowestTpsAnyLine=min(i["tpsMin"] for i in between),
                   p95WorstAnyLine=max(i["p95Max"] for i in between))
        # The mean tick and the server thread's whole work a tick (`busy`: the tick, the players' packets before it and
        # the tasks between ticks), each server's mean over its meter lines of the step, then the servers' mean and the
        # worst server. A jar without feat5 has no `busy`.
        per = {}
        for one in samples[1:]:
            for r in one["servers"]:
                interval = r.get("interval") or {}
                if interval.get("lines") and "avg" in interval:
                    into = per.setdefault(r["id"], {"lines": 0, "avg": 0.0, "busy": 0.0, "packets": 0.0, "busyLines": 0})
                    into["lines"] += interval["lines"]
                    into["avg"] += interval["avg"] * interval["lines"]
                    if "busy" in interval:
                        into["busyLines"] += interval["lines"]
                        into["busy"] += interval["busy"] * interval["lines"]
                        into["packets"] += interval["packetMs"] * interval["lines"]
        if per:
            row["tickMsMean"] = round(sum(v["avg"] / v["lines"] for v in per.values()) / len(per), 2)
        busy = {sid: v["busy"] / v["busyLines"] for sid, v in per.items() if v["busyLines"] == v["lines"]}
        if busy and len(busy) == len(per):
            worst = max(busy, key=busy.get)
            row["busyMs"] = {"mean": round(sum(busy.values()) / len(busy), 2), "worst": round(busy[worst], 2), "worstServer": worst}
            row["packetMs"] = round(sum(v["packets"] / v["lines"] for v in per.values()) / len(per), 2)
    features = {}
    for name in sorted({name for one in samples for r in one["servers"] for name in (r.get("groups") or {})} - {"parts", "sent", "link"}):
        if meshlib.PER_LINE.match(name):
            # feat, feat2 and feat3 are one list of keys, cut in three for the line's length.
            features.update(group_change(samples, name))
        else:
            row[name] = group_change(samples, name)
    if features:
        row["feat"] = features
    by_server(row, samples, lines)
    # The bots, as the load clients count them.
    bots = [one["bots"] for one in samples if isinstance(one.get("bots"), dict) and "error" not in one["bots"]]
    row["botReadings"] = len(bots)
    disconnected = None
    if bots:
        first, last = bots[0], bots[-1]
        meant = first.get("total", 0) - first.get("closed", 0)
        plays = [b.get("play", 0) for b in bots]
        worst = max((meant - play for play in plays), default=0)
        disconnected = 100.0 * max(0, worst) / meant if meant else 100.0
        row.update(bots=meant, playersInPlay={"least": min(plays), "most": max(plays)},
                   crossings=delta(first.get("crossings", 0), last.get("crossings", 0)),
                   rejoins=delta(first.get("rejoins", 0), last.get("rejoins", 0)),
                   closed=delta(first.get("closed", 0), last.get("closed", 0)),
                   deaths=delta(first.get("deaths", 0), last.get("deaths", 0)),
                   disconnectedMostPct=round(disconnected, 3), tickMsMax=max(b.get("tick_ms_max", 0) for b in bots))
        if any("stuck_now" in b for b in bots):
            # The load client's own: bots held where they stood (they ask to be moved), hazards kept off, first connects tried again.
            row["stuckMost"] = max(b.get("stuck_now", 0) for b in bots)
            row["botCounters"] = {key: delta(first.get(key, 0), last[key]) for key in sorted(last)
                                  if key in ("stuck_total", "connect_retries", "haz_retreats") or key.startswith("haz_avoided_")}
        actions = {}
        for key in last:
            found = re.fullmatch(r"act_(.+)_(sent|ok|refused)", key)
            if found:
                actions.setdefault(found.group(1), {})[found.group(2)] = delta(first.get(key, 0), last[key])
            elif key.startswith("act_"):
                actions.setdefault("_other", {})[key] = delta(first.get(key, 0), last[key])
        row["actions"] = actions
    why = []
    if silent:
        why.append(f"{silent} server(s) gave no meter line in a reading")
    if lowest is None:
        why.append("no server reported")
    if under:
        why.append(f"a server under {lines['minTps']:g} TPS in {under} of {len(samples)} readings (lowest {lowest[0]:g} on {lowest[1]})")
    if over:
        why.append(f"a server at or over {lines['maxP95Ms']:g} ms p95 in {over} of {len(samples)} readings (worst {longest[0]:g} on {longest[1]})")
    if disconnected is None:
        why.append("the bots' stats were not read")
    elif disconnected >= lines["maxDisconnectedPct"]:
        why.append(f"{disconnected:.2f}% of the bots out of play at the worst reading")
    if len(samples) < 2:
        why.append("fewer than two readings: nothing to subtract")
    row["pass"] = {"tps": lowest is not None and not under and not silent, "p95": lowest is not None and not over,
                   "disconnected": disconnected is not None and disconnected < lines["maxDisconnectedPct"]}
    if lines.get("judge") == "lines" and row.get("meterLines"):
        # Judged on every ten-second meter line of the step, not only the one each reading ended on.
        slow = row.get("linesUnderTps", 0)
        if slow and not under:
            why.append(f"{slow} meter line(s) under {lines['minTps']:g} TPS between the readings (lowest {row['lowestTpsAnyLine']:g})")
        if row["p95WorstAnyLine"] >= lines["maxP95Ms"] and not over:
            why.append(f"a meter line at or over {lines['maxP95Ms']:g} ms p95 between the readings (worst {row['p95WorstAnyLine']:g})")
        row["pass"]["tps"] = row["pass"]["tps"] and not slow
        row["pass"]["p95"] = row["pass"]["p95"] and row["p95WorstAnyLine"] < lines["maxP95Ms"]
    ended = row.get("ended") or {}
    if ended:
        # A server that stopped or started in the hold: what came before is not what came after.
        why.append("; ".join(f"{sid} " + ", ".join(f"{words} {count}" for words, count in (("crash lines", one["crashed"]), ("`Stopping server`", one["stopping"]),
                                                                                        ("started", one["started"])) if count) for sid, one in ended.items())
                   + ": a server stopped or started during the hold")
        row["pass"]["servers"] = False
    if lines.get("maxStuck") is not None and row.get("stuckMost", 0) > lines["maxStuck"]:
        why.append(f"{row['stuckMost']} bot(s) held where they stood at the worst reading (more than {lines['maxStuck']})")
        row["pass"]["stuck"] = False
    row["pass"].update(all=not why, why=why)
    return row


def by_server(row, samples, lines):
    """Adds to a step's row what each server did in it and the places apart (the centre, the edges, the corners):
    its mean tick and thread work, its lowest and longest meter line, how many of its lines were under the pace and
    what each was put down to; the stored-edit reads the logs name; and any server that stopped or started."""
    per, slow, reads, ended, pairs = {}, [], {}, {}, {}
    for one in samples[1:]:
        for r in one["servers"]:
            interval = r.get("interval") or {}
            for peer, seen in (interval.get("seam") or {}).items():
                into = pairs.setdefault(f"{r['id']}>{peer}", {"lines": 0, "held": 0, "needMost": 0, "first": seen["slips"], "last": seen["slips"]})
                into["lines"] += seen["lines"]
                into["held"] += seen["held"]
                into["needMost"] = max(into["needMost"], seen["needMost"])
                into["last"] = seen["slips"]
                for key in ("step", "free", "letGos"):
                    if key + "Last" in seen:
                        into.setdefault(key + "First", seen[key + "First"])
                        into[key + "Last"] = seen[key + "Last"]
            if interval.get("ended"):
                into = ended.setdefault(r["id"], {"crashed": 0, "stopping": 0, "started": 0})
                for key in into:
                    into[key] += interval["ended"].get(key, 0)
            for key, value in (interval.get("editReads") or {}).items():
                reads[key] = reads.get(key, 0) + value
            if not interval.get("lines"):
                continue
            into = per.setdefault(r["id"], {"place": r.get("place"), "lines": 0, "avg": 0.0, "busy": 0.0, "busyLines": 0, "lowestTps": None, "p95Worst": 0.0, "longestTickMs": 0.0,
                                            "players": 0, "playersSum": 0, "readings": 0, "linesUnder": 0, "causes": {}})
            into["lines"] += interval["lines"]
            into["avg"] += interval["avg"] * interval["lines"]
            if "busy" in interval:
                into["busy"] += interval["busy"] * interval["lines"]
                into["busyLines"] += interval["lines"]
            into["lowestTps"] = interval["tpsMin"] if into["lowestTps"] is None else min(into["lowestTps"], interval["tpsMin"])
            into["p95Worst"] = max(into["p95Worst"], interval["p95Max"])
            into["longestTickMs"] = max(into["longestTickMs"], interval["msptMax"])
            into["players"] = max(into["players"], r.get("players") or 0)
            into["playersSum"] += r.get("players") or 0
            into["readings"] += 1
            for line in interval.get("slow", []):
                if line["tps"] >= lines["minTps"]:
                    continue
                into["linesUnder"] += 1
                for cause in line["causes"]:
                    into["causes"][cause] = into["causes"].get(cause, 0) + 1
                slow.append(dict(line, server=r["id"]))
    if not per:
        return
    servers = {}
    for sid, one in per.items():
        servers[sid] = {"place": one["place"], "lines": one["lines"], "tickMs": round(one["avg"] / one["lines"], 2),
                        "busyMs": round(one["busy"] / one["busyLines"], 2) if one["busyLines"] == one["lines"] else None,
                        "lowestTps": one["lowestTps"], "p95Worst": one["p95Worst"], "longestTickMs": one["longestTickMs"], "playersMost": one["players"],
                        "playersMean": round(one["playersSum"] / one["readings"], 1), "linesUnder": one["linesUnder"], "causes": one["causes"]}
    row["servers"] = servers
    row["linesUnderTps"] = len(slow)
    causes = {}
    for line in slow:
        for cause in line["causes"]:
            causes[cause] = causes.get(cause, 0) + 1
    row["slow"] = {"lines": len(slow), "causes": causes, "list": slow[:200]}
    by_place = {}
    for place in meshlib.PLACES + ("default",):
        some = {sid: one for sid, one in servers.items() if one["place"] == place}
        if not some:
            continue
        busy = [one["busyMs"] for one in some.values() if one["busyMs"] is not None]
        low = min(some, key=lambda sid: some[sid]["lowestTps"])
        by_place[place] = {"servers": sorted(some), "tickMs": round(sum(one["tickMs"] for one in some.values()) / len(some), 2),
                           "busyMs": round(sum(busy) / len(busy), 2) if len(busy) == len(some) else None,
                           "lowestTps": some[low]["lowestTps"], "lowestTpsServer": low, "p95Worst": max(one["p95Worst"] for one in some.values()),
                           "linesUnder": sum(one["linesUnder"] for one in some.values()), "playersMost": sum(one["playersMost"] for one in some.values()),
                           "playersMean": round(sum(one["playersMean"] for one in some.values()) / len(some), 1)}
    row["places"] = by_place
    if pairs:
        # The seam, pair by pair and each way: the share of its ten-second samples in which this server's ticks
        # waited for that neighbour (the two in step), from the seam's own per-neighbour lines.
        shares = {name: {"samples": one["lines"], "inStepPct": round(100.0 * one["held"] / one["lines"], 1), "needMost": one["needMost"],
                         "slips": delta(one["first"], one["last"])} for name, one in pairs.items() if one["lines"]}
        # A jar whose seam line counts them: the share of the ticks with something timed crossing the line that
        # waited for the neighbour (exact), between the hold's first sample of the pair and its last.
        for name, one in pairs.items():
            if name in shares and "stepLast" in one:
                step, free = delta(one["stepFirst"], one["stepLast"]), delta(one["freeFirst"], one["freeLast"])
                shares[name].update(stepTicks=step, freeTicks=free, letGos=delta(one["letGosFirst"], one["letGosLast"]),
                                    stepTicksPct=round(100.0 * step / (step + free), 1) if step + free else None)
        grid = {name: one for name, one in shares.items() if all(side in servers and servers[side]["place"] != "default" for side in name.split(">"))}
        if grid:
            least = min(grid, key=lambda name: grid[name]["inStepPct"])
            row["seam"] = {"pairs": shares, "gridPairs": len(grid), "medianPct": meshlib.median([one["inStepPct"] for one in grid.values()]),
                           "leastPct": grid[least]["inStepPct"], "leastPair": least}
            centre = [sid for sid, one in servers.items() if one["place"] == "centre"]
            if centre:
                row["seam"]["centre"] = {name: one["inStepPct"] for name, one in sorted(grid.items()) if name.split(">")[0] in centre or name.split(">")[1] in centre}
        else:
            row["seam"] = {"pairs": shares}
    if reads:
        row["editReads"] = reads
    if ended:
        row["ended"] = ended


def with_scenario(row, record):
    """A scenario played during the hold counts: anything but a pass fails the step."""
    row["scenario"] = record
    if record.get("result") != "pass":
        row["pass"]["scenario"] = False
        row["pass"]["all"] = False
        row["pass"]["why"].append(f"scenario {record.get('scenario', '')}: {record.get('result', 'no result')}"
                                  + (f" ({(record.get('misses') or record.get('failedSteps') or [record.get('why', '')])[0][:120]})"))
    else:
        row["pass"]["scenario"] = True
    return row


# ----- the table -----

def cell(value, digits=1):
    return "" if value is None else f"{value:,.{digits}f}" if isinstance(value, float) else f"{value:,}"


def span(pair):
    if not pair:
        return ""
    return cell(pair["least"]) if pair["least"] == pair["most"] else f"{cell(pair['least'])} to {cell(pair['most'])}"


def group_cell(change, most=8):
    """A meter group's change in a few words: what is there now (when the group has few such keys), the counts that
    moved (the largest first, times as milliseconds), then readings as median (worst). No more than `most` counts
    and three readings: the rest is in ladder.json."""
    if not change:
        return ""
    now = [f"{key} {meshlib.show(value['now'], True)} now" for key, value in change.items() if "now" in value and value["now"]]
    parts = now if len(now) <= 3 else []
    moved = sorted(((key, value) for key, value in change.items() if value.get("sum")), key=lambda item: -item[1]["sum"])
    for key, value in moved[:most]:
        if key.endswith("Us"):
            text = f"{key} {meshlib.show(round(value['sum'] / 1000), True)} ms"
        else:
            text = f"{key} {meshlib.show(value['sum'], True)}"
        parts.append(text + (f" (most on {value['worstServer']})" if value["worst"] != value["sum"] else ""))
    if len(moved) > most:
        parts.append(f"and {len(moved) - most} more")
    readings = [f"{key} {meshlib.show(value['median'])} (worst {meshlib.show(value['worst'])} on {value['worstServer']})"
                for key, value in change.items() if "median" in value and (value["median"] or value["worst"])]
    return "; ".join(parts + readings[:3]) or "all 0"


def signin_cell(change):
    """The servers' sign-ins to CK during the step: sent, and those told to wait or given up on when there were any."""
    if not change:
        return ""
    count = lambda key: (change.get(key) or {}).get("sum", 0)  # noqa: E731
    more = [f"{meshlib.show(count(key), True)} {words}" for key, words in (("told", "told to wait"), ("gaveUp", "given up"), ("openFailed", "sessions not opened")) if count(key)]
    return meshlib.show(count("sent"), True) + (" (" + ", ".join(more) + ")" if more else "")


def actions_cell(actions):
    if not actions:
        return ""
    parts = [f"{role} {counts.get('ok', 0):,} ok, {counts.get('refused', 0):,} refused of {counts.get('sent', 0):,}"
             for role, counts in actions.items() if role != "_other" and any(counts.values())]
    parts += [f"{key[4:]} {value:,}" for key, value in actions.get("_other", {}).items() if value]
    return "; ".join(parts) or "none"


def markdown(ladder):
    run = ladder.get("run") or {}
    jar = (run.get("modJar") or {})
    grid = ladder.get("mesh") or {}
    out = [f"# Ladder {ladder['name']}", "",
           f"- Run: {run.get('label') or '(no label)'}; sessions: {run.get('sessionMode', '?')}; mod jar sha256 `{jar.get('sha256', '?')}`"
           f"{' (in-memory CK)' if run.get('fake') else ''}; load accounts {'on the ground' if (run.get('loadAccounts') or {}).get('ground') else 'given flight'}.",
           f"- Mesh: {grid.get('cols', '?')} x {grid.get('rows', '?')} servers and a default ({grid.get('servers', '?')} in all).",
           f"- Lines: every server at {ladder['lines']['minTps']:g} TPS or more and under {ladder['lines']['maxP95Ms']:g} ms whole-tick p95 in every reading; "
           f"under {ladder['lines']['maxDisconnectedPct']:g}% of the bots out of play at any reading."]
    measured = [row for row in ladder["steps"] if row.get("samples")]
    read = [row for row in measured if row.get("versions")]
    if read:
        rolled = [row["step"] for row in read if not row["versions"]["same"]]
        out.append(f"- Platform versions were read at the start and the end of {len(read)} of {len(measured)} step(s)"
                   + (f": **changed during {', '.join(rolled)}**, which do not count and are to be run again." if rolled else ": the same at both ends of each."))
    elif measured:
        out.append("- Platform versions were not read by the ladder (--versions-cmd): read them at the start and the end yourself.")
    walk = ladder.get("versions")
    if walk and not walk.get("same") and not any(not row["versions"]["same"] for row in read):
        out.append("- The platform's versions changed during the last walk, between steps: no step was measured across the change.")
    out += ["", "| Step | When (UTC) | Players in play | Crossings | Joined again | Lowest TPS: reading, line | Tick p95: median, worst | Thread busy a tick: mean, worst | "
            f"Readings with a server at or over {ladder['lines']['maxP95Ms']:g} ms | Sign-ins | Fleet session | Features | Actions | Pass |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    notes = []
    for row in ladder["steps"]:
        if row.get("samples", 0) == 0 or "start" not in row:
            out.append(f"| {row['step']} | | | | | | | | | | | | | not run |")
            continue
        when = f"{row['start'][11:19]} to {row['end'][11:19]}" + (f" ({row['start'][:10]})")
        medians = "" if row.get("p95MedianLow") is None else (f"{row['p95MedianLow']:.1f} to {row['p95MedianHigh']:.1f} ms, {row['p95Worst']:.1f} ({row['p95WorstServer']})")
        verdict = "yes" if row["pass"]["all"] else "**rolled: run again**" if row.get("rolled") else "**no**"
        line = "" if row.get("lowestTpsAnyLine") is None else f", {row['lowestTpsAnyLine']:.1f}"
        busy = row.get("busyMs")
        busy = "" if not busy else f"{busy['mean']:.1f} ms, {busy['worst']:.1f} ({busy['worstServer']})"
        out.append(f"| {row['step']} | {when} | {span(row.get('playersInPlay')) or span(row.get('playersOnServers'))} | {cell(row.get('crossings'))} | "
                   f"{cell(row.get('rejoins'))} | {cell(row.get('lowestTps'))}{' (' + row['lowestTpsServer'] + ')' if row.get('lowestTpsServer') else ''}{line} | {medians} | {busy} | "
                   f"{row.get('samplesOverP95', 0)} of {row['samples']} | {signin_cell(row.get('signin'))} | {group_cell(row.get('fleet'))} | {group_cell(row.get('feat'))} | {actions_cell(row.get('actions'))} | {verdict} |")
        if not row["pass"]["all"]:
            notes.append(f"- **{row['step']}** did not pass: " + "; ".join(row["pass"]["why"]) + ".")
        low, high = row.get("lowestTpsAnyLine"), row.get("p95WorstAnyLine")
        if low is not None and (low < min(row["lowestTps"], ladder["lines"]["minTps"]) or high > max(row["p95Worst"], ladder["lines"]["maxP95Ms"])):
            notes.append(f"- {row['step']}: between the readings, in the {row['meterLines']:,} meter lines read, a server was as low as {low:.1f} TPS and as high as "
                         f"{high:.1f} ms p95 (the lines above are judged on the readings, as on 2026-11-25).")
        if row.get("scenario"):
            notes.append(f"- {row['step']}: scenario {row['scenario'].get('scenario')} on {row['scenario'].get('west')}|{row['scenario'].get('east')}: "
                         f"{row['scenario'].get('result')}, {row['scenario'].get('stepsThatFailed', 0)} step(s) failed.")
        measured = row.get("run") or {}
        if run and measured and (measured.get("sha256") != jar.get("sha256") or measured.get("sessionMode") != run.get("sessionMode")):
            notes.append(f"- {row['step']} was measured on another payload: sessions {measured.get('sessionMode')}, jar `{measured.get('sha256')}`, label {measured.get('label') or '(none)'}.")
    placed = [row for row in ladder["steps"] if len(row.get("places") or {}) > 1 or (row.get("slow") or {}).get("lines")]
    if placed:
        order = [place for place in meshlib.PLACES if any(place in (row.get("places") or {}) for row in placed)]

        def place_cell(one):
            if not one:
                return ""
            busy = "" if one.get("busyMs") is None else f" / {one['busyMs']:.1f}"
            who = f" ({one['lowestTpsServer']})" if len(one["servers"]) > 1 else ""
            return f"{one['playersMean']:.0f}, {one['tickMs']:.1f}{busy} ms, {one['lowestTps']:.1f}{who}, {one['linesUnder']}"

        def slow_cell(slow):
            if not slow or not slow.get("lines"):
                return "none"
            return f"{slow['lines']}: " + ", ".join(f"{cause} {count}" for cause, count in sorted(slow["causes"].items(), key=lambda item: -item[1]))

        out += ["", "## By place, and the lines under the pace", "",
                "| Step | " + " | ".join(f"{place.capitalize()}{'' if place == 'centre' else 's'}: players a server, tick / busy, lowest line, lines under"
                                         for place in order)
                + f" | Meter lines under {ladder['lines']['minTps']:g} TPS, by what each is put down to | Seam: pairs in step, median and least | Stored-edit reads in the logs "
                "| Fleet: here, uncarried, idle (most at a reading) |",
                "| --- | " + " | ".join("---" for _ in order) + " | --- | --- | --- | --- |"]
        for row in placed:
            reads = row.get("editReads")
            reads = "" if not reads else f"{reads['reads']} ({reads.get('whole', 0)} whole), {reads['rows']:,} rows" + (f", {reads['new']:,} new" if "new" in reads else "")
            fleet = row.get("fleet") or {}
            gauges = ", ".join(f"{fleet[key]['now']:,} ({fleet[key].get('most', fleet[key]['now']):,})" for key in ("here", "uncarried", "idle") if key in fleet)
            seam = row.get("seam") or {}
            seam = "" if "medianPct" not in seam else (f"{seam['medianPct']:.0f}%, {seam['leastPct']:.0f}% ({seam['leastPair']})"
                                                       + (f"; the centre's {min(seam['centre'].values()):.0f} to {max(seam['centre'].values()):.0f}%" if seam.get("centre") else ""))
            out.append(f"| {row['step']} | " + " | ".join(place_cell((row.get("places") or {}).get(place)) for place in order)
                       + f" | {slow_cell(row.get('slow'))} | {seam} | {reads} | {gauges} |")
        out += ["", "A server's place is by its lines: the centre has a neighbour on every side, an edge on three, a corner on two. A line under the pace is put down to "
                "what the line itself names (a cache write or an edit read of a tick's length, a let-go at the seam, a seam wait) and to a save whose second falls in "
                "it (this server's or a neighbour's); a line may name several, and one that names none is unattributed. A pair in step is one whose first server's ticks "
                "waited for the second in a ten-second sample of the seam's own (each pair is counted both ways; every pair's share is in ladder.json's `seam`). Every "
                "server's own row is in ladder.json."]
    if notes:
        out += [""] + notes
    out += ["", "Players in play, crossings and joined again are the load clients' counts. Sign-ins are the servers' to CK during the step. The fleet session's numbers are what the "
            "step added to the servers' counters (a server that started again counts from 0); a percentile is the median over servers at the step's "
            "end and the worst of any server in any reading. The features' numbers are every meter line of the step added up over the servers (the "
            "largest first, times in ms, the rest in ladder.json), and a longest is the longest of any line.", ""]
    return "\n".join(out)


# ----- walking -----

def step_activity(step, share):
    """A step's `activity`: its own when it names one, else each of its roles at `share` of the bots (and no more
    than they can all have at once), or off."""
    if "activity" in step:
        return step["activity"]
    roles = step.get("roles") or []
    if not roles:
        return "off"
    each = min(share, 1.0 / len(roles))
    return ",".join(f"{role}={each:g}" for role in roles)


def step_lines(step, args, run_record, points):
    """The control lines that put the bots into a step, and the roles it wants places for that have none."""
    altitude = step.get("altitude", "off")
    if altitude == "fly":
        altitude = str(args.fly_y if args.fly_y is not None else (run_record.get("loadAccounts") or {}).get("flyAtY") or 210)
    lines = [f"altitude {altitude}"]
    # The walk: a step says it, or the ladder does for every step that does not (--hazards); else it stays as it is.
    hazards = step.get("hazards", getattr(args, "hazards", None))
    if hazards:
        lines.append(f"hazards {hazards}")
    # How many blocks up a walking bot goes in one step (0: any height): a step's "rise", or --rise for every step.
    rise = step.get("rise", getattr(args, "rise", None))
    if rise is not None:
        lines.append(f"rise {rise:g}" if rise else "rise off")
    activity = step_activity(step, args.share)
    acting = activity != "off"
    # Every place there is goes with a step that acts: the stages' points to click, and their floors to keep off.
    lines += meshlib.activity_lines(activity, step.get("rate", args.rate) if acting else None, points if acting else None,
                                    step.get("flow", args.flow) if acting else None)
    return lines + list(step.get("lines", [])), [role for role in step.get("points", []) if not points.get(role)]


def play_scenario(args, step_index, hold_seconds, out_dir):
    """scenario.py on the named pair, strict unless asked otherwise; its one JSON line, or why there is none."""
    names = (args.scenario_names or "").split(",")
    command = [sys.executable, str(Path(__file__).resolve().parent / "scenario.py"), "--run", str(args.run),
               "--tests", str(args.tests or meshlib.mod_folder("tools/cluster-tests")), "--scenario", args.scenario,
               "--west", args.scenario_pair.split(",")[0], "--east", args.scenario_pair.split(",")[1],
               "--out", str(out_dir), "--timeout", str(int(max(120, hold_seconds)))]
    if not args.no_strict:
        command.append("--strict")
    if names[0]:
        command += ["--names", names[step_index % len(names)]]
    if args.client_script:
        command += ["--client-script", args.client_script]
    command += shlex.split(args.scenario_args or "")
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=hold_seconds + 900)
    except subprocess.TimeoutExpired:
        return {"scenario": args.scenario, "result": "no result", "why": "scenario.py did not end"}
    for line in reversed(result.stdout.strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return {"scenario": args.scenario, "result": "no result", "why": (result.stderr.strip() or "scenario.py printed nothing")[-200:]}


def walk(args, sleep=time.sleep):
    run = Path(args.run)
    grid = meshlib.load(run)
    record = meshlib.run_record(run)
    name = args.name or re.sub(r"[^A-Za-z0-9._-]+", "-", record.get("label") or "ladder").strip("-") or "ladder"
    folder = run / "ladder" / name
    steps = json.loads(Path(args.steps_file).read_text()) if args.steps_file else STEPS
    names = [step["name"] for step in steps]
    if len(set(names)) != len(names):
        sys.exit("ladder: two steps have the same name")
    # Every step is in the table; --steps says which are walked now, and in what order.
    chosen = steps
    if args.steps:
        by_name = {step["name"]: step for step in steps}
        unknown = [n for n in args.steps.split(",") if n not in by_name]
        if unknown:
            sys.exit(f"ladder: no step named {', '.join(unknown)} (there are: {', '.join(by_name)})")
        chosen = [by_name[n] for n in args.steps.split(",")]
    redo = set((args.redo or "").split(",")) - {""}
    if args.from_step:
        if args.from_step not in names:
            sys.exit(f"ladder: no step named {args.from_step}")
        redo |= set(names[names.index(args.from_step):])
    points = meshlib.points_of(args.activity_points, (args.activity_points_file or []) + ([] if args.no_stage_points else sorted(str(p) for p in (run / "stages").glob("*.json"))))
    lines = {"minTps": args.min_tps, "maxP95Ms": args.max_p95, "maxDisconnectedPct": args.max_disconnected, "judge": args.judge}
    if args.max_stuck is not None:
        lines["maxStuck"] = args.max_stuck
    if args.scenario and not (args.scenario_pair and "," in args.scenario_pair):
        sys.exit("ladder: --scenario needs --scenario-pair WEST,EAST")

    def stored(step):
        return meshlib.read_json(folder / "steps" / f"{step['name']}.json")

    def done(step):
        # A step measured while the platform was rolled does not count: it is run again.
        row = stored(step)
        return bool(row) and not row.get("rolled")

    def write_report(versions=None):
        rows = [stored(step) or {"step": step["name"], "samples": 0} for step in steps]
        ladder = {"name": name, "at": meshlib.utc(), "run": record, "lines": lines,
                  "mesh": {"cols": grid["cols"], "rows": grid["rows"], "servers": len(grid["servers"]), "local": bool(grid.get("local"))},
                  "holdMinutes": args.hold, "everySeconds": args.every, "settleSeconds": args.settle, "steps": rows,
                  "versions": versions if versions is not None else (meshlib.read_json(folder / "ladder.json") or {}).get("versions")}
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "ladder.json").write_text(json.dumps(ladder, indent=1) + "\n")
        (folder / "ladder.md").write_text(markdown(ladder))
        return ladder

    if args.report:
        print(markdown(write_report()))
        return 0
    todo = [step for step in chosen if step["name"] in redo or not done(step)]
    if args.dry_run:
        for step in chosen:
            control, missing = step_lines(step, args, record, points)
            state = "to run" if step in todo else "has a result"
            print(f"{step['name']} ({state}; hold {step.get('hold', args.hold):g} min after {step.get('settle', args.settle):g} s): " + " | ".join(l[:100] for l in control)
                  + (f"  [no places for: {', '.join(missing)}; lay a stage first]" if missing else ""))
        return 0
    if not todo:
        print(f"ladder {name}: every step has a result; --redo or --from runs steps again")
        print(markdown(write_report()))
        return 0

    lock = Lock(run / "ladder.lock", name)
    other = lock.acquire()
    if other is not None:
        print(f"ladder: another ladder is running in {run} ({json.dumps(other)}); one at a time. Its lock is {lock.path}", file=sys.stderr)
        return 3
    atexit.register(lock.release)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    versions = None
    try:
        if args.versions_cmd:
            versions = {"start": meshlib.read_versions(args.versions_cmd)}
            (folder / "versions").mkdir(parents=True, exist_ok=True)
            (folder / "versions" / f"start-{versions['start']['at'].replace(':', '')}.txt").write_text(versions["start"]["text"])
        print(f"ladder {name}: {len(todo)} of {len(chosen)} step(s) to run ({', '.join(step['name'] for step in todo)}); "
              f"{record.get('sessionMode', '?')} sessions, jar {(record.get('modJar') or {}).get('sha256', '?')[:12]}; results in {folder}", flush=True)
        stopped = 0
        sampler = meshlib.Sampler(run, grid)

        def hold(step):
            """One step: the bots told, the hold read, the row written. None when it could not be measured."""
            index = names.index(step["name"])
            control, missing = step_lines(step, args, record, points)
            if missing and not args.allow_no_points:
                print(f"ladder: step {step['name']} has no places for {', '.join(missing)}: lay a stage (mesh.py stage) or give --activity-points; "
                      "--allow-no-points runs it without", file=sys.stderr)
                return None
            apart = step.get("apart") or (meshlib.apart_of(args.apart) if args.apart else None)
            activity = step_activity(step, args.share)
            if apart and activity != "off" and all(role in activity for role in apart):
                # Roles with a rate (or a place) of their own: each one's share of the load clients hold it alone
                # (mesh.activity_by_client). A rate of null is the general rate.
                gens = meshlib.generators(run, grid)
                first = [line for line in control if not line.startswith("activity")] + [line for line in control if line.startswith("activity-points")]
                by_client = meshlib.activity_by_client(gens, activity, step.get("rate", args.rate), step.get("flow", args.flow), None,
                                                       {role: (None if own_rate is None else float(own_rate)) for role, own_rate in apart.items()})
                bad = meshlib.tell_bots_each(run, grid, {gen["id"]: first + by_client[gen["id"]] for gen in gens}, "ladder")
            else:
                answers = meshlib.tell_bots(run, grid, control, "ladder")
                bad = [line for line in meshlib.refused(answers) if line != "activity off"]
            if bad:
                # A load client that does not know a line would be measured doing something else. (`activity off` not
                # taken is a load client with no activities, which does nothing besides moving anyway.)
                print(f"ladder: step {step['name']} not run: the load clients did not take: {'; '.join(l[:80] for l in bad)}", file=sys.stderr)
                return None
            seconds = float(step.get("hold", args.hold)) * 60
            settle = float(step.get("settle", args.settle))
            samples_path = folder / "samples" / f"{step['name']}.jsonl"
            samples_path.parent.mkdir(parents=True, exist_ok=True)
            if samples_path.exists():
                # An earlier try of this step that did not end, or the result being run again: kept, under another name.
                samples_path.rename(samples_path.with_name(f"{step['name']}.before-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.jsonl"))
            print(f"{meshlib.utc()} {step['name']}: {step.get('what', '')}; {' | '.join(l[:70] for l in control)}; settling {settle:g} s, then {seconds / 60:g} min", flush=True)
            sleep(settle)
            # The platform may be rolled under a run: what it is on is read at each step's start and end.
            before = meshlib.read_versions(args.versions_cmd) if args.versions_cmd else None
            scenario_result, scenario_thread = {}, None
            if args.scenario:
                scenario_thread = threading.Thread(target=lambda: scenario_result.update(play_scenario(args, index, seconds, folder / "scenarios" / step["name"])), daemon=True)
            samples = []
            began = time.time()
            while True:
                at = time.time()
                # The first reading is where the step's counting starts: the meter lines before it are not the step's.
                one = sampler.sample(with_bots=True)
                one["step"] = step["name"]
                meshlib.append_jsonl(samples_path, one)
                samples.append(one)
                summary = one["summary"]
                print(f"  {one['t'][11:19]} servers {summary.get('reporting', 0)}/{summary['servers']} tps min {summary.get('tpsMin', 0):.1f} "
                      f"p95 worst {summary.get('p95Worst', 0):.1f} players {summary.get('players', 0)} bots in play {(one['bots'] or {}).get('play', '?')}", flush=True)
                if scenario_thread is not None and len(samples) == 1:
                    scenario_thread.start()
                if time.time() - began >= seconds:
                    break
                sleep(max(0.0, min(args.every - (time.time() - at), seconds - (time.time() - began))))
            row = summarize_step(step, samples, lines)
            if scenario_thread is not None:
                scenario_thread.join(seconds + 900)
                row = with_scenario(row, scenario_result or {"scenario": args.scenario, "result": "no result"})
            if before is not None:
                after = meshlib.read_versions(args.versions_cmd)
                same = meshlib.same_versions(before, after)
                row["versions"] = {"startAt": before["at"], "endAt": after["at"], "start": before["lines"], "end": after["lines"], "same": same}
                (folder / "versions").mkdir(parents=True, exist_ok=True)
                for part, read in (("start", before), ("end", after)):
                    (folder / "versions" / f"{step['name']}-{part}-{read['at'].replace(':', '')}.txt").write_text(read["text"])
                if not same:
                    row["rolled"] = True
                    row["pass"]["versions"] = False
                    row["pass"]["all"] = False
                    row["pass"]["why"].append("the platform's versions or start times changed during the step (or could not be read): it does not count")
            row["control"] = control
            row["run"] = {"label": record.get("label", ""), "sessionMode": record.get("sessionMode"), "sha256": (record.get("modJar") or {}).get("sha256")}
            row["samplesFile"] = str(samples_path)
            (folder / "steps").mkdir(parents=True, exist_ok=True)
            (folder / "steps" / f"{step['name']}.json").write_text(json.dumps(row, indent=1) + "\n")
            write_report()
            print(f"{meshlib.utc()} {step['name']}: {'passed' if row['pass']['all'] else 'did NOT pass: ' + '; '.join(row['pass']['why'])}", flush=True)
            return row

        for step in todo:
            row = None
            for attempt in range(1 + max(0, args.roll_repeats)):
                row = hold(step)
                if row is None or not row.get("rolled"):
                    break
                if attempt < args.roll_repeats:
                    print(f"ladder: the platform changed under step {step['name']}; running it again ({attempt + 1} of {args.roll_repeats})", flush=True)
            if row is None:
                stopped = 2
                break
            if not row["pass"]["all"] and args.stop_on_fail:
                break
        if not args.leave_activity:
            meshlib.tell_bots(run, grid, ["activity off"], "ladder")
        if versions is not None:
            versions["end"] = meshlib.read_versions(args.versions_cmd)
            versions["same"] = meshlib.same_versions(versions["start"], versions["end"])
            (folder / "versions" / f"end-{versions['end']['at'].replace(':', '')}.txt").write_text(versions["end"]["text"])
            for part in ("start", "end"):
                versions[part].pop("text", None)
            if not versions["same"]:
                print("ladder: the platform's versions changed during this walk; each step says whether it was measured across a change", file=sys.stderr)
        ladder = write_report(versions)
        print(markdown(ladder))
        failed = [row["step"] for row in ladder["steps"] if row.get("samples") and not row["pass"]["all"]]
        return stopped or (1 if failed else 0)
    finally:
        lock.release()


def main(argv=None):
    raw = sys.argv[1:] if argv is None else argv
    if "--self-test" in raw:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
        import self_test
        return self_test.main(["ladder"])
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run", required=True, help="the mesh's run folder: servers up, bots joined")
    p.add_argument("--name", help="this ladder's name, a folder under <run>/ladder (default: the run's label)")
    p.add_argument("--hold", type=float, default=10.0, help="minutes each step is held and read")
    p.add_argument("--every", type=float, default=30.0, help="seconds between readings")
    p.add_argument("--settle", type=float, default=60.0, help="seconds between telling the bots and the first reading")
    p.add_argument("--steps", help="these steps only, by name, in this order (default: all, " + ",".join(step["name"] for step in STEPS) + ")")
    p.add_argument("--steps-file", help="a JSON list of steps instead of the built-in ones")
    p.add_argument("--share", type=float, default=0.2, help="the share of the bots given each role of a step (0.2: a fifth dig, a fifth pour, ..., and in "
                                                            "the last step all five at once)")
    p.add_argument("--rate", type=float, default=12.0, help="actions a bot with a role starts in a minute (`activity-rate`)")
    p.add_argument("--apart", action="append",
                   help="ROLE=RATE, as often as needed: that role at a rate of its own, on its share of the load clients; ROLE alone keeps it apart at "
                        "the general rate (a step's \"apart\": {role: rate or null} says it too)")
    p.add_argument("--flow", type=float, help="the share of the fluids poured that are left to flow (`activity-flow`; the load client's own is 0.1)")
    p.add_argument("--fly-y", type=int, help="the height of the flying step (default: the payload's flyAtY, or 210)")
    p.add_argument("--from", dest="from_step", help="run again from this step on")
    p.add_argument("--redo", help="run these steps again, though they have results")
    p.add_argument("--stop-on-fail", action="store_true", help="stop after the first step that does not pass")
    p.add_argument("--leave-activity", action="store_true", help="do not send `activity off` when the walk ends")
    p.add_argument("--activity-points", action="append", help="role=x,y,z;x,y,z: places for a role's actions, besides the stages'")
    p.add_argument("--activity-points-file", action="append", help="a file `mesh.py stage` wrote, besides <run>/stages/*.json")
    p.add_argument("--no-stage-points", action="store_true", help="do not read <run>/stages/*.json for places")
    p.add_argument("--allow-no-points", action="store_true", help="run a step that wants places for a role though there are none")
    p.add_argument("--min-tps", type=float, default=LINES["minTps"])
    p.add_argument("--max-p95", type=float, default=LINES["maxP95Ms"])
    p.add_argument("--max-disconnected", type=float, default=LINES["maxDisconnectedPct"], help="percent of the bots out of play, at any reading")
    p.add_argument("--judge", choices=("readings", "lines"), default="readings",
                   help="what the two pace lines are judged on: the readings (every --every seconds, as on 2026-11-25) or every ten-second meter "
                        "line of the step")
    p.add_argument("--max-stuck", type=int, help="fail a step in which more bots than this were held where they stood at any reading (the load "
                                                 "client's stuck_now); not judged when not given")
    p.add_argument("--hazards", choices=("on", "off"), help="the load client's `hazards` for every step that does not name its own (a step's "
                                                            "\"hazards\"): off is the walk of the rungs before 2026-11-30")
    p.add_argument("--rise", type=float, help="the load client's `rise` for every step that does not name its own (a step's \"rise\"): a walking bot goes up "
                                              "no more than so many blocks in a step; 0 is any height")
    p.add_argument("--versions-cmd", help="a command that prints the platform's versions: run at the walk's and at every step's start and end; "
                                          "a step whose two readings differ is marked rolled, does not count and is run again")
    p.add_argument("--roll-repeats", type=int, default=1, help="how often a step the platform was rolled under is run again at once")
    p.add_argument("--scenario", help="one of the mod's scenarios, played on --scenario-pair during every step's hold; a fail fails the step")
    p.add_argument("--scenario-pair", help="WEST,EAST: the ids of the pair it is played on")
    p.add_argument("--scenario-names", help="a name prefix a step, in order, comma-separated (a test player's name is used once)")
    p.add_argument("--scenario-args", help="more arguments for scenario.py, as one string (--shift-z, --drop, --no-home)")
    p.add_argument("--tests", help="the mod's tools/cluster-tests (default: the mod's checkout beside this one)")
    p.add_argument("--client-script", help="scenario.py's --client-script")
    p.add_argument("--no-strict", action="store_true", help="play the scenario without --strict")
    p.add_argument("--dry-run", action="store_true", help="print each step's control lines and send nothing")
    p.add_argument("--report", action="store_true", help="write ladder.md and ladder.json again from the stored steps, print the table, run nothing")
    args = p.parse_args(argv)
    return walk(args)


if __name__ == "__main__":
    sys.exit(main())
