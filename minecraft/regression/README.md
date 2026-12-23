# Seam regression

One command runs named tests against the live test Minecraft mesh (`test-va-mc-*`). A test drives the proxy's headless client, which speaks the game protocol, and the sim that owns that player. Adding a test is adding one module next to `regression.py` with a `run(mesh)` function and a `PLAYER` default. The command picks it up.

```bash
python minecraft/regression/regression.py
python minecraft/regression/regression.py hotbar --player SeamWest1126
python minecraft/regression/regression.py blocks --player SeamBlock1207
python minecraft/regression/regression.py ride
python minecraft/regression/regression.py all
```

`--proxy` (or `SEAM_PROXY`) is the proxy's Tailscale name, default `test-va-mc-proxy-1`. `--sims` (or `SEAM_SIMS`) is a comma-separated list of sim Tailscale names. Left unset, the command takes every online Tailscale peer named `test-va-mc-sim-N`. Addresses are refused. `--player` (or `SEAM_PLAYER`) must fullmatch `Seam[A-Za-z0-9_]{1,12}`. With none, hotbar uses `SeamWest1126`, blocks `SeamBlock1207`, and ride a new `Seam` plus eight hex digits each process. `all` runs every test, each with its own default player, and stops at the first failure.

## The mesh

Every host reads `/opt/crowdycraft/world/steps.txt` (`-Dcrowdedkingdoms.server.scriptFile`) and logs to `/opt/crowdycraft/world/logs/latest.log`. The step file is `crowdycraft:crowdycraft` 0644, so `ubuntu` appends with `sudo tee -a`, and clearing it (`isolate_steps` from `minecraft/mesh/scenario.py`) writes the blank copy with sudo and keeps the owner and mode. The log has NUL runs, which the reader drops. Reads go through `scenario.py`'s `ssh` and `Reach`. Mesh scenario callers keep their own `/opt/mc-mesh` defaults.

The proxy gets `abort`, `quit`, `age` and `client <name> 25565`. The client dials loopback and logs `Headless client <name>: playing on`. Exactly one sim then logs `Crowded Kingdoms cluster: <name> plays on <sim>`. That sim is the owner. Later steps go there: `walkto`, `mount`, `getoff`, `things`, and `console` commands. The proxy cannot `tp`, `setblock` (`That position is not loaded`) or reliably `data get` the player.

The command clears every sim's step file before the login. A new player boards the spawn glass first. A `tp` before that boarding is overwritten when they land on the glass. After boarding, or at once when a returning player is already on the glass, every sim gets `tp <name> -10 -10`. Only the owner has the player. A player on the glass is kicked for floating in about four seconds, so this broadcast does not wait to find the owner first.

The owner can change between runs, so the command finds it after the login and after every walk, from the newest `plays on` line on any sim. A read or a setblock that answers `No entity was found`, `No player was found`, or `That position is not loaded` finds the owner again and tries once more on that sim.

`data get entity <name> Pos` on the owner must then be within two blocks of x = -10, z = -10. `tp` off the spawn glass can hand the player to another sim, so the command finds the owner again. A depth-0 cell is 512 blocks wide and x = 0 is an edge. Each walk is `walkto <name> <x> -10` on the owner and waits for `Server script: <name> reached <x> -10`. No test requires a handoff to another sim. The run quits the player it logged in, on the proxy, including after a failure.

## hotbar

The owner puts one distinct item in hotbar.0 through hotbar.8 (`console item replace entity <name> hotbar.N with <item> 1`) and then replaces hotbar.3 with `minecraft:stone`. The player walks to x = 8. On the owner after the walk, `console data get entity <name> Inventory[{Slot:Nb}]` must show stone in hotbar.3 and the other eight unchanged.

```bash
python minecraft/regression/regression.py hotbar --until A --player SeamWest1126
python minecraft/regression/regression.py hotbar --until B --player SeamWest1126
```

`--until A` stops after the nine items are in place. `--until B` stops after the one replacement, before the walk. The default is the full walk.

## blocks

Four blocks one above the feet y of the stand, two strictly west of x = 0 and two strictly east, off the walk at z = -10. Those spots are air, so cleanup back to air does not leave holes in the ground:

| x | y | z | block |
| --- | --- | --- | --- |
| -4 | feet y + 1 | -6 | minecraft:stone |
| -2 | feet y + 1 | -14 | minecraft:cobblestone |
| 2 | feet y + 1 | -6 | minecraft:oak_planks |
| 4 | feet y + 1 | -14 | minecraft:glass |

Each placement runs on the owner. `console setblock <x> <y> <z> minecraft:air` first: `Changed the block`, or `Could not set the block` with `console execute if block <x> <y> <z> minecraft:air` logging `Test passed`. Then `console setblock <x> <y> <z> <block>` must log `Changed the block at <x>, <y>, <z>`. The player walks to x = 8 and back to x = -10. On the owner, `console execute if block <x> <y> <z> <block>` must log `Test passed` for each spot. Cleanup runs only after that: each spot is set to air (`Changed the block at`) and must then read as air. A miss there fails the run.

## ride

`mount <name> minecraft:horse saddle tame` on the owner seats the player on a new horse. `things minecraft:horse` must list one horse with `riders: <name>`, and its UUID is this run's horse. `walkto` rides it to x = 8. The owner after the walk must list that same UUID with `riders: <name>`, and `show` must log health of at least 19. A `could not get on the` warning fails the run. Cleanup runs on the owner before `quit`, also after a failure once the horse is known: `getoff`, `console kill <uuid>` must log `Killed`, and `things` must no longer list that UUID. A horse with no rider, or another rider, is left alone.
