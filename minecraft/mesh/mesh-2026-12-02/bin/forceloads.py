#!/usr/bin/env python3
"""forceloads.py: every laid stage's chunks forced again on both of its servers, from the records in <run>/stages (the stage's own
first step). `pregen --remove` lets every forced chunk go, the stages' too, and a ring in a chunk nobody stands near stops."""
import json
import os
import sys
from pathlib import Path
sys.path.insert(0, os.environ["LT"] + "/minecraft/mesh")
import mesh  # noqa: E402
run = Path(os.environ["RUN"])
grid = mesh.load(run)
by_id = {s["id"]: s for s in grid["servers"]}
lines = {}
for path in sorted((run / "stages").glob("*.json")):
    for e in json.loads(path.read_text()).get("pairs", []):
        if e.get("turned"):
            area = f"{e['x'][0]} {e['lineZ'] - 16} {e['x'][1]} {e['lineZ'] + 15}"
        else:
            area = f"{e['lineX'] - 16} {e['z'][0]} {e['lineX'] + 15} {e['z'][1]}"
        for sid in (e["west"], e["east"]):
            lines.setdefault(sid, []).append(f"console forceload add {area}")
done = mesh.each([by_id[sid] for sid in lines], lambda server: mesh.tell_steps(run, grid, server, "\n".join(lines[server["id"]]) + "\n"), "forceloads")
print(f"forceloads: {sum(len(v) for v in lines.values())} areas forced again on {len(done)} of {len(lines)} servers")
