# Seam regression

One command runs named tests against a live pair. A test drives the server's headless client, which speaks the game protocol and follows a transfer. Adding a test is adding one module next to `regression.py` with a `run(session)` function. The command picks it up.

The driver is scenario.py's ssh and Reach. The command passes the pair's own log (`/opt/mc/p4/logs/latest.log`) and script file (`/opt/mc/p4/steps.txt`) into Reach, and reads and appends through those helpers. Reach's default for every other caller stays `/opt/mc-mesh/server.log` and `/opt/mc-mesh/steps.txt`. The command does not open a Tailscale session of its own, and it does not discover a script file.

```bash
python minecraft/regression/regression.py
python minecraft/regression/regression.py hotbar --west <west-host> --east <east-host> --player SeamWest1126
python minecraft/regression/regression.py move --west <west-host> --east <east-host> --player SeamMove1207
python minecraft/regression/regression.py blocks --west <west-host> --east <east-host> --player SeamBlock1207
python minecraft/regression/regression.py ride --west <west-host> --east <east-host> --player SeamRide1207
python minecraft/regression/regression.py all --west <west-host> --east <east-host> --player SeamWest1126
```

`--west` and `--east` are Tailscale host names (or `SEAM_WEST` and `SEAM_EAST`). `--player` is an existing `Seam*` account (`SEAM_PLAYER`). The west server must already be running. `Reach.append` writes `/opt/mc/p4/steps.txt` on that host, the script file the west process is already reading. The command does not restart the server. Both game servers listen on port 25565, and the client step this test appends passes that port. A mesh scenario's own client step still uses 25599.

A failed step stops the run. Later tests in `all` are not started.

## hotbar

The line is block x = 2000. The player stands near x = 1990, z = -30, with one distinct item in each of hotbar.0 through hotbar.8. hotbar.3 is then replaced with a different item. `fly` moves them to x = 2012. The west log shows the handoff (`handed on`, by the relay on this pair, or `transferred to` and `playing on` when a transfer packet is sent). The same nine indexes are then read on the east, where the player is.

Each write is `console item replace entity <name> hotbar.N with <item> 1`. Each read is `console data get entity <name> Inventory[{Slot:Nb}]`, which the server logs as `System chat:`. The run passes when hotbar.3 is still the replacement and the other eight are still the original items.

```bash
python minecraft/regression/regression.py hotbar --until A --west <west-host> --east <east-host> --player SeamWest1126
python minecraft/regression/regression.py hotbar --until B --west <west-host> --east <east-host> --player SeamWest1126
```

`--until A` stops after the nine items are in place. `--until B` stops after the one replacement, before the cross. The default is the full cross.

## move

One Seam player walks from the west server to the east server. The line is block x = 2000. Their saved place is x = 1900, y = 100, z = -30, so logging in does not hand them across. `tp` puts them at x = 1990, z = -30. `fly` then walks them (0.2158 blocks a tick) to x = 2012. The client step is `client <name> 25565` inside the west server.

On this pair the cross is a relay handoff. The west log must show `crossed into` and `handed on` `by the relay` for that player, and `Headless client <name> reached 2012`. The east log must show `Crowded Kingdoms cluster: <name> plays on` with `(transferred`, and `data get entity <name> Pos` must come back as `System chat:` for that player on the east side of the line. The run fails if the west log shows `Headless client <name>: disconnected:` during the walk, or either log shows `<name> moved too quickly!` or `<name> moved wrongly!`. The player's `quit` is sent after those checks.

`--player` defaults to SeamMove1207 when neither `--player` nor `SEAM_PLAYER` is set. `all` still needs a player, because it also runs hotbar.

```bash
python minecraft/regression/regression.py move --west <west-host> --east <east-host>
python minecraft/regression/regression.py move --west <west-host> --east <east-host> --player SeamMove1207
```

## blocks

One Seam player places four blocks, two on each side of the line, and both servers must still have each one. The line is block x = 2000. Their saved place is x = 1900, y = 100, z = -30, so logging in does not hand them across. The blocks sit at the feet y `show` reports once the player is at that place, or at x = 1990, z = -30 when relocate did not move them. z is off the walk at z = -30:

| where | x | y | z | block |
| --- | --- | --- | --- | --- |
| west | 1996 | feet y | -26 | minecraft:stone |
| west | 1998 | feet y | -34 | minecraft:cobblestone |
| east | 2002 | feet y | -26 | minecraft:oak_planks |
| east | 2004 | feet y | -34 | minecraft:glass |

West x is strictly west of the line. East x is strictly east of it. `tp` puts the player at x = 1990, z = -30. `fly` then walks them (0.2158 blocks a tick) to x = 2012, and back to x = 1990. The client step is `client <name> 25565` inside the west server.

