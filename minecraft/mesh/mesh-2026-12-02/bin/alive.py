#!/usr/bin/env python3
"""alive.py: every server's unit state, restarts and crash reports, asked at once; one line for any that is not `active 0 0`, then a sum."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, os.environ["LT"] + "/minecraft/mesh")
import mesh  # noqa: E402
grid = mesh.load(Path(os.environ["RUN"]))
def ask(server):
    try:
        out = subprocess.run(["tailscale", "ssh", f"ubuntu@{server['ssh']}", "echo $(systemctl is-active mc-mesh) $(systemctl show mc-mesh -p NRestarts --value) $(ls /opt/mc-mesh/crash-reports 2>/dev/null | wc -l)"],
                             capture_output=True, text=True, timeout=60).stdout.strip()
    except Exception as error:  # noqa: BLE001
        out = f"unread {error}"
    return server["id"], out
with ThreadPoolExecutor(32) as pool:
    rows = list(pool.map(ask, grid["servers"]))
odd = [f"{sid} {out}" for sid, out in rows if out != "active 0 0"]
for line in odd:
    print(line)
print(f"servers: {sum(1 for _, out in rows if out.startswith('active'))} of {len(rows)} active, {sum(int(out.split()[1]) for _, out in rows if len(out.split()) == 3 and out.split()[1].isdigit())} restarts, "
      f"{sum(int(out.split()[2]) for _, out in rows if len(out.split()) == 3 and out.split()[2].isdigit())} crash reports, {len(odd)} not `active 0 0`")
