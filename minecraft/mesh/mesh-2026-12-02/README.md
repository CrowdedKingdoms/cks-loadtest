# The second full mesh, 2026-12-02: its recipe

What ran 100 game servers and a default server with 3,000 players on CK's dev tier for 45 minutes. The account of
how to run one again, and what the runs taught, is in [../README.md](../README.md), "How to run a mesh again".

| File | What it is |
| --- | --- |
| `env.sh` | Every step as a shell function, in the order the run used them. The paths of the machine that ran it are variables; the ones marked "yours" must be set first. It holds no secret and names no organization or app |
| `steps.json` | The hold: 45 minutes, a fifth of the bots each role at 12 actions a bot a minute, redstone apart at 0.25 and fluids apart at 0.5, `rise 3` |
| `kit.json` | What every bot carries: cobblestone, a water bucket, a lava bucket, sticks to click with, redstone |
| `bin/names.py` | Asks every new machine its own name over its tailnet address |
| `bin/prewarm.sh`, `bin/upstop.sh` | Java or the build tools installed ahead; Ubuntu's own upgrade run ended where it holds apt |
| `bin/startlook.py` | Each server's log since its start: one start, the warm-up, the save slot, the links, the fleet session, no neighbour that stores fluids the other way or runs an older jar; its ERROR and WARN lines by kind |
| `bin/alive.py` | Every server's unit state, restarts and crash reports |
| `bin/gauges.py` | Named keys of every server's last meter line: least, median, most (`gauges.py mobsNow chunksNow`) |
| `bin/forceloads.py` | Forces every laid stage's chunks again after `pregen --remove` let them go |
| `bin/fetch.py` | Every server's whole log, gzipped, into `$OUT/logs` |
| `bin/seamdir.py` | The seam by direction over a window: ticks in step each way, the servers with a ring on all four lines, the head room's cuts, tick numbers skipped |
| `bin/extras.py` | Lines `holdlog.py`'s tables do not show, counted and kept: calls told to wait by hub and answer, reads made for another server by the minute, orders that ran out, token refreshes a minute, ERROR and WARN lines by kind |

The scripts need `LT` (this checkout), `RUN` (the mesh's run folder) and `OUT` (the run's own folder, outside git),
which `env.sh` sets. They reach a machine over Tailscale SSH and no other way, and read: none changes a server
but `forceloads.py`.

Three reads of the tier are the caller's own and not in `env.sh`: a versions command (`VERS`), the app's stored
rows (`ROWS_CMD`) and the organization's open fleet sessions (`SESSIONS_CMD`). The run read them before the first
machine, at every look and after the stop.

`seamdir.py` and `extras.py` were run again from here on the run's kept logs and gave the run's own figures. The
functions of `env.sh` are the run's with its paths taken out; the file was sourced after that change and not run
against machines. Two things were added on 2026-12-06 for the next mesh, and neither ran in this one:
`PAYLOAD_EXTRA`, more flags for `payload_mesh` (empty unless set, which is the payload this run had), and the
`mesh.py switches` line in `up_mesh`.
