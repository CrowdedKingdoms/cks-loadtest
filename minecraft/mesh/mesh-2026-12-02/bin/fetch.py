#!/usr/bin/env python3
"""fetch.py: every server's log copied to $OUT/logs/<id>.log.gz (kept gzipped), 16 at a time."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, os.environ["LT"] + "/minecraft/mesh")
import mesh  # noqa: E402
grid = mesh.load(Path(os.environ["RUN"]))
out = Path(os.environ["OUT"]) / "logs"
out.mkdir(exist_ok=True)
def get(server):
    with open(out / f"{server['id']}.log.gz", "wb") as file:
        return server["id"], subprocess.run(["tailscale", "ssh", f"ubuntu@{server['ssh']}", "gzip -c /opt/mc-mesh/server.log"], stdout=file, timeout=600).returncode
with ThreadPoolExecutor(16) as pool:
    done = list(pool.map(get, grid["servers"]))
print(f"logs: {sum(1 for _, rc in done if rc == 0)} of {len(done)} copied; failed: {[sid for sid, rc in done if rc != 0]}")