Each placement first runs `console setblock <x> <y> <z> minecraft:air` on the server that owns that spot. `Changed the block` means the column was cleared. `Could not set the block` on that air step is success only when `console execute if block <x> <y> <z> minecraft:air` logs `Test passed`. Any other result fails the run. The placement then runs `console setblock <x> <y> <z> <block>` and still requires `System chat:` `Changed the block at <x>, <y>, <z>`. If that setblock returns `Could not set the block`, that one spot moves a few blocks in z, at the same y, on the same side of the line, off z = -30, and off the other spots, and the block is placed there. Later reads and the cleanup use those coordinates. `That position is not loaded` fails the run. `console forceload add` loads those chunks first. Each later read is `console execute if block <x> <y> <z> <block>`, which the server logs as `System chat:` `Test passed` or `Test failed`.

On this pair each cross is a relay handoff. Going east, the west log must show `crossed into` and `handed on` `by the relay` for that player, and `Headless client <name> reached 2012`. The east log must show `Crowded Kingdoms cluster: <name> plays on` with `(transferred`. Coming back, that handoff is in the east log, `Headless client <name> reached 1990` is in the west log, and the west log shows `plays on` with `(transferred`. The run fails if the west log shows `Headless client <name>: disconnected:` during either walk, or either log shows `<name> moved too quickly!` or `<name> moved wrongly!`.

After both crossings, all four spots are read on the west server and again on the east server, at the coordinates that were actually placed. Missing, air, or a different block at that exact spot fails the run, including a block that exists only on the side that placed it.

Cleanup runs only after those reads succeed. The west server runs `console setblock <x> <y> <z> minecraft:air` for the two west blocks, and the east server does the same for the two east blocks, at the coordinates that were placed. Each removal must log `Changed the block at <x>, <y>, <z>`. Then `console execute if block <x> <y> <z> minecraft:air` must log `Test passed` for every spot on both servers. `Test failed` there means the block is still present. A spot that is air on the server that removed it and still the placed block on the other server fails the run. That failure is raised from `run`. It is not caught and printed as a warning. The player's `quit` is sent after the empty-spot checks.

`--player` defaults to SeamBlock1207 when neither `--player` nor `SEAM_PLAYER` is set. `all` still needs a player, because it also runs hotbar and move.

```bash
python minecraft/regression/regression.py blocks --west <west-host> --east <east-host>
python minecraft/regression/regression.py blocks --west <west-host> --east <east-host> --player SeamBlock1207
```

## ride

One Seam player rides a horse from the west server to the east server. The line is block x = 2000. Their saved place is x = 1900, y = 100, z = -30, so logging in does not hand them across. A brand-new player has record version 0, so that relocate is ignored and they log in at world spawn (about x = -4.5, z = 8.5). That is still west of the line. When the login is not near x = 1900 and z = -30, `tp` puts them at x = 1990, z = -30, and the run requires that stand before `mount`. The client step is `client <name> 25565` inside the west server. The headless client stays in that process.

`mount <name> minecraft:horse saddle tame` creates the horse at the player's feet and seats them. `fly` then rides them (0.2158 blocks a tick) to x = 2012. The dev scenarios name the type `minecraft:horse`. No blocks are placed, and the run does not send `forceload`.

On this pair the cross is a relay handoff. The west log must show `Crowded Kingdoms cluster: <name> (riding a minecraft:horse) crossed into` and `handed on` and `by the relay`, and `Headless client <name> reached 2012`. The east log must show `Crowded Kingdoms cluster: <name> plays on` with `(transferred` and `with the vehicle they rode`. After the handoff, `things minecraft:horse` on each server must show that horse's UUID with `riders: <name>` only on the east. The same UUID must not still be on the west.

The run fails if the west log shows `Headless client <name>: disconnected:` during the ride, or either log shows `<name> moved too quickly!` or `<name> moved wrongly!`, or `could not get on the`, or they arrive on foot (the east line lacks the vehicle, or a log says `arrive on foot`), or the horse UUID is still on the west. `things` only lists loaded horses. A named player's record can still say `with the vehicle they rode` when both servers log none, and that login is `startRiding`. `getoff` dismounts them, `console data remove entity <name> RootVehicle` drops the saved seat, and `console kill <uuid>` runs on both servers for this player's horse only. That horse is one `things` lists with `riders: <name>`, or the vehicle UUID from this run's `with the vehicle they rode` / `startRiding` login (the `horse:<uuid>@` on that player's view line). `quit` saves the record without the horse, `relocate` is sent again, and the login the stand check reads is the next one. A fresh name has no record, so it logs in once. Before that login, that same horse is removed, and `things` must no longer list it on either server. A horse with no rider, or another rider, does not fail the run. After the checks, the same dismount and kill run, and then `quit` is sent.

When neither `--player` nor `SEAM_PLAYER` is set, each run uses a new name (`Seam` plus eight hex digits), so the login has no saved record and no horse. `--player` still uses the name it is given. `all` still needs a player, because it also runs hotbar, move, and blocks.

```bash
python minecraft/regression/regression.py ride --west <west-host> --east <east-host>
python minecraft/regression/regression.py ride --west test-mc-p5-4 --east test-mc-p5-5 --player SeamRide1207
```
