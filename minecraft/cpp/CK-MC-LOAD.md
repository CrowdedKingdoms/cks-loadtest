# ck-mc-load

One process that plays many offline Minecraft 26.3 clients. It replaces a pile of LoadWalker JVMs for a mesh climb. Each bot is one TCP connection inside this process. A `seam` or `triangle` bot flies. A `wander` bot walks on the ground, and flies when it is rallied or an `altitude` is set. A `stand` bot stands on the ground. A bot that walks keeps off what a player would ("Hazards"), and knows when the server holds it in one place ("Held in one place"). A bot on the ground can be given a role: it digs and builds, pours and takes up water and lava, throws levers and lays redstone dust, hits mobs, or drops and picks up items ("Activities"). The process does not chat, run commands, or speak CK's UDP protocol.

The source is `cks-loadtest/minecraft/cpp`. Linux waits with epoll and an eventfd. macOS waits with kqueue and a pipe.

## What one bot does

1. Opens a TCP connection and logs in as an offline player. The UUID is Java's `UUID.nameUUIDFromBytes("OfflinePlayer:" + name)`. Load1 is `0992312c-c078-3fb3-907d-03a0edcf65ef`.
2. Waits for the server's position packet. That feet Y is `walkY`.
3. Flies `clearance` blocks above that Y (default 8), or at the Y an `altitude` command set. `onGround` is clear and the player-abilities flying bit is set. The server needs `allow-flight=true` or it will kick the bot for flying. A `wander` bot with no rally and no altitude stands on the ground instead: see "Ground".
4. Sends, every client tick (50 ms, 20 Hz):
   - one position packet (a bot that flies; a bot on the ground sends one when it has moved, and once a second when it has not: "Standing still")
   - forward input, and sprint on alternate 3 s (a flying bot)
   - an arm swing every 40 ticks (a flying bot)
   - a client tick end
5. In survival, asks to respawn when it dies and flies on from the new position.
6. Logs in again, after a delay, when its connection is lost: before it was ever in the world ("connect retry") and after ("rejoin").
7. Stops for good at `--max-seconds` (default 180), when told to stop, or when it has used ten connect retries or ten rejoins in a row.

`--max-seconds` counts from the bot's first tick. Time spent connecting or waiting to rejoin is part of it.

A relay handoff is not a transfer: the same TCP connection stays up, and the server that accepted the login plays the bot on the other side. When that handoff cannot start, the server sends `ClientboundTransferPacket`. The bot follows it, the way the game client and the headless Java client do: it reconnects to the named host, with handshake state 3, and keeps the cookies the last server stored. The log line is `Load1 transferred to host:port`. A relay crossing has no such line. A connection made to follow a transfer that closes before play is tried again at once, up to four times. After that it counts as a lost connection.

The bot does not answer an age menu. If the server is waiting for a birthday, it will hold the bot on the spot it spawned. Seed an adult answer first, or run a server that is not asking.

A large clearance in one packet is rejected. On the clearance rule the first move is a jump of the whole clearance. Clearance 8 is accepted. Clearance 50 shows up on the server as `moved too quickly` and the bot never walks. To fly high, leave clearance at 8 and use `altitude`, which climbs 0.4 blocks a tick. The mod's heightmap snap pulls a record down when it is within 64 blocks of the ground and the player is not already flying. The bot sends the flying bit before its first move. A climb through those 64 blocks has not been run against a real server.

## Paths

`seam` and `triangle` are the LoadWalker paths. The seam numbers are the local two-server mesh: the line is block x 2000, the margin is 8, fully west is x ≤ 1991, fully east is x ≥ 2008.

| Path | What it does |
| --- | --- |
| `seam` | Walk east to about x=2013, pause 4 s, walk west to about x=1986, pause 4 s, repeat, 0.21 blocks a tick (4.2 blocks/s). If the server position does not move toward the target for about 10 s, the bot steps 8 blocks off its Z lane and tries again. |
| `triangle` | Walk the waypoints in `--waypoints` / `LT_MC_WAYPOINTS`, shaped `x,y,z,side;x,y,z,side;...`, 0.21 blocks a tick. The y in a waypoint is not the fly height. `side` is `east`, `west`, or `north` and only labels the pause. |
| `wander` | Random headings, inside a box when there is one, on the ground. See below. |
| `stand` | On the ground where the server put it, not walking. See "Standing still". |

## Wander

A wandering bot picks a heading and keeps it for 8 to 20 s (160 to 400 ticks, drawn each time), then turns and holds again. How it turns depends on whether a box is in force.

