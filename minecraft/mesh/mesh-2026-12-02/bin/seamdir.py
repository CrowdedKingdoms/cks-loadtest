#!/usr/bin/env python3
"""seamdir.py LOGDIR FROM TO: the seam by direction over a window, from every server's own ten-second lines.

For each direction X>Y (X's ticks waiting for Y's): ticks in step and free in the window (the line's totals, the last in the
window less the last before it), let-gos, the proof asked (need). Ring pairs are those of <run>/stages (clock, pistonline).
Then the servers with a ring on all four lines: their four directions each way, the head room's cuts, tick numbers skipped,
the schedule moved against the allowance of 2 ms a second. Needs RUN and LT (env.sh)."""
import gzip
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.environ["LT"] + "/minecraft/mesh")
import mesh  # noqa: E402

RUN = Path(os.environ["RUN"])
folder, start, end = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
grid = mesh.load(RUN)
PEER = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*redstone seam: (\S+) tick=\d+ .*?\bheld=(\d+) kept=\d+ need=(\d+) .*?\bslackMs=(-?[\d.]+) .*?\bmovedMs=([\d.]+) hiccups=\d+ skipped=(\d+) .*?"
                  r"\bstepTicks=(\d+) freeTicks=(\d+) letGos=(\d+)(?: askedAgain=(\d+))?")
HEAD = re.compile(r"^\[(\d\d:\d\d:\d\d)\].*redstone seam: head room: cutTicks=(\d+) lastCutMs=(-?[\d.]+) aheadMs=(-?[\d.]+) movedMs=(-?[\d.]+) skipped=(\d+)")


def secs(at):
    return int(at[:2]) * 3600 + int(at[3:5]) * 60 + int(at[6:8])


window = secs(end) - secs(start)
rings = set()
for name in ("clock", "pistonline"):
    path = RUN / "stages" / f"{name}.json"
    if path.exists():
        for e in json.loads(path.read_text()).get("pairs", []):
            rings.add((e["west"], e["east"]))
            rings.add((e["east"], e["west"]))
directions, heads = {}, {}
for server in grid["servers"]:
    sid = server["id"]
    path = folder / f"{sid}.log.gz"
    if not path.exists():
        continue
    before, last, head_before, head_last, need_most, held = {}, {}, None, None, {}, {}
    with gzip.open(path, "rt", errors="replace") as file:
        for line in file:
            if "redstone seam:" not in line:
                continue
            at = line[1:9]
            if at > end:
                continue
            found = PEER.match(line)
            if found:
                peer = found.group(2)
                row = {"need": int(found.group(4)), "slack": float(found.group(5)), "moved": float(found.group(6)), "skipped": int(found.group(7)),
                       "step": int(found.group(8)), "free": int(found.group(9)), "letGos": int(found.group(10)), "asked": int(found.group(11) or 0)}
                if at < start:
                    before[peer] = row
                else:
                    last[peer] = row
                    need_most[peer] = max(need_most.get(peer, 0), row["need"])
                    one = held.setdefault(peer, [0, 0])
                    one[0] += int(found.group(3))
                    one[1] += 1
                continue
            found = HEAD.match(line)
            if found:
                row = {"cut": int(found.group(2)), "lastCut": float(found.group(3)), "ahead": float(found.group(4)), "moved": float(found.group(5)), "skipped": int(found.group(6))}
                if at < start:
                    head_before = row
                else:
                    head_last = row
    for peer, row in last.items():
        zero = before.get(peer, {})
        step, free = row["step"] - zero.get("step", 0), row["free"] - zero.get("free", 0)
        directions[(sid, peer)] = {"step": step, "free": free, "pct": None if step + free <= 0 else 100.0 * step / (step + free), "letGos": row["letGos"] - zero.get("letGos", 0),
                                   "need": need_most.get(peer, 0), "held": 100.0 * held[peer][0] / max(1, held[peer][1]), "asked": row["asked"] - zero.get("asked", 0),
                                   "askedTotal": row["asked"]}
    if head_last:
        zero = head_before or {}
        heads[sid] = {"cut": head_last["cut"] - zero.get("cut", 0), "lastCut": head_last["lastCut"], "ahead": head_last["ahead"],
                      "moved": head_last["moved"] - zero.get("moved", 0.0), "skipped": head_last["skipped"] - zero.get("skipped", 0), "cutTotal": head_last["cut"]}


def summary(name, rows):
    timed = sorted((d["pct"], f"{a}>{b}", d) for (a, b), d in rows.items() if d["pct"] is not None)
    if not timed:
        print(f"{name}: no direction with timed ticks")
        return
    shares = [pct for pct, _, _ in timed]
    print(f"{name}: directions with timed ticks {len(timed)} of {len(rows)}; ticks in step, each way: median {shares[len(shares) // 2]:.1f}%, least {shares[0]:.1f}%, "
          f"under 50%: {sum(1 for s in shares if s < 50)}, under 90%: {sum(1 for s in shares if s < 90)}, at 99%+: {sum(1 for s in shares if s >= 99)}; "
          f"timed ticks {sum(d['step'] + d['free'] for _, _, d in timed):,}; let-gos {sum(d['letGos'] for _, _, d in timed):,}")
    return timed


