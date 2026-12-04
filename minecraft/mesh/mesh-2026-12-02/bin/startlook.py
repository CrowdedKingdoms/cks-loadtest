#!/usr/bin/env python3
"""startlook.py: each server's log since its start, asked at once: did it finish starting, log the warm-up and its save slot, the head room's
line, the seam's lines; how many ERROR and WARN lines and which; fluidPeersOtherNow, editPeersOldNow, links and fleet up of its last meter line."""
import os, re, subprocess, sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, os.environ["LT"] + "/minecraft/mesh")
import mesh  # noqa: E402
grid = mesh.load(Path(os.environ["RUN"]))
CMD = r'''cd /opt/mc-mesh; L=server.log
echo "done=$(grep -ac 'Done (' $L) warm=$(grep -ac 'warmed up for the first player' $L) warmFailed=$(grep -ac 'warm-up for the first player from another server failed' $L) slot=$(grep -ac 'saves the world' $L) head=$(grep -ac 'head room: cutTicks' $L) err=$(grep -ac '/ERROR\]' $L) warn=$(grep -ac '/WARN\]' $L) stores=$(grep -ac 'and this server' $L) taken=$(grep -ac 'has not said it takes stored edits' $L)"
grep -a 'warmed up for the first player' $L | tail -1 | sed -E 's/.*in ([0-9]+) ms.*/warmMs=\1/'
grep -a 'Crowded Kingdoms meter:' $L | tail -1 | grep -oE 'links=[0-9]+| up=[0-9]+|fluidPeersOtherNow=[0-9]+|editPeersOldNow=[0-9]+|players=[0-9]+' | tr '\n' ' '; echo
grep -a '/ERROR\]' $L | sed -E 's/^\[[0-9:]+\] //' | cut -c1-150 | sort | uniq -c | sort -rn | head -4
grep -a '/WARN\]' $L | sed -E 's/^\[[0-9:]+\] //; s/[0-9]+/N/g' | cut -c1-130 | sort | uniq -c | sort -rn | head -5'''
def ask(server):
    try:
        return server["id"], subprocess.run(["tailscale", "ssh", f"ubuntu@{server['ssh']}", CMD], capture_output=True, text=True, timeout=90).stdout
    except Exception as error:  # noqa: BLE001
        return server["id"], f"unread {error}"
with ThreadPoolExecutor(32) as pool:
    rows = list(pool.map(ask, grid["servers"]))
head, warm, odd, lines = Counter(), [], [], Counter()
for sid, out in rows:
    parts = out.splitlines()
    first = parts[0] if parts else ""
    flags = dict(p.split("=") for p in first.split() if "=" in p)
    meter = dict(p.split("=") for p in (parts[2] if len(parts) > 2 else "").split() if "=" in p)
    ms = re.search(r"warmMs=(\d+)", out)
    if ms:
        warm.append(int(ms.group(1)))
    want_links = len(grid["servers"]) - 1
    ok = (flags.get("done") == "1" and flags.get("warm") == "1" and flags.get("warmFailed") == "0" and flags.get("slot") == "1" and int(flags.get("head", 0)) > 0
          and flags.get("stores") == "0" and flags.get("taken") == "0" and meter.get("links") == str(want_links) and meter.get("up") == "1"
          and meter.get("fluidPeersOtherNow") == "0" and meter.get("editPeersOldNow") == "0")
    head["ok" if ok else "odd"] += 1
    if not ok:
        odd.append(f"{sid}: {first} | {parts[2] if len(parts) > 2 else ''}")
    for line in parts[3:]:
        m = re.match(r"\s*(\d+) (.*)", line)
        if m:
            lines[m.group(2)] += int(m.group(1))
print(f"start look: {head['ok']} of {len(rows)} servers started once, warmed up, said their save slot, write the head room's line, are linked to every other, hold their fleet session, "
      f"and name no server that stores fluids the other way or is on an older jar; odd: {head['odd']}")
if warm:
    print(f"warm-up: {len(warm)} servers, {min(warm)} to {max(warm)} ms")
for line in odd[:20]:
    print("  ODD " + line)
for text, count in lines.most_common(14):
    print(f"  {count:5d}  {text}")
