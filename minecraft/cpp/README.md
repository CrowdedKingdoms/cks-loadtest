# ck-mc-load

One process, many offline Minecraft **26.3** clients. Each client logs in and moves as a
player's game does. A `seam` or `triangle` bot flies above the last server feet position
and sends the movement, sprint and arm-swing inputs. A `wander` bot walks on the ground:
it reads each chunk's heightmap and the blocks around its surface, falls onto it, and rises
where the ground does. On the ground it can be given a role and do what a player does:
dig and build, pour and take up water and lava, throw levers and lay redstone dust, hit
mobs, drop and pick up items. It does not chat, run commands, or speak the CK UDP protocol.

- `seam` — east to about x=2013, pause, west to about x=1986, pause, repeat
- `triangle` — `LT_MC_WAYPOINTS=x,y,z,side;...` (the y is not a fly height)
- `wander` — random headings at `LT_MC_WANDER_BPS` blocks per second (default 2), inside
  the bot's box or `bounds` when there is one, LoadWalker's headings when there is none
- `stand` — on the ground where the server put it, sending what a player standing still
  sends: the end of every tick and its position once a second. `speed 0` does the same to
  the wander bots

A bot that walks looks at the ground ahead and keeps off lava, fire, magma, cactus, sweet
berries, powder snow, a drop of more than three blocks and water it could not get out of;
hurt by the world, it steps back. `rise 3` makes it go up no more than three blocks in a
step either, so that it can come down again from where it went up. A bot the server keeps putting back at one spot turns,
hops, digs, and at last asks to be moved (`list stuck`) and logs in again. `stats` counts
`haz_avoided_<kind>`, `haz_retreats`, `stuck_now`, `stuck_total` and `connect_retries`
(a first connect made again, with the waits of a rejoin). CK-MC-LOAD.md, "Hazards", "Held
in one place", "Standing still", "Rejoin".

A `ClientboundTransferPacket` is followed, and a lost connection is joined again.
The same lines LoadWalker prints (`phase=play`, `at x y z`, `east pause done`) go to
stdout, or to the journal, and, when the harness asks, to that bot's log file.

Flight is `LT_MC_FLY_CLEARANCE` blocks above the last server teleport (default 8),
with `onGround` clear and the player-abilities flying bit set. The servers run with
`allow-flight=true`, which the ground walk needs too. The harness widens its near-seam
Y check by the clearance.

[CK-MC-LOAD.md](CK-MC-LOAD.md) is the full description: paths, the ground walk, the
activities, the control commands, the lines to count, the tests.

## Activities

```text
activity blocks=0.25,fluids=0.05,redstone=0.05,mobs=0.15,items=0.10
activity-rate 12
activity-flow 0.1
activity-points redstone 1996,64,-40;2003,64,-40
activity off
```

`activity` (and `--activity`) gives that share of the wander bots each role, by bot name;
the rest only wander. `activity-rate` is actions a bot starts in a minute, `activity-flow`
the share of poured fluids left to flow, `activity-points` block coordinates a role is
given (redstone bots click them; no bot digs or builds within 6 blocks of one). `stats`
gains `act_<role>_sent`, `act_<role>_ok` and `act_<role>_refused` for each role, and
`act_skipped_no_item`, `act_skipped_no_target`, `act_items_picked` and `act_escapes`. A
bot needs the items for its role in its hotbar: a server gives it none unless it has a
kit for load accounts. Roles, limits and how each action is confirmed are in
CK-MC-LOAD.md, "Activities".

Packet ids are generated from the deobfuscated 26.3 common jar, and the block states,
items and entity types from the game's own registries:

```bash
python3 dump_packet_ids.py --jar /path/to/minecraft-common-deobf-26.3.jar --out include/PacketIds.hpp
S=<a server folder that has started once>
java -cp "$S/versions/26.3/server-26.3.jar:$(find $S/libraries -name '*.jar' | tr '\n' ':')" \
     tools/DumpGameIds.java > include/GameIds.hpp
```

## Build

```bash
cmake -S minecraft/cpp -B minecraft/cpp/build
cmake --build minecraft/cpp/build
minecraft/cpp/build/protocol_test
```

## One bot

```bash
minecraft/cpp/build/ck-mc-load --name Load1 --host 127.0.0.1 --port 25565 --path seam
```

## From the harness

`LT_MC_ENGINE=cpp` starts this binary and sends `add` on `LT_MC_CPP_CONTROL`
(default `127.0.0.1:9119`). Seam pose, age JSON, whitelist, and the HTTP API stay
in `mc-harness.mjs`. `LT_MC_DIST` is not required in this mode. `LT_MC_THREADS`
is the epoll worker count (default 1).

```text
add <name> <host> <port> <path> <bps> <clearance> <maxSeconds> <waypoints|-> <log>
stop <name>
stop-all
quit
```

Since 2026-11-25 the control socket has its own thread, takes many connections and many lines a write, and answers
more commands: `stats` (counts by phase, rejoins, crossings), `list <phase>`, `bounds`, `grid`, `rally x z radius
[count]` and `unrally`, `speed`, `altitude`, `connect-retries`, `hazards`. A bot that loses its connection joins the
server it first joined again, with backoff, whether it had been in the world or not; one that dies respawns. `--journal <file>` writes one log for every bot, off the tick. Each of these is
described in [CK-MC-LOAD.md](CK-MC-LOAD.md); the tool that drives many generators at once is
[../mesh/README.md](../mesh/README.md).