- **With a box** (the rally square, the bot's own box or `bounds`): it turns 30 to 90 degrees, to the left or the right. A turn is never under 30 degrees. It is never over 90, so the bot keeps going roughly the way it was. With turns of up to 180 degrees a bot doubles back half the time and stays near where it started. The headings come from the bot's name through splitmix64.
- **With no box anywhere**: LoadWalker's wander, so the same name walks the headings the Java bot walks. `java.util.Random` seeded with the name's Java `hashCode`, the first heading drawn on the first tick, a turn of 30 to just under 180 degrees either way, a leg of 160 to 399 ticks, and a step of (`-sin(yaw)`, `cos(yaw)`). The bot logs `Load1 heading yaw=...` at each new leg. Nothing keeps it anywhere: on a mesh give it a box.

Speed is the `bps` of the bot's `add` line (`--bps`, default 2), in blocks per second. A `speed` command replaces it for every bot. Under 0.05 it is 0.05, but for 0: at speed 0 a wander bot stands where it is ("Standing still").

The box, the first of these that is set:

1. the rally square, while the bot is rallied
2. the bot's own box: the `waypoints` field of its `add` line, shaped `minX,minZ,maxX,maxZ`, when its path is `wander`
3. the process box: `--bounds minX,minZ,maxX,maxZ`, or the `bounds` command

With no box the bot wanders without limit.

At the edge: when the next step would leave the box, the heading is mirrored on that edge and the bot keeps its speed. It never stops there and never steps outside. A bot that finds itself outside (the box changed, or the server moved it) goes straight to the nearest spot one block inside, then wanders. Its hold timer does not run while it is outside.

The random numbers come from the bot's name: FNV-1a of the name seeds a splitmix64 generator. The same name draws the same headings, holds and rejoin jitter on every platform and in every run. The path still depends on where the server puts the bot and on when commands arrive.

Every 2 s (40 ticks) a wander bot that is not rallied, and not standing at speed 0, logs `Load1 wander x=... z=... yaw=... y=... standing`. The last word is `standing` or `in the air` (the on-ground flag it last sent) for a bot on the ground, and `flying` for one that flies. At 250 bots that is 125 lines a second in the journal.

## Ground

A `wander` bot that is not rallied, with no `altitude` set and not on its way back from one, stands on the ground, and a `stand` bot always does. It sends its abilities with the flying bit clear, its position with `onGround` set when its feet are on the ground, no input packet and no arm swing. The server still has to allow flight (`allow-flight=true`, or the flight the mod gives a load-test name): the bot's rises and its walk over water are not a player's physics.

- **Where the ground is.** The bot reads the `MOTION_BLOCKING` heightmap of every chunk the server sends (type id 4; 256 columns of 9 bits packed 7 to a long, 37 longs; the value plus the world's lowest Y is the first free Y of the column). It drops a chunk when the server forgets it, and forgets them all on a respawn packet and on a new connection. It stands on the highest column under its four corners, 0.3 blocks each way, the same support the mod's heightmap snap uses. Leaves and water count: a bot walks over treetops and across the surface of a lake.
- **The blocks around the surface.** Of each chunk the bot also keeps the sections its surface is in: from 4 blocks under the lowest column to 4 over the highest, six sections at the most, as the palette and packed indices the server sent. The 100 bots of the local runs took 0.2 MB each for it. Block updates and section updates change what is kept, and a column's first free Y follows them: a block set on the ground raises it, a block dug lowers it to the next one the heightmap counts. Deeper than that, and higher, the bot knows nothing.
- **Standing.** A bot at rest says its feet are a millionth of a millimetre (1e-9) into the ground, and says it is on the ground from the tick after it comes to rest. The server takes a player to stand on something only after a downward move that the ground stopped, and it looks before it makes the move. A bot that lands exactly on the surface is never stopped by it; the game then logs `standing on air - force-sending blocks below` for it every 10 s and the mod counts its moves toward a heightmap snap. With this, 100 bots brought 36 such lines in 8 minutes; before, each bot brought one every 10 s.
- **On water and lava.** When every column under the bot at its height has a fluid on top, the bot does not say it is on the ground: nothing is under its feet.
- **Falling.** When the ground under it is lower, the bot falls with the game's gravity (each tick the speed grows by 0.08 and is multiplied by 0.98, to at most 3.92 a tick) and lands on the column. A bot new to the world at y 210 is on the ground about 3 s later. The tick after it lands it stands and says it is on the ground before it steps down again: the server adds a fall up until a player says that, and one short drop after another without it is one long fall to the server. On a natural slope 30 bots that could be hurt were hurt 397 times in 3.5 minutes that way, and once with this.
- **Rising.** When the ground ahead is higher, the bot stops, rises 0.4 blocks a tick where it stands, and steps forward once its feet are level with the column. The server puts back a player whose move ends inside the side of a block, so the bot never moves into a column that is higher than its feet.
- **No chunk yet.** Before the first chunk, the server's Y is the ground. A bot placed with no chunk in waits for them up to 2 s (40 ticks) before it walks without: the chunks follow the position, and a bot that walked at once walked blind off the edge it was put beside. Over a column whose chunk has not arrived the bot keeps its height.
- **Put back from a rise.** When the server puts the bot back within 6 ticks of a rise, the bot rises again. That happens after a server falls behind: it then takes a run of the bot's moves in one tick, and the mod's check for a player standing on air, which looks at where the player was before the move, stands a bot that was half way up a step back down. On the local pair a 2.5 s stop of both servers stood 26 of 100 bots down; each rose again at once.
- **Under a roof.** The heightmap is the top of the world, so a bot the server placed in a cave or under a tree would rise into the block over its head. A second put-back from a rise within 3 s (60 ticks) of the first is taken for that: the bot walks on at the server's Y for 10 s (200 ticks), or until the ground ahead is at or below its feet, and then goes by the heightmap again.
- **Something the heightmap does not count.** Snow more than one layer deep, a lily pad, a carpet, an azalea, a flower pot and a few more have a collision box and are not in the heightmap (the game's block tag `blocks_motion_in_heightmap`), and a fence or a wall is a block and a half high. Where the bot keeps the block, it takes such a column to be a block higher and does not say it stands there. Where it does not, the game would put it back: a bot put back from a step on level ground rises one block where it stands, walks on at that height for the rest of 12 ticks without saying it is on the ground, and comes down on the far side. No bot met either in the local runs.
- **The ground went down.** A change the bot was not told of, or one below what it keeps, can leave its heightmap too high. A bot that says it stands a block above the real ground would be put down by the mod's heightmap snap. When the server's position is up to two blocks under the heightmap at that spot, the bot lowers the columns under its corners to it and walks on from there. No bot met this in the local runs either.
- **A server position** (a teleport, a refused move, a respawn) is the new start: the bot waits 2 ticks and walks on from there.
- **Held in place.** If the bot is within 2 blocks of where it was 10 s (200 ticks) ago, it logs `Load1 wander unstick`, takes a new heading and hops: up 1.25 blocks and down again over 12 ticks, still walking. Ticks spent rising, standing still for an action, standing in front of something it keeps off, and ticks of a bot that does not walk do not count. A bot the server puts back again and again is found sooner, by the put-backs: "Held in one place".
- **Walled in.** After three such hops in the same place the bot breaks the block over its head, when a bare hand can do that in 20 s, and one more after each further hop. This happened in the local runs: lava left to flow met water and set as cobblestone over a bot standing in it. The line is `Load65 act escape dig 1928 73 35 ok`, and `stats` counts the digs as `act_escapes`. It took that bot 40 s to the first block. A bot that cannot be hurt is the one this happens to: one that can dies in the lava and respawns.
- **The server's abilities packet.** The mod sets a load-test name flying when it joins and each time another server takes it over a line. When that packet's flying bit is not the one the bot last sent, the bot sends its own abilities again.
- **Other dimensions.** The lowest Y is -64, the overworld's, and 0 when the login or respawn packet names `minecraft:the_nether` or `minecraft:the_end`. A dimension of a data pack with another lowest Y would be read as the overworld.

`rally` and `altitude` take a wander bot off the ground: it sends the flying bit again and flies as before. `unrally` and `altitude off` put it back, once it is down at its clearance height.

## Hazards

A bot that walks looks at the ground ahead before each step, in the blocks it keeps ("The blocks around the surface"), and does not take a step a player would not. `hazards off` (`--hazards off`) turns all of it off; it is on unless set.

| It keeps off | What counts | `stats` |
| --- | --- | --- |
| Lava | A column that ends in lava, or has lava at the bot's feet or head. | `haz_avoided_lava` |
| Fire | Fire, soul fire, a campfire. | `haz_avoided_fire` |
| Magma | A magma block to stand on. | `haz_avoided_magma` |
| Cactus | A cactus, whatever its height. | `haz_avoided_cactus` |
| Sweet berries | A sweet berry bush. | `haz_avoided_berry` |
| Powder snow | Powder snow to stand on. | `haz_avoided_powder_snow` |
| A drop | Ground more than three blocks under where the bot stands. | `haz_avoided_drop` |
| Deep water | Water two blocks deep or more with no ground at its surface, or a block over it, within 6 blocks. | `haz_avoided_water` |
| A rise, when `rise` is set | Ground more than `rise` blocks over where the bot stands. | `haz_avoided_rise` |

- **Onto or beside.** The bot's box is never over a harmful column, and a step never brings it nearer to one that is in the column the step ends in or the eight around it. So it stops a column short. A harmful block counts from three blocks under the bot's feet (a pool at the foot of a bank) to its head.
- **In it already.** A bot the server put down in lava, or that lava came to, may step any way: every step is the way out. One that stands beside something may walk along it and away from it.
- **A refused step.** The bot stands that tick and walks another way for 2 s: a quarter turn to one side, then an eighth more each time that way is no good either. Refused on every side, it stands 2 s and looks again. A mob or an item it was walking to is given up.
- **A drop** is measured from where the bot stands; in a fall, from where the fall began, so that it does not walk on down a flight of ledges in one fall; and after a server position or a hop, from where it is.
- **Boxed in by drops.** The heightmap walks a bot up anything, a treetop among them, and it would then stand there for good. When for a minute it has not been more than 8 blocks from the first drop it met, and met four or more with never 20 s between two, it takes one of ten blocks or less: that costs a bot that can be hurt up to 7 of its 20 health, not its life. The line is `Load1 boxed in by drops, takes one of 6`. From a top more than ten blocks up it does not come down.
- **A rise.** `rise 3` (`--rise 3`) makes ground more than three blocks over where the bot stands a step it does not take, as a drop of more than three is; `rise off` is any height, and what a bot does unless told. Without it the ground lets a bot up everywhere and down only where a drop is short, so over an hour the bots of a grid end on its high ground and stop travelling: on a mesh of 100 servers (1 Dec 2026) 348 of 462 bots ended more than five blocks higher than they began and 31 lower, and a bot ranged 72 blocks in its first ten minutes and 19 in its last. With the limit a step up can be taken back down. It is measured as a drop is: from where the bot stands, or in a rise from where it is. A rise it would not go up counts toward "boxed in" with the drops (a pit, a ledge under a wall), and the bot then goes up one of ten blocks or less: `Load1 boxed in by rises, takes one of 6`. On a local pair on a mesh's own hilly ground (2 Dec 2026, 60 bots each way, 25 minutes): as the walk was, a bot ranged 140 blocks in its first five minutes and 24 in its last; with `rise 3`, 172 and 168. On a mesh of 100 servers that day, 3,000 bots with `rise 3`, each kept to the cell it joined and 48 blocks over its lines, kept off 1.79 million rises and 4.92 million drops in 80 minutes; 30 a server at the join were 16 to 64 after a 45-minute hold, where the bots of the day before were 1 to 95. The limit slows the gathering and does not end it.
- **Hurt by the world.** A damage event about the bot itself that names nobody (lava, fire, a cactus, cold), or less health with no damage event at all: with something harmful in the nine columns around it, the bot walks straight away from it for 2 s (`Load1 hurt, steps away`); with nothing it can see, it walks back the way it came, along the places it stood in the last few seconds (`Load1 hurt, steps back`). `stats` counts both as `haz_retreats`. A mob's blow names the mob and does not move the bot. Its own landing from more than three blocks is not stepped back from.
- **Cost.** One look when the bot's step ends in a new column or a block near it changed: nine columns, five blocks each at the most. Nothing between. A count goes up once each time a bot comes up to something, not once a tick.

What it does not do: find a way round. A bot whose box lies beyond a drop of more than three blocks, or the far side of a lava field, walks along the edge and turns, and may never get there. Bots still walk across water with a shore near, and up any height ("Rising") unless `rise` says how high. Under a roof ("Under a roof") the bot looks for harmful blocks at its own height and knows nothing of drops.

On the local pair (30 Nov 2026): a stone platform of 64 by 64 blocks with a ravine 25 deep, a terrace 6 down, two lava pools, fire, magma, cactus, berries, powder snow and a pond, 60 bots that can be hurt at 4 blocks/s for ten minutes. Deaths by the server's messages:

| | Before (dev 3a19a83) | After |
| --- | --- | --- |
| fell from a high place | 1,112 | 0 |
| tried to swim in lava | 288 | 0 |
| burned to death | 106 | 0 |
| was doomed to fall | 96 | 0 |
| others (flames, cactus, berries, magma) | 5 | 0 |
| in all | 1,607 | 0 |

Before, one bot died 151 times: it respawned two blocks from the ravine and walked in again every 4 s. After, the bots came up to lava 1,358 times, fire 562, magma 626, a cactus 364, berries 448, powder snow 300 and a drop 2,206, and stepped away from a hurt 8 times. A second run after, with 34 bots new on the platform and 26 walking in over the hills around it, also had no death; 48 times a bot boxed in took a drop of 4 to 10 blocks.

## Held in one place

A server puts a player back when a move ends inside a block. A bot shut in by blocks it cannot see, or that other bots built, was put back at nearly every move for a whole run on the cloud (228,021 positions for one bot in an hour). The bot now knows it, works its way out, and says so.

- **Held.** Twenty server positions within 10 s (200 ticks), none more than 2 blocks from the first. The line is `Load1 stuck at 8 64 8 (20 put-backs in 61 ticks)`. `stuck_total` goes up by one and `stuck_now` counts the bot until it is free. Its role's actions wait.
- **The ways out, in order.** `Load1 stuck: turn`: four headings a quarter turn apart, the first back the way it came, 1.5 s each. `stuck: jump`: the same four with a hop each. `stuck: dig`: the block over its head, then east, south, west and north the two blocks it would walk through, each when a bare hand breaks it in 20 s (stone is 7.5 s), and 2 s of walking that way after each. `stuck: asks to be moved from 8 64 8`: it stands, sending what a standing player sends, and `list stuck` names it and the block it stands in (`ok Load1:8;64;8`), so that the tooling can teleport it. Ten seconds on, not moved, it logs in again (`Load1 rejoin 1 after: stuck`): a fresh login sends it the world as it is now. Still held after that, it stands, and tries the whole round again every 30 s without another login.
- **Free.** Three blocks from the spot with no server position for a second: `Load1 free: turn` (or `jump`, `dig`, `rejoin`). A server position three blocks or more from the spot: `free: moved`. A death: `free: respawn`.
- **For a run.** `stuck_now` is how many bots are held at this moment. A run that measures can wait for 0, or teleport the names of `list stuck`.

On the local pair a bot shut in a hollow box of stone by the console (`fill ... stone hollow` around it) was found held after 20 put-backs in 7 s, turned, hopped, broke the lid and the two blocks of the east wall (7.5 s each by hand) and was free 45 s after it was shut in, with 93 server positions in all.

## Standing still

What the game's own player sends at the end of a tick (26.3, `LocalPlayer.sendPosition` and `Minecraft.tick`), which every bot on the ground now sends:

- the end of the tick, every tick;
- its position, when it is more than 0.0002 of a block from the last one sent, or 20 ticks have gone by without one;
- its heading, when it has turned; position and heading in one packet when both;
- the on-ground flag alone, when only that changed;
- its input and its sprinting only when they change, which for a player standing still is never.

So a player standing still sends one position a second and twenty tick ends, and a walking one a position a tick, with its heading only when it turns. A bot standing at its work, in front of something it keeps off or waiting to be moved sends the same. After a server position the bot answers it and sends position and heading in full once, as the game does.

`path=stand` is a bot that only stands: it comes down onto the ground where the server put it and stays. `speed 0` (or `bps` 0 on its `add` line) does the same to a `wander` bot, and `speed off` or another speed sets it walking again. A standing bot keeps its role, and acts on what is in its reach. A `stand` bot does not go to a rally and takes no `altitude`; a wander bot at speed 0 leaves the ground for both and hovers where it is.

Bots that fly (`seam`, `triangle`, a rally, an `altitude`) still send a position every tick: they move every tick, but for the 4 s pauses of `seam` and `triangle`.


How much of a box a bot sees depends on its speed. Measured with the wander code alone, 5,000 names, a 400 x 400 box, 20,000 ticks (1,000 s), starting 100 blocks from a corner, counting names that entered all four quadrants:

| Speed | All four quadrants |
| --- | --- |
| 2 blocks/s | 37% |
| 4 blocks/s | 92.5% |
| 6 blocks/s | 99.6% |
| 8 blocks/s | 99.98% |
| 10 blocks/s | 100% |

At 2 blocks/s a bot flies 2,000 blocks in that time, in legs of 16 to 40 blocks. Raise the speed to cross a large grid.

## Activities

A `wander` bot on the ground can have a role. It keeps its wander path and, at the rate set, does one thing a player does: every action is a packet the game's own client sends, and counts as done only when the server shows its effect. A bot that flies (a rally, an `altitude`) does nothing until it is back on the ground, and what it was doing is dropped. `seam` and `triangle` bots never have a role.

```text
activity blocks=0.25,fluids=0.05,redstone=0.05,mobs=0.15,items=0.10
activity-rate 12
activity-flow 0.1
activity-points redstone 1996,64,-40;2003,64,-40
activity off
```

| Command, flag | Reply | What it does |
| --- | --- | --- |
| `activity role=share[,role=share...]`, `--activity` | `ok` | The share of the bots given each role: `blocks`, `fluids`, `redstone`, `mobs`, `items`. The rest are idle and only wander. Each share is 0 to 1 and they add up to 1 at the most. It applies to the bots there are and the ones added later. |
| `activity off` | `ok` | Every bot is idle again. |
| `activity-rate N`, `--activity-rate` | `ok` | Actions a bot starts in a minute, 0.1 to 600. 12 unless set. |
| `activity-flow S`, `--activity-flow` | `ok` | The share of the fluids a bot pours that it leaves to flow, 0 to 1. 0.1 unless set. Not in the first contract: it is the "configurable share" of the fluids role. |
| `activity-points role x,y,z;x,y,z;...` | `ok points=N` | Block coordinates for a role. `redstone` bots click the ones in their reach. No bot of any role digs, builds or pours within 6 blocks of a point of any role, so a stage named here is not taken apart. `activity-points role off` takes them away. Control socket only. |

**Which bot gets which role.** By its name, the same in every process and every run. A name that ends in a number (`Load17`) is placed by that number: the number times the golden ratio's fraction, 0.618..., keeps its fraction, and the shares are laid end to end from 0 in the order `blocks`, `fluids`, `redstone`, `mobs`, `items`. Bots 1 to N then split by the shares to within 3 bots whatever N is, and so does any other run of numbers, such as the 250 of one generator. A name with no number goes by its hash. The bot logs `Load17 role blocks` when its role changes, and its status line carries `role=`.

**When.** The first action comes a random part of an interval after the role is given. After that a bot starts one every 60 / rate seconds, 30% either way, drawn each time. It acts only from a rest: not while rising, falling, hopping or within two ticks of a server position. While it digs, builds, pours, clicks or lays dust it stands still until that is settled. When nothing is in reach it looks again every half second, and after a whole interval gives the turn up and counts `act_skipped_no_target`. When it has no item for the action it counts `act_skipped_no_item` and waits a whole interval.

**Where.** Only at a block or a mob inside the box in force (the bot's own, or `bounds`) and inside the grid, when there is one. Blocks within 4 blocks of its eyes; mobs within 3.

**Sequence numbers.** Every dig, build, pour and click carries the next sequence number of the connection, from 1. The server acknowledges the highest one it handled each tick (`ClientboundBlockChangedAckPacket`), after it has sent what the block is now. The bot never changes its own copy of the world ahead of the server: it settles an action from the block updates it gets. Once the acknowledgement is in, the effect has 2 s (40 ticks) to show, since a block in another server's chunks is changed there and mirrored back; then the action is `refused`. With no acknowledgement it is refused 5 s after its last packet.

| Role | What the bot does | Counts as `ok` when |
| --- | --- | --- |
| `blocks` | Digs and builds in turn. It digs the top block of a column in reach, never one its own box is over or beside: `START_DESTROY_BLOCK`, then `STOP_DESTROY_BLOCK` as many ticks later as a bare hand takes plus one (dirt 15, grass block 18, leaves 6, a log 60). A block with no hardness, and any block in creative mode, is the start alone. Only whole cubes with no block entity that a hand breaks in 6 s (120 ticks); stone, at 150, is left. It builds with the first hotbar stack that places a whole cube: `USE_ITEM_ON` on the middle of the top face of such a column, the air over it empty. With no such stack the build is skipped and the next turn is a dig. | The block dug is no longer there; the block built on shows a block. |
| `fluids` | With a water or lava bucket in the hotbar: looks at the middle of the top face of a block in reach and at least 2 blocks away, the line of sight all air, and uses the bucket (`USE_ITEM` with that yaw and pitch; the server looks along it). One second (20 ticks) later it looks into the source and uses the empty bucket to take it up. A share of the pours (`activity-flow`) is left; the bot remembers its last 8 and never takes those up. With only an empty bucket it takes up a source in reach that is not one of those: the sea, a river, another bot's. | The block over the one looked at is that fluid; the source taken up is no longer a source. A pour and its taking up are two actions. |
| `redstone` | One of what is there, chosen evenly: a click on a point the operator named that is in reach (the one this bot used longest ago); a click on a lever or a button among the blocks it keeps; laying dust on a whole block beside redstone wire, with redstone from the hotbar; breaking the dust it laid last. It clicks with an empty hand slot, or one whose item neither places a block nor is a bucket, so nothing is built on what it clicks. | The clicked block's state changed (for a block the bot does not keep: the server acknowledged and sent the block again); the dust is wire; the dust is gone. A button that is still down counts as refused. |
| `mobs` | When a hit is due and a mob is within 12 blocks it walks to it in place of its wander step. Within 3 blocks it sends `ATTACK` with the entity id and then `PUNCH`, in that order: the swing resets how hard the next hit lands. Mobs are the entity types that have health, but for players, armor stands and mannequins, from the spawn, move, position and remove packets since the bot got the role. | The server sends a damage event for that entity that names this bot as the cause, within a second. |
| `items` | Takes the next hotbar slot that holds something in hand (`SET_CARRIED_ITEM`) and drops one item (`DROP_ITEM`). It walks to any item entity within 8 blocks that has lain 45 ticks, in place of its wander step. | An item entity appears within 1.6 blocks of the bot inside 1.5 s. Picking up is counted apart, as `act_items_picked`. |

**Redstone bots must stand by their levers.** Nothing leads a bot to a lever: it clicks when its walk passes within four blocks of one. On a mesh of 100 servers 596 wandering redstone bots acted 548 times in 75 minutes (1 Dec 2026). Boxed on the lever stages and put there by their servers (`mesh.py bots --stage-box redstone=levers`, the stages laid at the ground's height), 615 acted 9,410 times in 80 minutes at a quarter of an action a minute (2 Dec 2026). A bot on a lever stores far more than one that wanders: the lever, its dust on both sides of the line and the lamp, about 28 edits an action.

**What a hit is.** When a mob is hurt, a 26.3 server sends everyone who is shown it `ClientboundDamageEventPacket`: the entity, the kind of damage, and who caused it (an entity id plus one, 0 for nobody). It sends `ClientboundHurtAnimationPacket` only to a player who was hurt, about that player, so it never tells of a mob. The bot counts a hit `ok` when the damage event names the mob and the bot itself. A mob hurt in that second by someone else, by a fall or by the sun is not this bot's hit. A mob in the half second after any hit is not hurt again by one no harder, so two bots on one mob cannot both count. The line says what was hit and where: `Load1 act mobs hit entity 1445633 cow dist=2.41 mob=1999,70,-3 me=2001,70,-2 ok`.

**Over a line.** A mob in a neighbour's chunks is shown as a copy, with the same entity id. A hit on a copy is passed to the mob's own server, where the player's ghost strikes it, and the damage event comes back naming the player. On the local pair 96 hits in three minutes went that way (`ghosthit` in the mod's seam meter), 95 took health off the mob, and the bots counted them: one bot had 13 of its 14 hits over the line and counted all 14.

**Mannequins.** The mod shows the players of other servers as mannequins made only of packets. A blow at one calls the arena hub and hurts nobody. The bots used to take them for mobs; they no longer do. A cloud run counted 3 to 6% of its hits (104 of 1,692, 61 of 2,028) while each of its servers showed 104 to 118 such mannequins. That those hits were at mannequins is likely and not shown: the line did not say then what was hit.

**What the mod does with a drop.** On a CrowdyCraft server a plain item a player throws goes to the region's hub and is shown to everyone as a still item entity a step in front of the player; walking over it asks the hub for it. The in-memory CK of a local server has no such hub call and refuses the drop (`Shared drop refused: NotFound no fake for region.drop`), which the bot counts as refused. Locally the role was checked with an item the mod leaves to the game (one with a changed component: `stick[max_stack_size=32]`). On a hub drop the bot counts a pick-up when an item it stands on goes away, since the game's own pick-up packet does not come.

**What a bot keeps.**

- **Inventory.** The 41 slots of the player's inventory, item and count, from the container content, container slot, player inventory and held slot packets. Only the hotbar is used. A stack with changed components is read when they are ones with a simple form (damage, max damage, max stack size, repair cost, unbreakable, glint override); with any other the bot knows that stack and loses the slots after it in the same packet until they are sent again. The stack in the hand after a drop is counted down by the bot: the server does not send it.
- **Blocks.** See "Ground". The roles look at a few hundred blocks around the bot when a turn comes, nothing between turns.
- **Entities.** Only for `mobs` (types with health) and `items` (item entities), at most 512, with type and position. A bot of another role reads no entity packet. The role is known from the moment the bot is added, so the entities a server sends with the join are kept. A role given later (`activity` on bots already in the world) starts with none: entities that were there before are not known until they are sent again.
- **Game mode.** From the login and respawn packets and the game event.

**Ids.** `include/GameIds.hpp` holds the block states (35,723, as runs of flags: in the heightmap, air, replaceable, whole cube, collides, fluid, source, block entity, taller than a block), the blocks (first state, state count, default state, hardness, needs a tool), the items (the block each places), the entity types (has health, size), the data component types and the menus, each in the order the game's registries number them on the wire. It is written by `tools/DumpGameIds.java`, which starts the game's own registries and prints them; the heightmap flag comes from the block tag files in the jar. To write it again for another version:

```bash
S=<a server folder that has started once>
java -cp "$S/versions/26.3/server-26.3.jar:$(find $S/libraries -name '*.jar' | tr '\n' ':')" \
     minecraft/cpp/tools/DumpGameIds.java > minecraft/cpp/include/GameIds.hpp
```

It needs the Java the game runs on (25). `protocol_test unit` fails when the file is for another protocol than `PacketIds.hpp`. The packet layouts were read from the 26.3 server's handlers and codecs, decompiled from the jar Fabric Loom keeps for the mod.

**Limits.**

- A bot of `blocks` never digs down under itself, and neither digs nor builds on a column its box is over. Over hours the ground still becomes holes and stubs.
- Lava left to flow sets fire to things and, where it meets water, makes stone. A bot that cannot be hurt can be walled in ("Ground", "Walled in"). `activity-flow 0`, or a kit with no lava bucket, avoids it.
- A fluids bot whose bucket is empty, with no water or lava near that it did not leave itself, has nothing to do until it walks to some.
- `redstone` does not place redstone blocks. `items` does not open containers. The off hand and the rest of the inventory are not used: an item that is not in the hotbar is not there for the bot.
- An item that appears beside an `items` bot within 1.5 s of its drop counts for that drop, whoever dropped it.
- Digging takes the time of a bare hand whatever is held. With a tool the server is done sooner and the bot waits the rest.
- A dig is timed for feet on the ground. A `blocks` bot on water does not dig.

## Altitude

Without an `altitude` command a `seam`, `triangle` or rallied bot flies at the last server feet Y plus its clearance, as before, and a `wander` bot walks on the ground.

`altitude y` makes every bot fly at feet Y `y`. A bot moves toward that Y by at most 0.4 blocks a tick (8 blocks/s) and then holds it. When the server sends a position, the climb starts again from the server's Y.

`altitude off` goes back to the clearance rule. A bot that is not at its clearance height moves there by at most 0.4 blocks a tick. Once there it follows the clearance rule again, and a new server position is again answered with the whole clearance in one move. A `wander` bot then clears its flying bit and falls to the ground from there.

## Survival

The bot reads three more play packets.

- `SET_HEALTH` with health 0 or less, or `PLAYER_COMBAT_KILL` naming this player, is a death. The player's entity id is the first field of the play login packet. If that packet was too short to hold one, any combat kill counts. The two packets of one death count once.
- On a death the bot logs `Load1 died`, sends `ServerboundClientCommandPacket` with action 0 (perform respawn, serverbound play id 12), and stops sending positions. It keeps sending the client tick end. It asks again every 2 s until the server sends `RESPAWN`, or a health above 0.
- The first position packet after that `RESPAWN` ends the death. The bot accepts the teleport, sends player-loaded and the flying abilities, logs `Load1 respawned`, and flies on.
- A health above 0 with no `RESPAWN` before it (a rejoin that found the player alive) ends the death too, as soon as a position has arrived on that connection.
- A `RESPAWN` with no death before it (a dimension change, or a server re-sending state) logs `Load1 respawn packet, waiting for a position`. The bot stops sending positions until the next position packet, then sends player-loaded and the flying abilities and flies on.
- If no position arrives within 3 s (60 ticks) of a `RESPAWN`, and the bot already had a position on this connection, it logs `Load1 no position after respawn, flying on` and flies on from where it was. This also ends a death.
- A play login packet on a connection that is already in play is answered with player-loaded. It does not pause the bot.

A bot that loses its connection while dead is still dead when it rejoins. It asks to respawn on the new connection. That death is counted once.

## Rejoin

A bot that has been placed at least once logs in again when it loses its connection. Lost means: the socket closed, a socket error, a failed send or receive, a frame that cannot be read, a disconnect packet in login, configuration or play, a rejoin that could not connect, or more than 1 MB the server has not taken.

- The rejoin goes to the host and port of the bot's `add` line, not to the last transfer target. It is a fresh login: handshake state 2, no cookies. (A bot that left by itself joins again at the `rejoin-at` address, and so do its tries after it is turned away there: "Leaving and joining again, and a second window".)
- The bot waits first: 2 s, 4 s, 8 s, 16 s, then 30 s for every later attempt. Each wait is drawn within 25% either way.
- The log line is `Load1 rejoin N after: <reason>`, written when the connection is lost. `N` is the attempt, from 1.
- 120 s (2,400 ticks) of play on one connection, counted from its first position, sets the attempt count back to 0.
- After ten attempts in a row the bot ends with `Load1 closed: <reason> (10 rejoins used)`.
- A bot waiting to rejoin has no socket. `stats` counts it as `connecting`.

**The first connect.** A bot that has never been in the world and loses its connection (refused, closed at login by a server that is still coming up, a disconnect in login or configuration) connects again the same way: the same waits, up to ten times, to the host and port of its `add` line. The line is `Load1 connect retry N after: <reason>`, and `stats` counts these as `connect_retries`, apart from `rejoins`. After the last it ends with `Load1 closed: <reason> (connect retries used: 10)`. `connect-retries N` (`--connect-retries`, 0 to 10) sets how many; with 0 such a bot ends at once, as every bot used to. A disconnect's line carries what the server said, up to 160 characters, in the login state as the JSON it came as and in the configuration and play states as the words of its text component: `login disconnect {"translate":"multiplayer.disconnect.not_whitelisted"}` will not pass by itself, and is tried ten times all the same. On the local pair, 8 bots added one second after a server was started again were all in play 50 s later, after two or three retries each (`connect failed` while nothing listened, then `connection closed` from the server that was not ready).

`stop`, `stop-all`, the maximum runtime, a server that asks for encryption, and a transfer packet that names no usable host end a bot for good.

## Turned away with words: the sign-in line, the world busy, the world full

A CrowdyCraft server (cks-minecraft-mod) signs a player in to Crowded Kingdoms while they log in, and there are three things it says as it turns one away. It says them in a disconnect in the configuration state. Until 2026-12-06 the bot did not read a disconnect's words there: each was a lost connection, tried again 2, 4, 8, 16 and 30 s later and closed after ten tries.

**What the game's own client does.** It shows the words on its disconnect screen, with a button back to the server list, and does nothing more. It does not join again by itself and it is given nothing to send back: the place in CK's line is kept by CK, by player. A player reads the words and joins again by hand. So the most a real player can do is what the words say, and the bot does that and no better.

| The server's words | What the bot did before | What it does now |
| --- | --- | --- |
| `The shared world has a line, and you have a place in it.` ... `Join again in about 2 minutes, when your turn should come.` (CK's sign-in line holds the sign-in for longer than a login can wait) | A connect retry after 2 s, then 4, 8, 16, 30, 30 ... s, each one more sign-in for CK and the same words again. Closed after ten, about three and a half minutes: a line longer than that lost the bot | It stays away for the time the words name and joins again then, up to 5 s later and never sooner. No retry is used and it is not closed. Told again, it waits again. `Join again within 50 minutes to keep your place` (a wait of more than 50 minutes): it comes back after 45 |
| `The shared world is busy.` (CK busy and no place named: an API with no line, or a line that is full) | A connect retry, as above | The same, and counted (`busy_told`) |
| `The shared world is full right now. There is room when other players leave. Join again later.` (the app at its compute ceiling: no hub starts for the player), and `The shared world is full for this server's operator.` (the organization's player limit) | A connect retry, as above: ten joins in three and a half minutes, then closed like a bot that failed | It stops and is counted as told full (`full_told`, `full_stopped`); `list closed` gives `told the shared world is full`. With `full-retry N` it joins again N seconds later instead, for as long as it is told so |

A login the server holds while a short wait in the line passes (18 s at the most) is waited out: the bot has no timeout of its own there, and the game's is 30 s.

**Told in play to join again.** A server that is moving a player to the next server holds what their game sends meanwhile, up to a megabyte and 4,000 packets, and disconnects a game that sends more with `Your game sent more than this server holds for a player it is moving to the next server. Join again to carry on.` (cks-minecraft-mod PR 136). It comes as a disconnect in the play state. A bot that reads it sent that much itself: it is counted (`told_too_much_waiting`), says `Load1 told its game sent more than a server holds for a player it is moving on: joins again`, and joins again after a moment as it does after any lost connection, which is what a player would do. It is a rejoin, not a connect retry and not a failure. A run whose bots carry and do what the recipe gives them reads 0.

**Told at a join that another game of the player's is there.** A server lets one game of a player in at a time. A login that comes while a game of theirs is still in its world ends that game and waits for its record; one that comes while another login of theirs is still under way waits for that. Either wait is fifteen seconds at the most, and then the login is turned away with `Your game from before is still being saved on this server. Join again in a moment.` or `Another game of yours is still joining this server. Join again in a moment.` (cks-minecraft-mod PRs 141 and 144). A bot meets them when it joins again before the server is done with its last connection. Each is counted under its own name (`told_earlier_saving`, `told_still_joining`), said in the bot's journal (`Load1 told a game of its from before is still being saved there: joins again`), and the bot joins again after a moment as after any join that did not get in: a connect retry before it was ever in the world, a rejoin after.

The lines: `Load1 told to wait in the sign-in line (420 ahead): joins again in 40 s, told 1 time(s)`, `Load1 in the world 43 s after it was first told to wait in the sign-in line (told 1 time(s))`, `Load1 told the shared world is full: it stops`, `Load1 told the shared world is full: joins again in 600 s`. A bot that is away has no socket, and `stats` counts it as `connecting`.

The words are read as the mod writes them on its `dev` of 2026-12-06 (`session/LineMessage`, `hubs/WorldFull`). If they change there, the bot reads them as any other disconnect again, which is what it did before: a connect retry. `protocol_test` holds them to the letter.

## Leaving and joining again, and a second window

A player leaves and joins again all the time, and a server has work to do each time: the leaving game's record is saved and let go, and the game that joins waits for that. Until 2026-12-08 a bot never left unless its connection was lost, so a run exercised none of it.

**`rejoin-rate N`** (times a bot a minute, 0.01 to 60; `off`, which it is unless set). A bot in play closes its connection now and then and joins again. It closes as a game that is shut does: the connection goes and nothing is said first. The time to a bot's next leave is half to one and a half times `1 / N` minutes.

- **How long it stays away.** At once, one second or five seconds, a third of the times each. "At once" is in the same tick: the new connection is opened before the server has heard that the old one closed.
- **When it leaves.** A third of the times while it stands with nothing under way. A third within a second of the moment its server hands it on, when the server on the other side is taking it on or has just done so. A CrowdyCraft cluster hands a player on not at the line between two servers but some blocks past it (`margin_blocks`, 8 unless the cluster says otherwise), so the bot reckons that moment itself from the crossing grid: it is handed on when it is that far outside the cell that had it (`handoff-margin N`, 0 to 64, 8 unless set). A third in the tick after it set a block or a fluid down or threw something, so that what it gave the world a moment before must be there once when it is back. A bot that is not handed on within five minutes, or sets nothing down within three, leaves standing, and so does a bot with no grid or with a role that sets nothing down (`mobs`, idle). So the three moments are a third each only where bots cross and act often enough: on the local soak of 2026-12-08, with a wait of 45 s, 8 of 263 leaves were after a crossing and 52 after something set down.
- **Where it joins again.** At the address `rejoin-at host port` names, which is the one players are given: its server sends each player to the server that has them. Without `rejoin-at` (or after `rejoin-at off`) it joins again where it was added. It is a fresh login: handshake state 2, no cookies.
- **Turned away on the way.** A server that is not done with the bot's last game turns it away with words ("Turned away with words"). The bot reads them and joins again as it does after any join that did not get in, and the whole is one rejoin: the times below run from the close to play.
- **What was under way.** An action whose answer had not come when the bot left is counted neither as done nor as refused.
- **A bot that never gets back** ends after its ten tries like any other and is counted as `rejoin_failed`. Its last line says why.

The lines: `Load1 leaves (standing): joins again in 5 s`, `Load1 leaves (after a crossing: c0->c1, 7 tick(s) after its server handed it on): joins again at once`, `Load1 leaves (after it set something down: place 1987 64 -55): joins again in 1 s`, `Load1 in play again 6952 ms after it left (standing, away 5 s), 1949 ms after it began to join, turned away 1 time(s) on the way`, `Load1 never got back after it left (standing): <reason>`.

**`giveup-share S`** (0 to 1; 0 unless set). That share of the bots that leave give their first join up: the bot connects, begins to log in, and closes the connection one to eight ticks later (50 to 400 ms), before it is in the world, as a player who closes the game while it joins. A join through a default server takes about 300 ms on one machine, so joins are given up at every stage: connecting, logging in, configuring, at the server the bot was sent on to. Half a second to two seconds later it joins again, and that join is not given up. A bot that was in the world before its tick came is not counted. The lines: `Load1 gives up its join 152 ms after it began (configuring, at the server it was sent on to): joins again in 900 ms`, and `, gave a join up on the way` at the end of its `in play again` line. Counted as `rejoin_given_up`.

**`leave-at-handing S`** (0 to 1; 0 unless set). At that share of its handings on, a bot that leaves at all (`rejoin-rate`) takes the leave it has coming there and then: within a second of its server handing it on, as a leave "after a crossing", and not at the time it was due. The time of its next leave is drawn afresh once it has left, as after any leave. Without it a leave draws its moment first and a third of them wait for a handing on, up to five minutes; a bot is handed on about once in four minutes, so few are caught (25 of 225 leaves on the local soak of 2026-12-08, with 394 handings on in its twenty minutes). With `leave-at-handing 0.25` a quarter of the handings on are leaves: about a hundred in such a run. Not a bot with a leave already armed, nor one whose second window is open. The line and the counter are those of a leave after a crossing (`rejoin_after_crossing`).

**What a bot carries across a leave.** When a bot leaves (and when a second window ends its game), what the server last said it carries is noted: every item's count, added up over its slots. The first inventory the server sends it when it is back is compared with that.

- **The same** (`carried_same`): nothing differs. No line.
- **Differing only by what it had under way** (`carried_under_way`): the bot left in the tick after it set a block or a fluid down or threw something, or with an action not yet answered, and no item differs by more than one and no more than two items differ. The server took that action or did not, and either is right: a block placed is one block less. The line: `Load1 carries what it carried when it left (after it set something down) but for what it had under way: cobblestone 40 to 39`.
- **Differing otherwise** (`carried_differs`): anything else. A player's things must not change while they are away, so this is what a run looks for. The line has the items and counts: `Load1 carries otherwise than when it left (standing): cobblestone 40 to 64, emerald 16 to 15`. A server that gives its load accounts a kit tops it up as they join (cks-minecraft-mod's `loadAccounts.kit`): every kit item a bot had used is back at its full count, and that is no fault. `carried-ignore item,item,...` leaves those items out of the comparison (`carried-ignore off`: none); without it nearly every leave differs (the check of 2026-12-08: 34 of 51, all in kit items). A thing no kit gives cannot differ honestly.
- **Not compared** (`carried_unread`): one of the two inventories held a stack this client cannot read to its end, so the slots after it are not known.

**A bucket is one thing, full or empty.** Water buckets, lava buckets and empty buckets are added up as one count before the two inventories are compared, so a bucket poured or filled is no difference, whenever the bot left. A line names it `bucket (full or empty)`. Where `carried-ignore` names a full bucket (a kit's), every bucket is left out: the kit's bucket, poured, is an empty one in the kit's slot, and the server makes that slot a full one again as the bot joins, so its count differs as honestly as the full ones' does. Until 2026-12-09 the empty bucket was an item of its own and was not left out with the kit's: the fifth soak's one line that differed, `Load52 carries otherwise than when it left (standing): bucket 1 to 0`, was that (the bot left holding the bucket it had emptied a moment before, and the join's kit made it a water bucket). A bucket lost is still a difference wherever no kit gives buckets.

It compares counts by item, not slots, damage or enchantments. A packet the server had sent and the bot had not read when it left is not in what was noted: a pick-up in the last twentieth of a second can show as a difference of that item.

**`second-rate N`** (the same range; `off` unless set). A bot in play opens a second connection of its own account, as a player with two windows does. The second window joins at the `rejoin-at` address, stands, does nothing, and is closed two to four seconds after it is in the world, or as soon as it is turned away. It is no bot of the fleet's: `stats` and `list` do not count it among the bots, and its lines carry the name with `#2` (`Load1#2 ...`).

What a CrowdyCraft server does with it is the game's own rule: the newer login wins. The game that was there is ended with `You logged in from another location` (it comes as the key `multiplayer.disconnect.duplicate_login`), its record is saved, and the second is let in; when that takes longer than fifteen seconds the second is turned away with the words of "Told at a join that another game of the player's is there". The bot counts whichever happens:

- The second window: in the world (`second_played`), turned away (`second_told_earlier_saving`, `second_told_still_joining`, `second_told_other`), lost with nothing said or given up after 60 s (`second_lost`), ended while it was in the world (`second_ended`).
- The first game: ended while the window was open (`second_first_ended`), or played on throughout (`second_first_played_on`). A first game that was ended does not join again while its window is open, since that would put its own window out. It joins again one second after the window closed, at the `rejoin-at` address, and is counted when it is back in play (`second_first_back`) or when it never gets back (`second_first_failed`).
- **Both in the world at once** (`second_both_played`): the window got into the world and the first game was never ended. That is a fault of the server's, and it is counted apart so that it is seen.
- **Neither in the world** (`second_neither_played`): the first game was ended for the window and the window was then turned away or lost. The server ended a game and let none in: the other fault, counted apart too. The first game still joins again a second after the window is gone.

The lines: `Load1 opens a second window`, `Load1#2 in the world: closes in 2.6 s`, `Load1#2 turned away: config disconnect <words>`, `Load1 ended while its second window was open: play disconnect multiplayer.disconnect.duplicate_login`, `Load1 goes back to its first window: joins again in 1 s`, `Load1 in play again 1000 ms after its second window closed`, `Load1 played on: its second window did not get into the world`, `Load1 played on while its second window was in the world: two games of one account at once`, `Load1 was ended for its second window, and the window never got into the world: neither played`.

A bot does not leave while it has a second window, and opens no window while a leave waits for its moment.

## Told in play: a record that is not saved

Since 2026-12-07 (cks-minecraft-mod PR 122) a CrowdyCraft server lets a player whose record Crowded Kingdoms does not have as it is now give nothing to the world and take nothing from it, until a save is taken. A record is not saved when it is too big (over 1,024 KB, which only written text reaches), when a save of something the player gave has waited more than five seconds for CK, or when the player has had no session to save through for five seconds. By default the server also refuses a take that would make a record too big: the thing is left lying and its player stays saved. It tells the player why in words, in chat or above the hotbar. Both are the system chat packet, which the bot did not read until 2026-12-07.

**What the game's own client does.** It shows the words. What the player then does is theirs: the way out of a record that is too big is to throw things down. The bot does nothing more than before. It counts what it was told, so that an action the server stopped for this can be told from one that failed.

| The server's words | When | What the bot counts |
| --- | --- | --- |
| `You carry too much to save: 1,184 KB, and the limit is 1,024 KB.` ... (chat) | The record is found too big, and every five minutes while it is | `told_too_big`. The line `Load1 told it carries too much to save: 1,184 KB, and the limit is 1,024 KB` |
| `You carry too much. Throw things down first.` (above the hotbar; `Get off, or throw things down first.` for a player who rides) | Something the player did was stopped because the record is too big, or a swap that would make it so was not made. Every two seconds at the most | `told_too_much`. `Load1 told it carries too much, so nothing moved` |
| `Your things could not be saved just now, so nothing moved. Try again in a moment.` (above the hotbar) | Something was stopped because a save was not taken for another reason, or must wait a moment for one: every two seconds at the most. Also a plain stack the player threw that is put back in the hand because the save it waits for was not taken: each time | `told_unsaved`. `Load1 told its things could not be saved just now, so nothing moved` |
| `You carry too much to pick that up. Throw things down first.` (above the hotbar) | A thing on the ground was left lying because the record would be too big with it. The player is saved and is stopped in nothing else. Every two seconds at the most | `told_take_refused`. `Load1 told it carries too much to pick that up` |
| `Your things are saved again.` (chat) | A save is taken after the record was too big | `told_saved_again`. `Load1 told its things are saved again` |
| `You are still crossing to this server, so nothing moved. Try again in a moment.` (above the hotbar) | A server has taken the player on and has not yet claimed them in CK (half a second or so after a crossing by the game's own transfer or the relay); what their game does in that time waits, and is stopped if the claim takes longer (cks-minecraft-mod PR 135) | `told_still_crossing`. `Load1 told it is still crossing to this server, so nothing moved`. It counts as a stop for `act_refused_told` |
| `CrowdyCraft: load accounts build only near the ground, inside the cluster.` (above the hotbar) | The server's build box for load accounts (`loadAccounts.buildBox`) refused a block, a bucket or a dig: too far above or below the ground, or outside the cluster's ranges. No player is told this: it is a load test's own rule | `told_outside_box`. `Load1 told load accounts build only near the ground, inside the cluster, so nothing moved`. It counts as a stop for `act_refused_told` |
| Any other words that say `..., so nothing moved.` | A stop the client has not been taught: a new line of the mod's | `told_stop_unknown`. `Load1 told something was stopped, in words this client does not know: ` and the first 80 characters. It counts as a stop for `act_refused_told`. Teach the client the line (`readToldInPlay`) and give it its own count |

An action that settles `refused` when the server said one of its stops (`told_too_much`, `told_unsaved`, `told_still_crossing`, `told_outside_box`, or one in words the client does not know) while it was under way, or up to two seconds before it began, is counted in `act_refused_told` as well. It is still in `act_<role>_refused`: `sent` is `ok` plus `refused` plus the ones under way, as before. So `act_<role>_refused` less `act_refused_told` is what the server refused without saying this.

What each role meets while its bot's record is not saved, by the mod's own table (`docs/items-across-a-line.md`, "What is stopped, what is held and what goes on"):

| Role | What the server does | What the bot counts |
| --- | --- | --- |
| `blocks` | A dig goes on. A block is not set: the click is handled as if the hand were empty | The dig `ok`; the build `refused` and `act_refused_told` |
| `fluids` | A bucket is neither emptied nor filled | `refused` and `act_refused_told` |
| `redstone` | A click on a lever or a button goes on, as a bare hand's does; with something in the hand the server still says that nothing moved. Dust is not laid. Breaking dust is a dig and goes on | The click `ok` (and `told_unsaved` or `told_too_much` when the hand held something); laying dust `refused` and `act_refused_told`; breaking it `ok` |
| `mobs` | A hit goes on | `ok` |
| `items` | A throw goes on, and the thing lies where it falls, held until a save is taken: nobody picks it up. A plain stack, which the mod saves first and then gives to the region's hub, is put back in the hand when that save is not taken. The bot itself picks nothing up | The drop `ok`, or `refused` and `act_refused_told` when the stack was put back. A thing it stands on stays, and the bot leaves it, as it does one it has no room for |

A bot whose record is saved and near the limit meets two things: a pick-up left lying, with `told_take_refused`; and, right after it gave something, an action that waits a second for its record to be captured, with `told_unsaved`.

Played on a local pair with the in-memory CK on 2026-12-07, the mod at `d7dbf23e`, bots made heavy by the server's script (`papers`). A `blocks` bot given 1,300 KB of papers: told once that its record is too big (`1,318 KB, and the limit is 1,024 KB`), then its next ten builds `refused`, all ten in `act_refused_told`, with `told_too_much` 11; its digs went on; the server's own count of what its gate stopped was 10. An `items` bot given 800 KB with two papers of 150 KB laid at its feet: `told_take_refused` 2, the papers left lying, its drops `ok`. Three bots on a server whose saves were made to time out for a while: `told_unsaved` 11 and 25 actions `refused` (21 drops, 4 builds), 7 of them in `act_refused_told`. The others were settled before the server spoke: a save that times out is answered ten seconds after the drop it holds, long after the bot has given the drop up, and two of the bots were sent away by the server meanwhile and lost what was under way. The server's own count of what its gate stopped there was 4: it does not count a thrown stack that is put back.

**Whether a bot meets any of it.** A bot carries its kit, nine stacks at the most, and what it picks up from other bots: a record of about 2 KB of the 1,024. No role writes a book. So no bot reaches a record that is too big, and none is refused a take, unless the operator makes one heavy (the mod's script step `papers <name> <count> <KB each> random` does). A save that waits too long for CK reaches every bot that gives: one that set a block, poured, laid dust or dropped. On a mesh the three counts of what was stopped should read 0 while CK answers, and what they read when it does not is how many bots a slow CK stopped.

The words are read as the mod writes them on its `dev` of 2026-12-07 (`cluster/UnsavedRecord`). If they change there, the bot counts none of it, which is what it did before. `protocol_test` holds them to the letter.

## Crossing counter

`--grid originX,originZ,cellBlocks,cols,rows` (or the `grid` command) describes the mesh as square cells, one per server. Cell (0, 0) starts at the origin. A position is in column `floor((x - originX) / cellBlocks)` and row `floor((z - originZ) / cellBlocks)`. The cell number is `row * cols + col`. A position outside the grid has no cell.

Each bot remembers the last cell it was in on its current TCP connection. Every position the server sends and every position the bot reports is checked. When the cell is not the remembered one, that is one crossing: the process total and the bot's own count go up. The log line is `Load1 crossed c12->c13`, at most once per bot per 2 s (40 ticks). The counts are not limited that way.

- A new connection (a followed transfer, a rejoin) forgets the cell. The first position on it is not a crossing.
- A position outside the grid changes nothing. A bot that leaves the grid from cell 12 and comes back in cell 13 has crossed once, when it came back.
- A server teleport into another cell on the same connection, such as a respawn, is a crossing.
- A new `grid` command makes every bot forget its cell.

## Lines

Every bot line goes through one writer thread, so a slow disk or pipe cannot hold a worker. A worker only appends the line to a queue in memory.

- Without `--journal` the lines go to stdout, and to the bot's own log when it has one. The writer runs every 100 ms.
- With `--journal PATH` the lines go to `PATH` (appended), and to the bot's own log when it has one. Nothing goes to stdout. The writer runs every 500 ms and flushes once per run.
- A bot's own log is the `log` field of `add`, or `--log`. An empty path, `-` and `/dev/null` open no file.
- The queue holds at most 16 MB. Past that, lines are dropped and stderr gets `ck-mc-load: log queue was full, N lines dropped`.
- At a normal exit the queue is written out. A killed process loses what was queued, at most one writer interval.

These are the lines to count.

| Line | Meaning |
| --- | --- |
| `Load1 box 0.0000 0.0000 400.0000 400.0000` / `Load1 box off` | Printed on the bot's first tick: the wander box in force then (minX minZ maxX maxZ). |
| `Load1 connecting to 127.0.0.1:25599` | TCP connect started. Printed again for a followed transfer and for a rejoin. |
| `Load1 login packet, waiting for a position` | Configuration finished, play started, no position yet. |
| `Load1 at 1990.5000 74.0000 -55.0000` | The server's position packet. x y z are feet, four decimals. This is the line whose x changes side on a crossing the server confirms with a position packet. |
| `Load1 phase=play placed=1 x=... y=... z=... walkY=... dir=east ... transfers=N rejoins=N deaths=N crossings=N path=seam` | Still in play. Printed once when the bot is first placed on a connection, then every 30 s (600 ticks). Each bot has its own offset into those 600 ticks, taken from its name, so the bots do not all print in the same tick. `y` is the fly height, or the feet of a bot on the ground. The four counts are this bot's own. A `wander` bot's line has `heading=<yaw> ground` or `heading=<yaw> flying`, and `role=<role>`, after `walkY`. |
| `Load1 heading yaw=168.691513` | A wander bot with no box started a new leg. |
| `Load1 wander x=... z=... yaw=... y=... standing` | Every 2 s for a wander bot that is not rallied. See "Wander". |
| `Load1 wander unstick` | A bot on the ground has been within 2 blocks for 10 s. It hops and takes a new heading. |
| `Load1 keeps off lava at 1870 28` | The bot did not take a step: what was there (`lava`, `fire`, `magma`, `cactus`, `berry`, `powder_snow`, `drop`, `water`) and the column the step ended in. At most one such line per bot in 5 s; `stats` counts every time. |
| `Load1 hurt, steps away` / `Load1 hurt, steps back` | The world hurt the bot: it walks away from what it sees, or back the way it came. |
| `Load1 boxed in by drops, takes one of 6` | A minute on a top with drops all round: the bot goes down one of ten blocks or less. |
| `Load1 stuck at 8 64 8 (20 put-backs in 61 ticks)` | The server keeps putting the bot back at that block. |
| `Load1 stuck: turn` / `stuck: jump` / `stuck: dig` / `stuck: rejoin` | The way out it is trying now. `rejoin`: it has logged in again and walks. |
| `Load1 stuck: asks to be moved from 8 64 8` | Nothing worked. It stands, and `list stuck` names it. Written again each time it comes back to standing. |
| `Load1 free: dig` | No longer held, and how: `turn`, `jump`, `dig`, `rejoin`, `moved` (a server position elsewhere), `respawn`, `ended`. |
| `Load1 role blocks` | The bot's role changed. |
| `Load1 act blocks dig 1990 63 -55 ok` | One action settled: the role, what it was (`dig`, `place`, `pour`, `scoop`, `toggle`, `dust`, `undust`, `hit`, `drop`), the block it shows at (for a mob `hit entity N cow dist=2.41 mob=x,y,z me=x,y,z`: its kind, how far from the bot's eyes, and the blocks the mob and the bot stood in; nothing for a drop), and `ok` or `refused`. At 12 actions a minute, 250 bots write 50 of these a second when all have a role. |
| `Load1 act escape dig 1928 73 35 ok` | A walled-in or held bot broke a block to get out. |
| `Load1 east pause start` / `Load1 east pause done east_pauses=1` | Reached the east end of `seam` or a triangle point labeled east. Same shape for `west` and `north`. A pause by itself is not a crossing. |
| `Load1 blocked at x=1990.5000` | Server x has not moved toward the target. The bot is about to change Z lane. |
| `Load1 transferred to 127.0.0.1:25600` | The server could not keep the connection and named the next one. The bot joins it and keeps playing. |
| `Load1 reconfigured on the same connection` | The server sent the bot back to configuration. |
| `Load1 rejoin 1 after: connection closed` | The connection was lost. The bot will log in again after the wait for attempt 1. |
| `Load1 connect retry 1 after: connect failed` | The same for a bot that has not been in the world yet. |
| `Load1 told to wait in the sign-in line (420 ahead): joins again in 40 s, told 1 time(s)` | The server turned the bot away with a place in CK's sign-in line. It stays away that long. See "Turned away with words". |
| `Load1 in the world 43 s after it was first told to wait in the sign-in line (told 1 time(s))` | It is in, and how long that took. |
| `Load1 told the shared world is full: it stops` | The app is at its compute ceiling. The bot ends, counted as told and not as failed. With `full-retry` the line ends `joins again in N s`. |
| `Load1 told it carries too much to save: 1,184 KB, and the limit is 1,024 KB` | The server found the bot's record too big to save. See "Told in play". |
| `Load1 told it carries too much, so nothing moved` / `Load1 told its things could not be saved just now, so nothing moved` | The server stopped something the bot did because its record is not saved. |
| `Load1 told it carries too much to pick that up` | The server left a thing lying because the bot's record would be too big with it. |
| `Load1 told its things are saved again` | A save was taken after the record was too big. |
| `Load1 died` / `Load1 respawned` | A death, and the position that ended it. |
| `Load1 respawn packet, waiting for a position` | A `RESPAWN` that was not a death. |
| `Load1 no position after respawn, flying on` | 3 s passed after a `RESPAWN` with no position. |
| `Load1 crossed c12->c13` | The bot's grid cell changed on one connection. |
| `Load1 max runtime (~180s)` | `--max-seconds` ran out. The bot stops. There is no `closed:` line. |
| `Load1 leaves (...): joins again ...`, `Load1 in play again N ms after it left (...)`, `Load1 never got back after it left (...): <reason>`, `Load1 opens a second window`, `Load1#2 ...` | "Leaving and joining again, and a second window". |
| `Load1 closed: ...` | The bot ended and will not retry. Reasons include `encryption requested`, and what lost the connection last (`connect 127.0.0.1`, `connect failed`, `resolve host`, `login disconnect ...`, `config disconnect`, `connection closed`, `socket error`) followed by `(connect retries used: 10)` or `(10 rejoins used)`. |

A bot ended by `stop` or `stop-all` prints no line. `list closed` shows it as `Load1:stopped`.

A relay crossing often does not print a new `at` line, because the server does not send another position packet on the original connection. The server log is the other record: `Load1 crossed into east's chunks and was handed on`. With a grid set, `crossed` is the client's record of it. A followed transfer does print `transferred to`, and the next `phase=play` line is on the new connection.

## Server requirements

The dedicated server has to be offline-mode. Whitelist the offline UUID above, not just the name. `allow-flight=true`. For a local mesh leave `server-ip=127.0.0.1`. The mod refuses offline mode when the listen address is not this machine, so do not bind `0.0.0.0` and do not put the client on a Docker bridge in front of that server.

A bot that joins the wrong side of a cluster for its saved position gets a transfer at login (`belongs on east; sending them there`). The bot follows that transfer and plays on the server that owns the spot.

Give servers by IP address. A host name is resolved on the worker thread, and the worker's other bots wait while it resolves.

## Build

C++20, OpenSSL (libcrypto, for the offline UUID's MD5), zlib, pthreads.

Linux:

```bash
cmake -S minecraft/cpp -B minecraft/cpp/build
cmake --build minecraft/cpp/build
minecraft/cpp/build/protocol_test
python3 minecraft/cpp/tests/control_smoke.py
```

macOS, Homebrew OpenSSL:

```bash
cmake -S minecraft/cpp -B minecraft/cpp/build \
  -DOPENSSL_ROOT_DIR="$(brew --prefix openssl@3)"
cmake --build minecraft/cpp/build
minecraft/cpp/build/protocol_test
python3 minecraft/cpp/tests/control_smoke.py
```

With no `CMAKE_BUILD_TYPE` the build is `RelWithDebInfo` (optimized, with symbols). Before, it had no optimization flag at all, and a worker's tick took about five times as long. Pass `-DCMAKE_BUILD_TYPE=Debug` for an unoptimized build.

Do not compile the Linux epoll path on a Mac. It will not build.

Packet ids are already in `include/PacketIds.hpp` for protocol 777 (Minecraft 26.3). Do not regenerate them unless `minecraft_version` in the mod is no longer 26.3. The generator, if you ever need it, is `dump_packet_ids.py` against that version's deobfuscated common jar.

## Tests

Both have to pass before any bot touches a mesh. Neither needs a Minecraft server. `ctest` runs both.

`protocol_test` prints `protocol_test: ok`. It takes about three minutes. With one argument it runs one section: `unit`, `basics`, `ground`, `activity`, `hazards`, `survival`, `rejoin`, `leave`, `told`, `closed` or `mass`.

| Section | What it checks |
| --- | --- |
| `unit` | Several control lines in one buffer and their replies in order. The `stats` reply. Wander: 64 names stepped 20,000 ticks at 10 blocks/s in a 400 x 400 box never leave it and enter all four quadrants; turns of 30 to 90 degrees; holds of 160 to 400 ticks; a bot outside flies straight in; the same name repeats its path. LoadWalker's wander for `Load1` against values from Java. The heightmap's packing, a chunk body, the fall and the 0.4 rise. A wander bot given a flat chunk lands on it with the flying bit clear. The game ids: flags of stone, grass, snow, a fence, a water source; what a hand digs in how many ticks; which items place a cube; which entities are mobs. The `activity` spec and the split of 20, 250 and 3,000 bots by it. The bytes of each action's packet. Item stacks, with and without components. The chunk reader: which sections are kept, blocks read back, a column that follows blocks set and dug, a palette that grows from 4 bits to state ids, another dimension, bodies cut short. The altitude ramp. The rejoin schedule. Grid cells with negative coordinates. The respawn packet's bytes. The status line's 600-tick cadence. |
| `basics` | The offline UUID, framing, one `seam` bot's packets (flying bit, airborne move, forward and sprint input, arm swing), its own log file, and that ten wander bots in one process stand (no flying bit, `onGround` set) and stay under one Java walker's 512 MB heap. |
| `ground` | Against a scripted server: a wander bot in a pit three blocks deep climbs out and walks on for 13 s inside its box; its feet are never below a column its body is over; it rises at most 0.4 a tick and only while standing still; it never hops when nothing is in its way; it answers the server's flying abilities with its own. A second bot under a roof (heightmap 80, server Y 64, every rise refused) rises a second time and then walks on at the server's Y. A third, put back from a step on level ground, goes over a block higher and does not say it stands meanwhile; stood a block under its heightmap by the server, it stays there. |
| `activity` | Each role against a scripted server on a flat world with blocks, with the role given after the bot stands. `blocks`: a dig starts with sequence 1 and stops no sooner than 15 ticks later on the same block, the bot standing still; the build is on the middle of a top face with the next sequence; neither is under the bot or outside its box; a dig the server answers with the block as it was counts refused; with no block left the build is skipped and counted; under an `altitude` nothing is done. `fluids`: the bucket is taken in hand, the look meets the middle of a block's top two blocks off at least, the water is taken up 20 ticks later by a look into it, a pour left to flow is never taken up, another's water is. `redstone`: a lever is clicked with an empty hand; a click that changes nothing counts refused; the operator's point is clicked; dust is laid beside a wire and taken up. `mobs`: the cow is hit, not the player, the item, the armor stand or the mannequin that is nearer; `ATTACK` comes before `PUNCH`; a damage event that names the cow and this bot counts ok; a hit with no hurt counts refused, and so does one in whose second the cow is hurt by someone else, by nobody, or another cow by this bot, or a hurt animation comes; a cow that walked off in stepped moves is left alone and one that comes back is hit. `items`: the hand goes to the next full slot, one item is dropped, the bot walks to it and the pick-up is counted; a drop with nothing appearing counts refused. Told in play: a dig the server refuses with no words counts refused and not as told; the chat line that the record is too big is counted and stops nothing; a build the server does not make, with the words above the hotbar, counts refused and in `act_refused_told`; each of the five kinds of words is counted once, and a player's chat is none of them. |
| `hazards` | The look at the ground, with no socket: each harmful block is seen in its column and not in the next; the step beside it is refused from two columns off, straight and across a corner, and so is every step nearer; steps along it, away from it and out of it are taken; lava three blocks down counts and four does not; a drop of six is refused, of three is not, and a walker in the air is not asked; water three deep is waded into near a bank and not 14 blocks from one; a look is kept until a block changes. Then scripted servers. A bot whose cow comes in one write with its join hits it, five bots running (the 400-bot flake). A bot at 4 blocks/s for 12 s in a box with lava, fire, a cactus, magma, berries, powder snow and a pit never has its box over any and never goes down the pit, and with `hazards off` does within 30 s. A damage event that names nobody, and less health with no event, turn the bot back along its path to within half a block of where it was; a mob's blow does not. A bot walled in under a lid is put back at every move into a block: it is found held, turns, hops, digs out through the lid and the east wall and says `free: dig`. A bot put back at every move on open ground goes through the same, asks to be moved, is named by `list stuck`, sends 6 positions or fewer in 4 s of waiting, logs in again, and is freed by a teleport. A bot on a top six blocks up comes down after a minute and not before; on one 16 up it stays. A `stand` bot placed two blocks up comes down and then sends, in 4 s, 3 to 5 positions, 70 to 90 tick ends and nothing else; a wander bot does the same at `speed 0` and walks again after. A bot whose first two connections are closed is in the world on the third, no sooner than 1.4 s and 2.9 s later, with two connect retries and no rejoin counted; with `connect-retries 0` it ends. |
| `survival` | Against a scripted server: `altitude` climbs 0.4 a tick inside the bot's box; a kill of another player is ignored; health 0 brings one respawn request with action 0 and no moves; the respawn position brings player-loaded, the flying abilities and `respawned`; a bot outside its box flies back; a `RESPAWN` with no death waits for a position; with no position the bot flies on after 3 s; the crossing counter and its line. |
| `rejoin` | A transfer uses handshake state 3 and keeps a cookie. After the transfer target drops the socket, the bot comes back to the first server no sooner than 1.4 s later, with state 2 and no cookie. A play disconnect is a second rejoin. |
| `leave` | Against two scripted servers, one the bot is added to and one `rejoin-at` names. With `rejoin-rate` a bot closes its connection by itself, joins again at the second with handshake state 2 and no cookie, is turned away there once with the words for a game still being saved, joins again and is counted as one rejoin with its two times; with the rate off it stays; one that the server then asks for encryption never gets back and is counted as failed. With `second-rate`: a second window turned away and the first game playing on; a window let in while the first is never ended, counted as both in the world at once; a window let in and the first ended with the game's own words, which does not join again until the window has closed and is then counted as back; the first ended and the window then turned away, counted as neither played. With `giveup-share 1`: the first join after a leave is closed by the bot within moments of its hello, the next one plays, and what it carried is counted as the same; a bot that comes back to one emerald less and more cobblestone is counted as differing, with the numbers in its line. The window is not one of the fleet's bots in `stats`. (The draw of the moment and the time away, the interval, the moment a server hands a bot on, the counts of how long a join took, the rule for what was carried and the control lines are in `unit`.) |
| `told` | A scripted server that turns a bot away in the configuration state: told to wait in the sign-in line twice and then let in, with no retry used and never sooner than told; told the world is full, stopped and not back; `full-retry`; told busy. (The words themselves are in `unit`: the sign-in line's, the full world's, and what a server says in play of a record that is not saved.) |
| `closed` | 300 bots at a closed port, with no connect retry allowed, all end as closed with a reason, and a capped `list` ends with `...`. |
| `mass` | 400 bots on two workers, each sent 25 chunks with blocks, an inventory, six cows and six items, every role in use at 600 actions a minute: all placed, every role acts, every one of the mobs bots (about 80) has hit a cow, and the longest tick pass is under 50 ms (3 ms here). Then 400 wander bots with no role, the same limit. `rally` picks the first ten in play. `list` is in add order. |

On Linux the memory line reads `VmRSS` from `/proc/self/status`. On macOS it is the resident size from the Mach task info.

`tests/control_smoke.py [path/to/ck-mc-load]` starts the binary with `--control`, `--threads 2` and `--journal`, opens three control connections, sets one connect retry, sends 500 `add` lines in one write at a closed local port, and checks every reply, that `stats` on another connection always answers within 100 ms, that every bot tried once more before it closed, the names of the `stats` keys, `list closed`, fifteen commands in one write, the journal, an empty stdout, and that `quit` exits with code 0. It prints `control_smoke: ok`.

**The 400-bot test that failed now and then** (`400 active bots: no mobs action in 5 s`). A bot learned its role at its first tick. A server sends the mobs around a player in the same burst as the join, and on loopback that burst is in the bot's socket 1 to 5 ms after the connect, long before a tick that comes every 50 ms: the bot, still without a role, dropped them. Counted in a Linux container with a counter in a copy of the code: of 400 bots, 18 to 44 had a role when their entities came, 5 once with two CPUs, so 2 to 9 of the 80 mobs bots knew of a cow, and the test passed whenever that was not 0. The bots are added twenty every 20 ms against that 50 ms tick, so which of them fall just before a tick is set by how long a sleep overshoots and how fast the machine is. That is how one runner could fail five times running while another passed; what tied it to the commit id was not found. The role is now known when the bot is made, the `hazards` section sends a cow in one write with the join five times running, and `mass` requires every mobs bot to have hit one.

The scripted server in `protocol_test` waits up to 30 s for a bot's packet. On a busy Mac, loopback data has been seen to sit unacknowledged in the sender's queue for more than 5 s while the receiving bot had nothing to read. The test as it was before failed about one run in eight that way, and a probe with plain blocking sockets and none of this code showed stalls of up to 1.6 s. The waits are long so that such a stall delays a run instead of failing it.

## One bot

```bash
minecraft/cpp/build/ck-mc-load \
  --name Load1 --host 127.0.0.1 --port 25599 \
  --path seam --clearance 8 --max-seconds 180
```

The process exits when that bot ends.

| Flag | Default | Meaning |
| --- | --- | --- |
| `--name` | `Load1` | Offline username. |
| `--host`, `--port` | `127.0.0.1:25565` | Game server. The control socket is not this port. |
| `--path` | `seam` | `seam`, `triangle`, `wander`, or `stand`. |
| `--waypoints` | empty | `triangle`: `x,y,z,side;...`. `wander`: this bot's box, `minX,minZ,maxX,maxZ`; with none, and no `bounds`, LoadWalker's headings. |
| `--bps` | `2` | Wander speed, blocks per second. 0: the bot stands. |
| `--clearance` | `8` | Blocks above the last server feet Y, for a bot that flies. |
| `--max-seconds` | `180` | Then the bot stops. |
| `--log` | off | This bot's own copy of its lines. |
| `--threads` | `1` | Worker threads. Bots are handed out round-robin. |
| `--control host:port` | off | Many bots, see below. |
| `--journal PATH` | off | Every bot's lines go to `PATH` and not to stdout. |
| `--bounds minX,minZ,maxX,maxZ` | off | The process wander box. |
| `--grid originX,originZ,cellBlocks,cols,rows` | off | The grid for the crossing counter. `cellBlocks` above 0, `cols` and `rows` 1 to 10000. |
| `--activity role=share[,...]` | off | Roles for wander bots on the ground. See "Activities". |
| `--activity-rate N` | `12` | Actions a bot starts in a minute. |
| `--activity-flow S` | `0.1` | The share of poured fluids left to flow. |
| `--connect-retries N` | `10` | How many times a bot that has never been in the world connects again, 0 to 10. See "Rejoin". |
| `--hazards on\|off` | `on` | Whether a walking bot keeps off lava, fire, long drops and the rest. See "Hazards". |
| `--rise N\|off` | `off` | With hazards on, how many blocks up a walking bot goes in one step, 1 to 64. See "Hazards", "A rise". |

`--journal`, `--bounds`, `--grid`, `--connect-retries`, `--hazards`, `--rise` and the `--activity` flags work with one bot and with `--control`. A flag that cannot be read prints the reason to stderr and exits with code 2.

At start the process raises its open-file limit to the hard limit. Each bot is one descriptor.

## Many bots, one process

```bash
minecraft/cpp/build/ck-mc-load --control 127.0.0.1:9119 --threads 4 \
  --journal /var/tmp/ck-mc-load.journal --grid -5120,-5120,1024,10,10
```

The process listens on that IPv4 address and prints `ck-mc-load: control on 127.0.0.1:9119` to stderr.

- One thread accepts control connections and does nothing else. The listen backlog is 64.
- Each connection has its own thread. Up to 64 connections can be open at once. One more gets `err too many control connections` and is closed.
- A command is one line, fields separated by spaces or tabs, ended by `\n` or `\r\n`. A line is at most 64 KB.
- One write may hold many lines. Each command gets one reply line, in order: `ok`, `ok ...` or `err ...`. An empty line gets no reply.
- No command waits for a worker. `add` and the settings are put in the workers' inboxes and answered at once. `stats` and `list` read values the workers publish. The control threads take no lock a worker holds during socket I/O or logging.
- A client that stops reading its replies for 5 s is disconnected.

```text
add Load1 127.0.0.1 25599 wander 4 8 3600 - /dev/null
stats
list closed
bounds -5120 -5120 5120 5120
altitude 200
activity blocks=0.25,mobs=0.15
speed 6
rally 0 0 48 100
unrally
stop Load1
stop-all
quit
```

| Command | Reply | What it does |
| --- | --- | --- |
| `add name host port path bps clearance maxSeconds waypoints log` | `ok` | Adds a bot. Exactly nine fields. `waypoints` is `-` when there are none. `log` is a path, `-` or `/dev/null`; no spaces. `port` is 1 to 65535. |
| `stop name` | `ok` | Ends every bot with that name. |
| `stop-all` | `ok` | Ends every bot. |
| `quit` | `ok` | The process exits with code 0. Lines after `quit` in the same write are not run. |
| `stats` | `ok total=N ...` | Counts, see below. |
| `list phase` | `ok name1,name2,...` | Names of the bots in that phase, in the order they were added. |
| `bounds minX minZ maxX maxZ` | `ok` | The process wander box, for every bot now and later. A bot's own box still wins for that bot. `bounds off` removes it. |
| `rally x z radius [count]` | `ok rallied=N` | The first `count` bots in play, in add order (all when `count` is left out), fly to (x, z). `N` is how many were picked. |
| `unrally` | `ok` | Every rallied bot goes back to the box it had. |
| `speed bps` | `ok` | Wander speed for every bot now and later, 0.05 to 100, or 0: the wander bots stand ("Standing still"). `speed off` gives each bot its own `bps` back. |
| `connect-retries N` | `ok` | How many times a bot that has never been in the world connects again, 0 to 10, for every bot now and later. 10 unless set. |
| `full-retry N` or `full-retry off` | `ok` | A bot told the shared world is full joins again N seconds later (30 to 3600), for every bot now and later. `off`, which it is unless set: such a bot stops and is counted as told full. |
| `hazards on` / `hazards off` | `ok` | Whether walking bots keep off what a player would. On unless set. |
| `rise N` / `rise off` | `ok` | With hazards on, how many blocks up a walking bot goes in one step, 1 to 64, for every bot now and later. Off (any height) unless set. |
| `altitude y` | `ok` | Every bot now and later flies at feet Y `y`, -2048 to 100000. `altitude off` goes back to the clearance rule. |
| `grid originX originZ cellBlocks cols rows` | `ok` | Sets the crossing grid. `grid off` removes it. |
| `rejoin-rate N` / `rejoin-rate off` | `ok` | Times a bot a minute closes its connection and joins again, 0.01 to 60, for every bot now and later ("Leaving and joining again, and a second window"). Off unless set. |
| `second-rate N` / `second-rate off` | `ok` | Times a bot a minute opens a second window of its account while its game plays, 0.01 to 60. Off unless set. |
| `rejoin-at host port` / `rejoin-at off` | `ok` | The address a bot that left joins again at, and a second window joins at. Off unless set: where the bot was added. |
| `carried-ignore item,item,...` / `carried-ignore off` | `ok items=N` | The items left out when what a bot carries is compared across a leave: the server's kit for load accounts. Names as the game has them, with or without `minecraft:`. None unless set. Naming a water or lava bucket leaves every bucket out, the empty one too. |
| `giveup-share S` | `ok` | The share, 0 to 1, of the bots that leave whose first join is given up before it is in the world. 0 unless set. |
| `leave-at-handing S` | `ok` | The share, 0 to 1, of a bot's handings on at which it takes the leave it has coming, within a second of being handed on. 0 unless set. |
| `handoff-margin N` | `ok` | How many blocks past a line of the crossing grid a server hands a player on, 0 to 64: the cluster's `margin_blocks`. 8 unless set. Only the bots that leave after a crossing use it. |

The four `activity` commands are in "Activities".

A command that cannot be read is answered `err` and a reason: `err unknown`, `err add needs 9 fields`, `err bad number x`, `err bad whole number x`, `err bad port x`, `err unknown phase x`, `err bounds needs min below max`, `err unknown role x`, `err the shares add up to more than 1`, and so on.

`rally`: a picked bot flies (a wander bot leaves the ground) straight to the point at its wander speed, whatever its path (4.2 blocks/s for a `seam` or `triangle` bot, unless `speed` is set). Once within `radius` blocks it wanders inside the square of that half-width around the point. A bot picked while it is logging in again goes there once it is placed. A second `rally` moves the bots it picks and leaves the others where they were sent. After `unrally` a `seam` or `triangle` bot takes up its path from where it is, and a wander bot falls to the ground and, when it is outside its box, walks back in.

### stats

```text
ok total=400 connecting=3 login=2 config=1 play=390 placed=388 closed=4 transfers=17 rejoins=5 deaths=9 respawns=8 crossings=1234 tick_ms_max=6 act_blocks_sent=461 act_blocks_ok=457 act_blocks_refused=1 act_fluids_sent=96 ... act_items_refused=184 act_skipped_no_item=305 act_skipped_no_target=392 act_items_picked=36 act_escapes=0 connect_retries=8 stuck_now=0 stuck_total=2 haz_avoided_lava=233 haz_avoided_fire=71 haz_avoided_magma=75 haz_avoided_cactus=43 haz_avoided_berry=42 haz_avoided_powder_snow=59 haz_avoided_drop=8815 haz_avoided_water=136 haz_retreats=22
```

One line of `key=number` pairs, every value a whole number. A tool that adds the generators up needs no change for a new key. `stuck_now` and the first seven are counts of bots now; the rest only go up.

The first seven are how many bots are in each phase now.

| Field | Meaning |
| --- | --- |
| `total` | Bots added since the process started. `connecting + login + config + play + closed`. |
| `connecting` | No TCP connection yet: the connect is in progress, or the bot is waiting to rejoin. |
| `login` | Connected, login not finished. |
| `config` | In configuration. |
| `play` | In play. |
| `placed` | In play, with a position from the server, and moving. Part of `play`. A bot waiting for a position after a death or a `RESPAWN` is in `play` and not in `placed`. |
| `closed` | Ended, will not retry. |
| `transfers` | Transfer packets followed, since the process started. |
| `rejoins` | Rejoins scheduled, since the process started. One per `rejoin N after:` line. |
| `deaths`, `respawns` | Since the process started. |
| `crossings` | Grid cell changes, since the process started. |
| `tick_ms_max` | The longest tick pass of any worker since the last `stats` on any connection, in whole milliseconds, rounded. A tick pass is one worker ticking each of its bots once. The tick is 50 ms. |
| `act_<role>_sent` | Actions of that role started, since the process started. `<role>` is `blocks`, `fluids`, `redstone`, `mobs` or `items`. |
| `act_<role>_ok` | Those whose effect the server showed. |
| `act_<role>_refused` | Those it did not: the server sent the block back as it was, nothing appeared, or no answer came in time. An action dropped because the bot died, left the ground or lost its connection is here too. `sent` is `ok` plus `refused` plus the ones under way. |
| `act_skipped_no_item` | Turns given up because the hotbar had nothing for the action. |
| `act_skipped_no_target` | Turns given up because nothing was in reach for a whole interval. |
| `act_items_picked` | Items picked up by bots that have a role. |
| `act_escapes` | Blocks broken by walled-in and held bots to get out. |
| `connect_retries` | First connects made again, since the process started. One per `connect retry N after:` line. |
| `line_told` | Times a server turned a bot away with a place in CK's sign-in line, since the process started. A bot that waits as told is turned away once, or twice when CK's estimate was short. |
| `line_waiting` | Bots away now because they were told to wait in the line. They are among `connecting`. |
| `line_in` | Bots that got into the world after being told to wait. |
| `line_waited_s` / `line_waited_s_max` | For those, the seconds from first being told to being in the world: added up, and the longest. `line_waited_s / line_in` is the average wait. |
| `busy_told` | Times a bot was told the shared world is busy, with no place named. Each is also a connect retry or a rejoin. |
| `full_told` | Times a bot was told the shared world is full. |
| `full_stopped` / `full_waiting` | Bots that stopped because of it (they are among `closed`) / bots away now, to join again later (`full-retry`). |
| `told_too_much_waiting` | Times a bot in play was told its game sent more than a server holds for a player it is moving to the next server, and was disconnected. Each is also a rejoin. 0 on a run whose bots do what the recipe gives them. |
| `told_earlier_saving` | Times a joining bot was told `Your game from before is still being saved on this server. Join again in a moment.`: it joined again before the server had saved and let go the game it had there. Each joins again after a moment. |
| `told_still_joining` | Times a joining bot was told `Another game of yours is still joining this server. Join again in a moment.`: another login of its was still under way there. Each joins again after a moment. |
| `told_too_big` | Times a server told a bot in play that its record is too big to save ("Told in play"). |
| `told_too_much` / `told_unsaved` | Times a server told a bot it stopped something: because the bot carries too much / because its things could not be saved just now. Every two seconds a bot at the most. |
| `told_take_refused` | Times a server told a bot it left a thing lying because the bot's record would be too big with it. |
| `told_saved_again` | Times a server told a bot its things are saved again. |
| `told_still_crossing` | Times a server told a bot something was stopped because the bot was still crossing to it: taken on, and not yet claimed in CK. |
| `told_outside_box` | Times a server told a bot its build box for load accounts refused what the bot did. Above 0, the payload's box bites where the bots are (the local soak of 2026-12-08: bots on icebergs, 1,698 of 4,243 block actions), and the edits a run sends are fewer than its actions. |
| `told_stop_unknown` | Times a server told a bot something was stopped in words this client does not know. Above 0, the mod has a line the client must be taught. |
| `act_refused_told` | Actions among `act_<role>_refused` that the server stopped and said so (`told_too_much`, `told_unsaved`, `told_still_crossing`, `told_outside_box`, `told_stop_unknown`): stopped by a rule the server named, not failed. |
| `stuck_now` | Bots the server is holding in one place at this moment ("Held in one place"). A run that measures can wait for 0. |
| `stuck_total` | Times a bot came to be held, since the process started. |
| `haz_avoided_<kind>` | Times a bot came up to something and did not step on: `lava`, `fire`, `magma`, `cactus`, `berry`, `powder_snow`, `drop`, `water`, `rise` ("Hazards"). One for each time it comes up to it, not one a tick. |
| `haz_retreats` | Times a bot the world hurt walked away or back. |
| `rejoin_asked` | Times a bot left to join again (`rejoin-rate`), since the process started. |
| `rejoin_standing`, `rejoin_after_crossing`, `rejoin_after_set_down` | Those, by the moment the bot left at. They add up to `rejoin_asked`. |
| `rejoin_in` | Bots back in play after they left. |
| `rejoin_away` | Bots that left and are not back yet, at this moment (a first game whose second window ended it is among them). A run that measures can wait for 0. |
| `rejoin_failed` | Bots that left and never got back: they ended on the way. A failure. The journal has `never got back after it left` with the reason. |
| `rejoin_told` | Times a bot that had left was turned away with words before it was back. |
| `rejoin_back_ms`, `rejoin_back_ms_max` | For the bots back in play: the milliseconds from the close to play, added up and the longest. The time the bot chose to stay away is in it. |
| `rejoin_join_ms`, `rejoin_join_ms_max` | The same from the moment the bot began to join again. |
| `rejoin_join_le_1s`, `_le_2s`, `_le_5s`, `_le_15s`, `_le_30s`, `_gt_30s` | How many of those joins took up to 1 s, 2 s, 5 s, 15 s, 30 s, longer. They add up to `rejoin_in`, and the half-way one is the median to that grain; each rejoin's own times are in the journal. |
| `told_other_login` | Times a game was told its player logged in from another place. With `second-rate` it is the first game of a bot whose second window was let in. Without it, a name is in play twice. |
| `told_away_other` | Times a bot was disconnected with words this client does not know (not the empty disconnect). Above 0, read the journal: `rejoin N after: ... disconnect <words>`. |
| `second_asked` | Second windows opened (`second-rate`). |
| `second_played` | Second windows that got into the world. |
| `second_told_earlier_saving`, `second_told_still_joining`, `second_told_other` | Second windows turned away: a game from before still being saved, another still joining, any other words. |
| `second_lost` | Second windows whose connection was lost before they were in the world with nothing said, or that were neither in nor turned away after 60 s. |
| `second_ended` | Second windows that were in the world and were ended before the bot closed them. |
| `second_first_ended`, `second_first_played_on` | The first game of a bot with a second window: ended while the window was open, or playing on when it had ended without getting in. |
| `second_first_back`, `second_first_failed` | First games that were ended and are back in play, and that never got back. |
| `second_both_played` | Times a second window was in the world and the first game was never ended: two games of one account at once. A fault of the server's. |
| `second_neither_played` | Times the first game was ended for a second window that then never got into the world: for that while neither played. A fault of the server's. |
| `rejoin_given_up` | Joins a bot that had left gave up before it was in the world (`giveup-share`). Each is followed by a join that is not given up. |
| `carried_same`, `carried_under_way`, `carried_differs`, `carried_unread` | What a bot carried when it left against what the server says it carries when it is back: the same; differing only by what it had under way; **differing otherwise** (a thing lost or gained while away: the journal has `carries otherwise than when it left` with the items); not compared. They add up to the bots back in play, a first game back after a second window among them, less those still waiting for their inventory. |

The counts are read from atomics while the workers run. Two fields of one reply can be a tick apart.

### list

`list connecting`, `list login`, `list config`, `list play`, `list placed`, `list closed`, `list stuck`. The reply is `ok` and one space, then the names with commas between them. With no bot in the phase the reply is `ok` alone. `list closed` gives `name:reason`. A comma in a reason is written `;`. `list stuck` gives the bots that are held and have asked to be moved, as `name:x;y;z`, the block each stands in.

A reply is at most 64 KB with its newline. A longer list is cut at a whole name and ends with `,...`.

The process remembers at least the 4,096 closed bots added last. Older closed bots leave the list. They stay in `closed` and `total`.

`--threads` is how many worker threads share the bots. One thread is enough until the process is busy. Four are the right start when you are trying to fill several cores.

## From the existing harness

Leave the Java default alone until you mean to switch.

```bash
export LT_MC_ENGINE=cpp
export LT_MC_CPP=minecraft/cpp/build/ck-mc-load   # default is that path
export LT_MC_CPP_CONTROL=127.0.0.1:9119
export LT_MC_THREADS=4
export LT_MC_FLY_CLEARANCE=8
export LT_MC_PATH=seam          # or triangle, or wander
export LT_MC_WAYPOINTS='1968,0,0,west;1976,0,0,east'
export LT_MC_WANDER_BPS=2
export LT_MC_MAX_RUNTIME_S=180
```

`LT_MC_DIST` is not required for `cpp`. The harness still does seam pose, age JSON, the whitelist, and the HTTP API. It sends the `add` line above. Login stagger defaults to 100 ms in cpp mode and 2 s in java mode. The harness does not send the newer commands or flags.

## Workers

`fleet.cpp` holds the only wait loop, and the one place where Linux and macOS differ in how they wait.

- Linux: epoll, and an eventfd a control thread writes so a command is picked up without waiting out the 50 ms tick.
- macOS: kqueue, and a nonblocking pipe in place of the eventfd. Packets, movement, and log lines are the same.

A bot belongs to one worker for its whole life. Only that worker's thread touches it. A control thread reaches a bot in two ways: a message in the worker's inbox, taken at the top of the worker's loop, and atomics the worker writes (the phase, the placed flag, the totals, the tick maximum).

A worker writes a bot's packets to the socket at the end of the bot's tick and at the end of each read. It asks the kernel to watch for a writable socket only while a connect is in progress or a write did not fit.

A closed bot's memory is freed on the next tick. Its name and reason stay for `list closed`.

## Scale

These are measurements, not a guarantee.

From one local run on 24 Nov 2026, before the changes above and with a build that had no optimization flag: against a login sink that accepts the 26.3 handshake and then only drains the socket, one process capped at 4 cores kept 7,000 bots at a full 20 Hz tick (about 1,750 bots per core, about 124 MB resident). 8,192 bots on that same 4-core cap did not all reach play. The game servers were not in that run. Two real servers fall over long before a 4-core client does.

On the local two-server mesh, each game server held to one core, view distance 6 and simulation distance 4, east owning only chunks x 124–127 and z −4–4: 64 bots on `seam` all crossed, no transfer, both servers still about 19.4 ticks per second. At 80 bots the rate was about 16. At 96 the east server was under 15. That crowd was in one neighborhood, crossing the same line, so each player was in view of the others.

On 29 Nov 2026, 100 bots on the ground against the local pair (two game servers and a default on this Mac, the in-memory CK, view distance 6; the bots on two workers at 4 blocks/s in a box of 335 by 143 blocks across the line). Measured over 90 and 120 s of the process's own CPU time; the Mac was shared with other work, and the second run of each pair ran beside the test suite.

| 100 bots | CPU, of one core | Resident memory |
| --- | --- | --- |
| Wander on the ground, no block data (#65) | 23% to 33% | 22 MB |
| Wander on the ground, block data kept, no roles | 33% and 37% | 42 and 46 MB |
| Roles on: `blocks=0.25,fluids=0.05,redstone=0.05,mobs=0.15,items=0.10` at 12 a minute, each bot given cobblestone, a water bucket and redstone by the console | 40% and 52% | 44 and 48 MB |

On 30 Nov 2026, the same 100 bots and box with this page's hazards, held-bot watch and standing-still sends, bots that can be hurt, over 120 s each (load average 6.3 and 6.0 on 24 cores):

| 100 bots | CPU, of one core | Resident memory |
| --- | --- | --- |
| Wander on the ground, hazards on, no roles | 28.5% | 40.7 MB |
| Roles on, as above | 31.1% | 41.8 MB |

The look at the ground costs less than what the bots no longer send: a bot that walks straight sends its position without its heading, and one that stands sends one a second. In those 3.5 minutes the bots came up to a drop 8,815 times (half of them were put down on the platform of "Hazards"), to lava 233 times and to water with no way out 136 times.

In the second run with roles the 60 bots that had one started 1,382 actions in a little over 3 minutes. Both servers stayed at 20.0 ticks a second (mspt p95 17 to 23 ms). The redstone bots found nothing to click: no lever was near and no point was named.

On 2 Dec 2026, 3,000 bots on a mesh of 100 servers: 78 load clients on 13 machines of 4 cores and 16 GB, six clients a machine, one worker each, about 38 bots a client, walking with hazards on and `rise 3`, a fifth each role. For 80 minutes no bot was closed or joined again; a bot was held where it stood 13 times and none was at the end; the longest tick pass of any client was 6 ms; the bots crossed a line 189,808 times.

From `protocol_test mass` on 24 Nov 2026, with the changes above: 400 wander bots on two workers, 200 each, against the scripted test server on loopback. That server sends nothing after the first position, so a real server's chunks and entities are not in these numbers.

| Build | Typical tick pass | Longest in 3 s of play |
| --- | --- | --- |
| macOS, optimized (the default now) | about 1 ms | 3 to 5 ms in 8 runs |
| macOS, no optimization flag | about 6 ms | 5 to 13 ms in about 80 runs, and 36 ms in one |
| Linux container on the same Mac, g++ 12 `-O2` | about 6.5 ms | 9 to 13 ms |

The Mac was busy with other work during these runs (load average 13 to 21 on 24 cores). In the container a pass took about 8 ms with no optimization and 6.5 ms with `-O2`, so most of it there is not this program's own code.
