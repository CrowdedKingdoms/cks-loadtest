#!/usr/bin/env python3
"""gauges.py KEY [KEY ...]: the named keys of every server's last meter line (and tps, p95, players), least, median, most, and the servers at the ends."""
import os, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, os.environ["LT"] + "/minecraft/mesh")
import mesh  # noqa: E402
grid = mesh.load(Path(os.environ["RUN"]))
keys = sys.argv[1:]
def ask(server):
    try:
        return server["id"], subprocess.run(["tailscale", "ssh", f"ubuntu@{server['ssh']}", "grep -a 'Crowded Kingdoms meter:' /opt/mc-mesh/server.log | tail -1"], capture_output=True, text=True, timeout=60).stdout
    except Exception as error:  # noqa: BLE001
        return server["id"], ""
with ThreadPoolExecutor(32) as pool:
    rows = list(pool.map(ask, grid["servers"]))
print(f"{len([1 for _, line in rows if line])} of {len(rows)} servers answered; lines written {min((line[1:9] for _, line in rows if line), default='-')} to {max((line[1:9] for _, line in rows if line), default='-')}")
for key in ["tps", "msptP95", "players"] + keys:
    values = []
    for sid, line in rows:
        found = re.search(r"\b" + key + r"=(-?\d+(?:\.\d+)?)", line)
        if found:
            values.append((float(found.group(1)), sid))
    if not values:
        print(f"{key}: not in any line")
        continue
    values.sort()
    print(f"{key}: sum {sum(v for v, _ in values):,.0f}, least {values[0][0]:g} ({values[0][1]}), median {values[len(values) // 2][0]:g}, most {values[-1][0]:g} ({values[-1][1]}); "
          f"servers above 0: {sum(1 for v, _ in values if v > 0)}")
