# ck-mc-load

One process, many offline Minecraft **26.3** clients. Each client logs in and moves as a
player's game does. A `seam` or `triangle` bot flies above the last server feet position
and sends the movement, sprint and arm-swing inputs. A `wander` bot walks on the ground:
it reads each chunk's heightmap, falls onto it, and rises where the ground does. It does
not chat, break blocks, or speak the CK UDP protocol.

- `seam` — east to about x=2013, pause, west to about x=1986, pause, repeat
- `triangle` — `LT_MC_WAYPOINTS=x,y,z,side;...` (the y is not a fly height)
- `wander` — random headings at `LT_MC_WANDER_BPS` blocks per second (default 2), inside
  the bot's box or `bounds` when there is one, LoadWalker's headings when there is none

A `ClientboundTransferPacket` is followed, and a lost connection is joined again.
The same lines LoadWalker prints (`phase=play`, `at x y z`, `east pause done`) go to
stdout, or to the journal, and, when the harness asks, to that bot's log file.

Flight is `LT_MC_FLY_CLEARANCE` blocks above the last server teleport (default 8),
with `onGround` clear and the player-abilities flying bit set. The servers run with
`allow-flight=true`, which the ground walk needs too. The harness widens its near-seam
Y check by the clearance.

[CK-MC-LOAD.md](CK-MC-LOAD.md) is the full description: paths, the ground walk, the
control commands, the lines to count, the tests.

Packet ids are generated from the deobfuscated 26.3 common jar:

```bash
python3 dump_packet_ids.py --jar /path/to/minecraft-common-deobf-26.3.jar --out include/PacketIds.hpp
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
[count]` and `unrally`, `speed`, `altitude`. A bot that loses its connection joins the server it first joined again,
with backoff; one that dies respawns. `--journal <file>` writes one log for every bot, off the tick. Each of these is
described in [CK-MC-LOAD.md](CK-MC-LOAD.md); the tool that drives many generators at once is
[../mesh/README.md](../mesh/README.md).
