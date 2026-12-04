#!/usr/bin/env python3
"""extras.py [JOIN-START JOIN-END HOLD-START HOLD-END STOP]: lines of the run's logs ($OUT/logs) counted and kept that holdlog.py's tables do
not show: $OUT/analysis/extras.txt and $OUT/kept-lines/. Needs LT (this checkout) and OUT (env.sh)."""
import gzip, glob, os, re, sys
from collections import Counter, defaultdict
sys.path.insert(0, os.environ["LT"] + "/minecraft/mesh")
import holdlog  # noqa: E402
C = os.environ["OUT"]
# the join's start and end, the hold's start and end, the bots' stop (HH:MM:SS, the servers' clock); the second mesh's unless given
J0, J1, H0, H1, STOP = sys.argv[1:6] if len(sys.argv) >= 6 else ("18:07:57", "18:23:03", "18:35:23", "19:20:23", "19:27:36")
keep = {"holds-no-edit": "Crowded Kingdoms holds no edit at", "holds-another": "holds another edit at", "ran-out": "kept the order of its edits near fluid sources for",
        "not-held": "did not hold back", "washed": "puts back what a fluid washes away", "unreached": "have not reached Crowded Kingdoms", "asked-again": "had asked for it and has not got it",
        "differed": "differed from it; copying it again", "handover": "Block cache: handing", "unechoed": "has not echoed the edit at", "settled": "did not echo is settled",
        "errors": "/ERROR]", "let-go-carry": "let go of a carry nobody", "left-as-taking": "game left as this server was taking them back", "gone-5s": "has been gone for 5 s",
        "busy": "PLATFORM_BUSY", "edits-failed": "Could not load block edits"}
os.makedirs(f"{C}/kept-lines", exist_ok=True)
os.makedirs(f"{C}/analysis", exist_ok=True)
kept = {name: [] for name in keep}
told, told_min = Counter(), Counter()
at_reads, at_rows = Counter(), Counter()
own_reads = Counter()
ranout_min, ranout_n = Counter(), Counter()
first_arrival, join_long, players_long = [], 0, []
errors = Counter()
warn = Counter()
refresh_min = Counter()
prev_refresh = {}
edit_long = []
for path in sorted(glob.glob(f"{C}/logs/*.log.gz")):
    sid = os.path.basename(path)[:-7]
    with gzip.open(path, "rt", errors="replace") as file:
        text = file.read()
    for line in text.splitlines():
        at = line[1:9]
        for name, key in keep.items():
            if key in line:
                kept[name].append(f"{sid} {line[:600]}")
        if "was told to wait" in line:
            found = re.search(r"Crowded Kingdoms: (\S+) was told to wait \((\w+)", line)
            if found:
                told[(found.group(1), found.group(2), "join" if J0 <= at <= J1 else "hold" if H0 <= at <= H1 else "before" if at < J0 else "other")] += 1
                told_min[at[:5]] += 1
        if "block edits in area" in line:
            found = holdlog.mesh.EDIT_READ.search(line)
            if found:
                if "@" in found.group(2):
                    at_reads[at[:5]] += 1
                    at_rows[at[:5]] += int(found.group(1))
                else:
                    own_reads[at[:5]] += 1
        if "kept the order of its edits" in line:
            found = re.search(r"the (\d+) that still waited", line)
            ranout_min[at[:5]] += 1
            ranout_n[at[:5]] += int(found.group(1)) if found else 0
        if "/ERROR]" in line:
            errors[re.sub(r"[0-9]+", "N", line[11:150])] += 1
        if "/WARN]" in line and J0 <= at <= STOP:
            warn[re.sub(r"Rung[0-9]+|s[0-9]{4}|[0-9]+", "N", line[11:120])] += 1
        if "Crowded Kingdoms meter:" in line:
            found = re.search(r"tokenRefreshes=(\d+)", line)
            if found:
                value = int(found.group(1))
                refresh_min[at[:5]] += value - prev_refresh.get(sid, 0)
                prev_refresh[sid] = value
    ticks, _ = holdlog.long_ticks(text, J0, J1)
    join_long += len(ticks)
    for tick in ticks:
        inbound = tick["in"].get("entities", 0) + tick["in"].get("presence", 0)
        if inbound >= 0.8 * tick["ms"]:
            first_arrival.append((sid, tick["at"], tick["ms"], inbound))
    ticks, _ = holdlog.long_ticks(text, J0, "23:59:59")
    for tick in ticks:
        cause, _ = holdlog.long_cause(tick)
        if cause == "cluster-link: players":
            players_long.append((tick["at"], sid, tick["ms"]))
        if "edit-loader" in tick["parts"]:
            edit_long.append((tick["at"], sid, tick["ms"], tick["parts"]["edit-loader"]))
for name, lines in kept.items():
    with open(f"{C}/kept-lines/{name}.txt", "w") as file:
        file.write("\n".join(lines) + ("\n" if lines else ""))
out = []
out.append("kept lines: " + ", ".join(f"{name} {len(lines)}" for name, lines in kept.items()))
out.append("told to wait, by call, answer and window: " + "; ".join(f"{call} {answer} {window} {count}" for (call, answer, window), count in sorted(told.items(), key=lambda item: -item[1])))
out.append("told to wait a minute, 18:05 to 19:28: " + " ".join(f"{minute}={told_min[minute]}" for minute in sorted(told_min) if "18:05" <= minute <= "19:28"))
out.append("reads made for another server, a minute (reads/rows): " + " ".join(f"{minute}={at_reads[minute]}/{at_rows[minute]}" for minute in sorted(at_reads)))
out.append("reads of a server's own columns that brought rows, a minute: " + " ".join(f"{minute}={own_reads[minute]}" for minute in sorted(own_reads)))
out.append("orders that ran out, a minute (areas/edits that still waited): " + " ".join(f"{minute}={ranout_min[minute]}/{ranout_n[minute]}" for minute in sorted(ranout_min)))
out.append(f"long ticks in the join: {join_long}; of them with inbound entities and presence four fifths of the tick or more: {len(first_arrival)} {first_arrival[:10]}")
out.append(f"long ticks whose largest part is cluster-link: players, from the join on: {len(players_long)}: " + " ".join(f"{at} {sid} {ms:.0f}" for at, sid, ms in sorted(players_long)[:30]))
out.append(f"long ticks with edit-loader in them, from the join on: {len(edit_long)}: " + " ".join(f"{at} {sid} {ms:.0f}ms(loader {part})" for at, sid, ms, part in sorted(edit_long)[:20]))
out.append("token refreshes a minute: " + " ".join(f"{minute}={refresh_min[minute]}" for minute in sorted(refresh_min) if refresh_min[minute]))
out.append("ERROR lines by kind: " + "; ".join(f"{count} x {text}" for text, count in errors.most_common(12)))
out.append("WARN lines from the join to the stop, by kind: " + "; ".join(f"{count} x {text}" for text, count in warn.most_common(25)))
open(f"{C}/analysis/extras.txt", "w").write("\n".join(out) + "\n")
print("\n".join(line[:2600] for line in out))
