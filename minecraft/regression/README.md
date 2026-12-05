# Seam regression

One command runs named tests against a live pair. A test drives the server's headless client, which speaks the game protocol and follows a transfer. Adding a test is adding one module next to `regression.py` with a `run(session)` function. The command picks it up.

The driver is scenario.py's ssh and Reach. The command passes the pair's own log (`/opt/mc/p4/logs/latest.log`) and script file (`/opt/mc/p4/steps.txt`) into Reach, and reads and appends through those helpers. Reach's default for every other caller stays `/opt/mc-mesh/server.log` and `/opt/mc-mesh/steps.txt`. The command does not open a Tailscale session of its own, and it does not discover a script file.

```bash
python minecraft/regression/regression.py
python minecraft/regression/regression.py hotbar --west <west-host> --east <east-host> --player SeamWest1126
python minecraft/regression/regression.py all --west <west-host> --east <east-host> --player SeamWest1126
```

`--west` and `--east` are Tailscale host names (or `SEAM_WEST` and `SEAM_EAST`). `--player` is an existing `Seam*` account (`SEAM_PLAYER`). The west server must already be running. `Reach.append` writes `/opt/mc/p4/steps.txt` on that host, the script file the west process is already reading. The command does not restart the server. Both game servers listen on port 25565, and the client step this test appends passes that port. A mesh scenario's own client step still uses 25599.

A failed step stops the run. Later tests in `all` are not started.

The client has to be the build that can send a survival hotbar swap (`swap` / `walkon` on the headless client). A jar from before that change cannot run this test.

## hotbar

The line is block x = 2000. The player stands on the west, changes hotbar slot 3, then walks to x = 2012 so the pair's margin hands them to the east server. The client follows that transfer. The same session must still be in play on the far side.

Slot 3 is checked three times, and each check is printed:

1. After a survival swap puts brick there.
2. After a survival swap replaces it with stone, before the cross.
3. After the transfer.

The run passes only when the third check is `minecraft:stone`. Brick, empty, or any other item fails it. The swap is a container click, the kind a survival client sends. The creative-menu slot packet is not used.