print(f"## The seam by direction, {start} to {end} ({window} s)\n")
ring_rows = {key: d for key, d in directions.items() if key in rings}
other_rows = {key: d for key, d in directions.items() if key not in rings}
timed = summary("Ring pairs (37 pairs, 74 directions)", ring_rows)
if timed:
    print("the lowest twelve (direction, ticks in step %, step / free ticks, let-gos, most proof asked, samples held %):")
    for pct, name, d in timed[:12]:
        print(f"  {name}: {pct:.1f}% ({d['step']:,} / {d['free']:,}; let-gos {d['letGos']}, need {d['need']}, samples held {d['held']:.1f}%)")
others = summary("Pairs without a ring", other_rows)
if others:
    print("lowest without a ring: " + ", ".join(f"{name} {pct:.1f}% ({d['step'] + d['free']:,} timed)" for pct, name, d in others[:8]))
print(f"\nhead room: {len(heads)} servers write the line; `cutTicks` rose in the window on {sum(1 for h in heads.values() if h['cut'] > 0)} "
      f"({sum(h['cut'] for h in heads.values()):,} ticks in all); tick numbers skipped in the window {sum(h['skipped'] for h in heads.values()):,} on "
      f"{sum(1 for h in heads.values() if h['skipped'] > 0)} servers; schedule moved {sum(h['moved'] for h in heads.values()):,.0f} ms in all")
asked = {}
for (a, b), d in directions.items():
    asked[a] = asked.get(a, 0) + d["asked"]
top = sorted(asked.items(), key=lambda item: -item[1])
print(f"columns asked again in the window: {sum(asked.values()):,} on {sum(1 for v in asked.values() if v)} servers; most " + ", ".join(f"{sid} {count}" for sid, count in top[:6]))
near = mesh.neighbours(grid)
centres = sorted({a for a, _ in rings if sum(1 for side in ("west", "east", "north", "south") if (a, (near.get(a) or {}).get(side)) in rings) == 4})
print(f"\n### Servers with a ring on all four lines ({len(centres)})\n")
print("| server | its ticks in step with west, east, north, south % | the neighbours' with it % | cutTicks rose | last cut ms, ahead ms | skipped | moved ms (% of 2 ms a second) | let-gos |")
print("| --- | --- | --- | --- | --- | --- | --- | --- |")
for sid in centres:
    sides = [(near.get(sid) or {}).get(side) for side in ("west", "east", "north", "south")]
    own = [directions.get((sid, peer), {}).get("pct") for peer in sides]
    theirs = [directions.get((peer, sid), {}).get("pct") for peer in sides]
    h = heads.get(sid) or {"cut": 0, "lastCut": 0, "ahead": 0, "moved": 0, "skipped": 0}
    show = lambda values: ", ".join("-" if v is None else f"{v:.0f}" for v in values)  # noqa: E731
    print(f"| {sid} | {show(own)} | {show(theirs)} | {h['cut']:,} | {h['lastCut']:g}, {h['ahead']:g} | {h['skipped']} | {h['moved']:,.0f} ({100 * h['moved'] / (window * 2):.0f}%) | "
          f"{sum(directions.get((sid, peer), {}).get('letGos', 0) for peer in sides)} |")
cutters = sorted(((h["cut"], sid) for sid, h in heads.items() if h["cut"] > 0), reverse=True)
print(f"\n### Servers whose `cutTicks` rose in the window ({len(cutters)}; with a ring on all four lines: {sum(1 for _, sid in cutters if sid in centres)})\n")
print("| server | cutTicks rose | last cut ms | ahead ms | skipped | moved ms | its lowest direction's ticks in step % |")
print("| --- | --- | --- | --- | --- | --- | --- |")
for count, sid in cutters[:40]:
    h = heads[sid]
    mine = sorted((d["pct"], b) for (a, b), d in directions.items() if a == sid and d["pct"] is not None)
    print(f"| {sid} | {count:,} | {h['lastCut']:g} | {h['ahead']:g} | {h['skipped']} | {h['moved']:,.0f} | " + (f"{mine[0][0]:.1f} (with {mine[0][1]})" if mine else "no timed tick") + " |")
low = [(pct, name) for pct, name, _ in (timed or []) if pct < 50]
at_cutters = sum(1 for _, name in low if (heads.get(name.split(">")[0]) or {}).get("cut", 0) > 0)
print(f"\nRing directions under 50% in step: {len(low)}; at servers whose cutTicks rose in the window: {at_cutters}")
skipping = sorted(((h["skipped"], sid) for sid, h in heads.items() if h["skipped"] > 0), reverse=True)
print("Servers that skipped a tick number in the window: " + (", ".join(f"{sid} {count}" for count, sid in skipping[:30]) or "none"))
