# A mesh of Minecraft servers under load

The tools that put 3,009 players in one survival world on 2026-11-25: a grid of CrowdyCraft servers (the server mod in
`cks-minecraft-mod`), each running its own chunks, with the C++ load client's bots wandering across all of them and
real game clients among them. What the mod had to change, and what was measured, is in the mod's
`docs/seamless-handoff.md`, "A hundred servers, 3,000 players"; the platform team's handoff of that date has the
rest of the record. The same mesh ran again that evening on dev's fixes (the mod's "The mesh again, on CK's fixes"),
which added the wall of game windows, the sign-in totals in `watch` and `managed_players.py`. The runs after that
put the servers on CK fleet sessions and the bots on the ground, and measure the servers one step at a time: that
is "A mesh on fleet sessions, and the ladder" below. Two full meshes ran that way: 100 game servers and 3,000
players in normal play for 45 minutes on 2026-12-01, and again on 2026-12-02 on the mod's fixes, when all 3,000
stayed in play and 97 of the 100 servers kept both pace lines. **To run one again, start at "How to run a mesh
again"**: it is the second mesh's recipe, with what each mistake of the runs taught.

| File | What it does |
| --- | --- |
| `mesh.py` | Plans a grid, builds the payload, brings servers up (locally or on VMs over Tailscale SSH), reads every server's meter, adds bots through the generators, lays stages across lines |
| `ladder.py` | Walks the measurement steps on a mesh that is up: sets what the bots do, holds, reads, and writes a row and a pass or fail for each step |
| `holdlog.py` | Reads a hold from every server's fetched log: the pace lines, each line that missed with what it is put down to, long ticks, fluids, stored edits, fleet sessions, the seam |
| `scenario.py` | Plays one of the mod's two-server scenarios on a pair of a running mesh's servers |
| `meshcam/` | A Fabric client mod and launcher that film a crowd from a real game client with nobody at the keyboard; `wall.py` places several of them side by side and records the screen |
| `managed_players.py` | Counts or deletes the organization's managed players made in a time range (what a run of new players leaves behind) |
| `tests/self_test.py` | The self-test of the four scripts above (`<script> --self-test` runs its part; `ctest` runs all of it). No game server, no machine but this one |
| `../loadgen-fleet.mjs` | Creates and deletes the VMs (OVH) and keeps the state file that the teardown needs |
| `../cpp/` | `ck-mc-load`, the load client (`CK-MC-LOAD.md` there) |
| `mesh-2026-12-02/` | The second full mesh's recipe: `env.sh` (every step as a function), `steps.json` (the hold), `kit.json`, `bin/` (the readers it used) |
| `sky-2026-11-24/` | The scripts of the run before the first mesh, kept for the record |

Everything about one mesh lives in a run folder outside git (`--run`): `mesh.json` (the plan), `cluster.json` (what
every server loads), `hosts.txt` and `generators.txt`, `allow.json`, `settings.json`, the payload, `run.json` (what
the payload measures: its label, session mode and the mod jar's sha256), `stages/` and `ladder/`. Secrets come from a
file you name (`--secrets-env`: `CROWDY_API_ORIGIN`, `CROWDY_APP_ID`, `CROWDY_ORG_TOKEN`, `CROWDY_ID_PEPPER`,
`CROWDY_CLUSTER_SECRET`); none are written into git or printed.

## The rules

- **Dev only.** Nothing here is pointed at the test or production tier.
- **One load at a time.** One mesh under load on the tier, one ladder in a run folder (`ladder.lock` refuses a
  second), one scenario on a pair. Say when a run starts and when it ends.
- **Versions are read at the start and at the end of every measurement.** The platform may be rolled while a run
  goes on, and nobody here rolls, pins or rolls back a platform service. A result names the versions and the
  service start times it ran on, and one whose window saw a change does not count: it is marked and run again.
  `ladder.py --versions-cmd <command>` reads them at each step's start and end and does that; `watch --out
  --versions-cmd <command>` keeps them in the file as it samples.
- **Leave dev on.** Turning a tier off is the operator's call.
- **Delete the VMs with their state files**, then check the provider's instance list has none of the names left.
  The VMs are named `mc-mesh-*` so that nothing else matches them; only `loadgen-fleet.mjs` with the state file
  that made them deletes them.
- **Tailscale SSH only.** These tools reach another machine no other way, and a pair that is not on the tailnet is
  not a pair they can use.
- **No commands on a realtime server while a load runs.** Read its journal afterwards.

## How to run a mesh again

This is the recipe of the second full mesh (2026-12-02): 100 game servers and a default server on CK's dev tier,
3,000 players in normal play for 45 minutes. `mesh-2026-12-02/env.sh` holds every step as a shell function, with
the paths of the machine that ran it made variables, and `mesh-2026-12-02/bin/` has the small readers it used.
Read "The rules" first. A run starts when its owner says so and says what it may cost.

**What you need before the first machine.**

| | |
| --- | --- |
| The jar | The mod's server jar as its CI built it (the `jar` job's artifact), its sha256 checked. One jar on every server. The second mesh ran `integration/mesh-load-r5` at 1ddaed1; the mod's `dev` holds all of it since 2026-12-03 |
| The stage files | `tools/mesh-stages` and `tools/seam-rounds.py` of the jar's own branch (`stages_fetch <branch>`) |
| The secrets file | `CROWDY_API_ORIGIN` (dev's: a payload is refused for any other), `CROWDY_APP_ID`, `CROWDY_ORG_TOKEN` (scopes `players:mint`, `players:manage`, `fleet:session`), `CROWDY_ID_PEPPER`, `CROWDY_CLUSTER_SECRET`. Each line `KEY=value` with no `export`, as the mod reads it. Mode 600, outside git |
| The organization | Managed players and fleet sessions enabled, sign-ins a minute well over the join's 480, room for the new players |
| A versions command | Prints the tier's versions and service start times, and one line `api-instance <name> <status> ...` for every API instance the tier has |
| Names nobody has played with | A returning player starts where its record says, not where it joins. `payload --bots N` whitelists `<prefix>1` to `<prefix>N`: join a range no run has used |
| The owners' watch files | What each owner of the mod's code wants kept and reported (the seam, fluids and stored edits, fleet sessions). Read them before the run and build the report around them |
| The questions | Each with its pass line, written down before the run. The run answers them and changes no line |

**Read the tier first, and change nothing.**

- **The secrets file is dev's: `mesh.py secrets-tier --secrets-env $SECRETS`** (`tier_check` in the recipe, which
  `vms_up` and `up_mesh` run first, so a wrong file is found before a machine is made). The payload writes dev's
  rules into every server (online-mode off, load accounts), and which tier's API the servers talk to is decided
  by the file's `CROWDY_API_ORIGIN` alone. So `secrets-tier` and `payload` both refuse a file whose origin is
  test's or production's whatever is passed, one with no origin, one with a line that is not `KEY=value` (named
  by its number, never shown), and one whose origin they cannot place. It is the one value read from the file.
  The tiers' addresses are a table in `mesh.py` (`TIER_HOSTS`) with where each was read, checked at every payload
  against the addresses the jar's own config names. "Another tier", below.
- The tier is on. Its versions, with every API instance.
- `execCallAsPolicy(appId) { requiresPass }` is false. With it on, every hub call a server makes for a player is
  refused.
- `orgManagedPlayerSettings(orgId) { fleetSessionsOpen }` is 0.
- `execInstances(appId, heldBack: true)` is empty. A hub that cannot start answers every call Unavailable: on
  2026-12-02 the `names` hub refused 46,431 calls of a run that had not looked.
- The app's stored rows (`voxelUpdateCount`), which every server reads back as its ground.
- With `payload --edit-complete-through` or `--edit-server-reads`: every API instance that takes players is at
  v2.97.0 (the mark) or v2.101.0 (a server's own reads) or later. `payload --versions-cmd` reads that and refuses
  an older tier ("The next mesh: both stored-edit switches", below).
- The organization's compute ceiling, where it has one, leaves room for the run's players. At the ceiling a
  joining player is told the world is full, and the meter counts it (`hubs[... full=]`, which `holdlog.py` prints).
- The provider lists no machine of yours, and nobody else loads the organization.

**The run, as it went** (minutes from the word; `source mesh-2026-12-02/env.sh` with `SIZE=9`, then `SIZE=100`):

```
vms_up 9 2; prewarm                        # 0: eleven machines first (c3-8 for a game server, b3-16 for a generator)
SIZE=9: plan_mesh; payload_mesh; install_clients; up_mesh; rules; pregen_mesh; <wait>; pregen_done
                                           # 20: the jar's first start. Every server started once, warmed up, linked to every
                                           #     other, holds its fleet session (up_mesh says so). 90 quiet bots of other names
                                           #     make the servers read the app's old rows. If this fails, stop: it cost eleven
                                           #     machines, not 113. Then `botctl stop-all`, `down`, and fleet sessions read 0
vms_up 100 13; prewarm                     # 35: the other 102. The five-hour stop counts from here
SIZE=100: plan_mesh; payload_mesh; install_clients; up_mesh; rules
pregen_mesh; <wait>; pregen_done; stages_lay; ring_check; look look0 --first
                                           # 60: chunks made (wait until `gauges.py chunksNow` reads 2,704 on every server) and let
                                           #     go, then the stages, after the last restart; every ring runs
join 1; look look1                         # 70: a third at 8 a second. The first look decides: edits a minute against the
join 2; look look2                         #     reckoning (more than half again over: stop the join, change no rate), every
join 3; look look3                         #     role acting, the spread, the API's instances
hold F-hold                                # 100: some minutes to settle, then 45 minutes. A look every 15. Nothing is changed
finish                                     # 150: bots stopped at once, servers stopped from their consoles, whole logs copied
vms_down                                   # 155: every machine and both state files; then read the provider's own list
read_hold hold 18:35:23 19:20:23           # afterwards, from the copied logs: holdlog.py and the seam by direction
```

**The next mesh: both stored-edit switches.** The mod has two switches for how a server reads the app's stored
edits. Both are off in the mod unless a server's config sets them, and the next mesh sets both:
`blocks.editCompleteThrough` (a read asks from the mark CK answers with; cks-minecraft-mod PR 100) and
`blocks.editServerReads` (a server reads as itself, with the org token that opens its fleet session, so it reads
with no player on it and no neighbour reads for it; PR 128). No mesh has run with either. The recipe is the second
mesh's with one variable set:

```
export PAYLOAD_EXTRA="--edit-complete-through --edit-server-reads --versions-cmd $VERS"
```

- **At the payload.** A jar without a switch is refused. `--edit-server-reads` without a fleet session is refused:
  the mod says the switch does nothing then and reads with players' tokens. With `--versions-cmd` a tier whose
  API is older than a switch needs is refused (the instances that take players, from the command's `api-instance
  <name> <status> ... v<version>` lines). Without the command, or with one that names no version, the payload's
  last lines say `NOT CHECKED` for each switch. `run.json` keeps what was read (`tier`).
- **After every start: `mesh.py switches --run $RUN`** (`up_mesh` runs it). It reads what each server's log says
  since its start. Wanted: every server says it reads from CK's mark and as itself; every game server read its
  own ground as it started (a cell of 12 chunks is four to nine areas; the default server's ground has no bound
  and it reads none then); CK refused no read. It names each server on which a switch does nothing and exits 1:
  a jar or a config without the switch, no fleet session, an API that does not answer the mark, a read CK
  refused the server (`ORG_TOKEN_NOT_ALLOWED`: an API before v2.101.0; `FORBIDDEN`: a token without
  `fleet:session`, or an archived app; `SCOPE_MISSING`: an app outside the token's list). The jar's first start,
  on eleven machines, is where to find that out.
- **During the run** `watch` has a line for the rows left alone after an edit, with the most a server may
  remember beside what the fullest one remembers; a line for the gate of a record that is not saved (`feat12`);
  and a line for any group of the feature meter this version of the tooling does not know.

What to read afterwards, to decide the two defaults. All of it is in `holdlog.py`'s part "Block cache and stored
edits":

| | What the report says | A reason to leave the switch off |
| --- | --- | --- |
| The mark | `rows behind the mark (editBehindMark, must read 0)` | Anything but 0: CK stored a row later than its mark allowed. Tell the platform the same day |
| | Servers that say they read from it; reads that asked from the mark (`editMarked`); checks by the server's own rule (`editOwnRule`) | Fewer than all the servers, or no read from the mark: the run did not measure it. No check at all (a hold under half an hour): the mark was used and never checked, which decides nothing |
| | Rows read, against the second mesh's (about a million rows read in its 45-minute hold) | No fewer rows for the same load: the mark buys nothing here |
| | `missed`, `late`, un-echoed edits | Edits only a whole read brought (`editMissed`) above 0 |
| A server's own reads | Servers that say they read as themselves, and that read their own ground as they started | Fewer than all: not measured |
| | `CK refused a server's read in the window` | Any: the tier or the token does not take it, and that server ran the old way for half an hour |
| | Reads made for another server (`editReadsFor`, and `read for another server` in the reads' own lines). The second mesh made 521 of them, 1,211,745 rows, in the first two minutes of its join | Anything but 0 with no refusal: a neighbour still read for a server that reads its own |
| | `reads failed`; edits waiting for their chunks at the window's end; five-minute lines of waiting edits | Failed reads in number where the second mesh had few: one org token now asks for every server. Waiting edits that do not go down: a server has its ground before its first player and puts it in as chunks load |
| Both | The pace lines, against the second mesh's 97 of 100 servers that kept both | Fewer servers keep both lines at the same load |

Two more lines of that part are of no switch and are read all the same. `rows a read left alone after an edit
(feat11)` gives, for own edits and for heard ones, the most one server remembered against the 65,536 it may: a
server at 65,536 drops its oldest and is listed as trouble. A count above 0 of rows left alone is no fault: it is
a row CK stored late, seen on a tier for the first time, and worth telling the platform. `edits CK held none of`
counts the edits sent again.

**The next mesh's jar: a player whose record is not saved gives nothing and takes nothing.** The mod's `dev`
holds this since 2026-12-07 (cks-minecraft-mod PR 122, `d7dbf23e`), so the next mesh's jar has it whether or not
the run is about it. What that jar does with no flag, and what a flag changes:

| The mod's switch | The jar's own default | On a mesh |
| --- | --- | --- |
| `cluster.refuseTooBigTakes` | On (the mod's owner, 2026-12-05): a pick-up, or a stack out of a chest, that would make a player's record too big to save is refused, and the player stays saved | Left on. `payload --no-refuse-too-big-takes` turns it off for a comparison run, which nobody has asked for |
| `signIn.early` | On (2026-12-06): a player in play whose sign-in is 23 hours old is signed in again before the old session ends | Left on. A mesh ends long before 23 hours, so it measures neither way |
| `signIn.lineMessage` | On (2026-12-04): a joining player the sign-in line holds is turned away with their place and when to join again | Left on: the load client waits as those words say |
| `signIn.queueTicket` | Off (not decided): a sign-in told to wait goes again without the line's ticket | Left off. `payload --config-json '{"signIn": {"queueTicket": true}}'` sets it, when the mod's owner asks |
| `blocks.editCompleteThrough`, `blocks.editServerReads` | Off | Both on, as above |

So the recipe is unchanged: `PAYLOAD_EXTRA="--edit-complete-through --edit-server-reads --versions-cmd $VERS"`.
`mesh.py switches` after the first start says what every server runs of all six, from its log and from the
config it wrote back.

What to read for the rule. A mesh's bots carry their kit and what they pick up from each other, about 2 KB of the
1,024 KB a record may hold, so no bot reaches a record that is too big and none is refused a take. The rule can
still stop them: a bot that gave something (set a block, poured, laid dust, dropped) and whose save CK does not
take within five seconds gives nothing more until a save is taken.

| | What the report says (`holdlog.py`, "Players whose record was not saved") | What it means |
| --- | --- | --- |
| The gate | `things stopped (unsavedStops)`, `items that came back`, `swaps not made`, `records encoded` | All four read 0 on a mesh whose records CK takes. Stopped above 0: players were stopped, and the next line names them. Encoded above 0: some player carries more than 65 KB in stacks that hold more than their kind, which no bot does |
| The players | `players the servers' own lines name as unsaved`: record too big; a give that waited too long for a save; no save for want of a session | Too big: nobody, on a mesh of bots. A give that waited: CK was slow to take saves, and those players were stopped meanwhile. No session: not on fleet sessions |
| The cost | `packets ... asked` with the time each took and the time a tick on the server where it was most; `pick-ups asked about` | What the rule costs every player's packets whether or not anyone is stopped. In the mod's own runs a packet's asking took 17 to 23 millionths of a second and a pick-up's 15 to 25. Read it against the tick: the packets' asking is in the time the packets take (`packetUs`, a part of `busy` and not of the tick's own time), the pick-ups' asking is inside the tick |
| The bots | `look` and `watch --with-bots` have one line of what the bots were told (the load clients' `told_too_big`, `told_too_much`, `told_unsaved`, `told_take_refused`, `told_saved_again`, `told_still_crossing`, `told_stop_unknown`, `act_refused_told`) | What the bots themselves read on their screens. `act_refused_told` are the actions the rule stopped, among the refused; the rest of the refused failed for another reason |
| Not counted | A pick-up left lying because the record would be too big has no key in the meter; nor has a player who used up their share of the server's thread for the asking (five thousandths of a second a second); nor has a thrown stack that is put back because its save was not taken, which the bots are told about in the same words | The bots' own counts are the only count of the first and the last |

What is known open on the mod's `dev` and could show in a mesh's numbers or its world. Each is the mod's own
account (`docs/items-across-a-line.md`, "Known open"); none is reached by a bot as the bots are, and each needs a
player who carries more than a record may hold:

- A player just handed on to the next server, in the moment before CK has answered the claim: what their game
  sends as they cross is handled before anything asks whether their record fits. Two of one on a crossing. The
  mod's fix is in work.
- A stack on the cursor or in a crafting grid, or a lectern's book taken, right after a box was set down: two
  of one. It needs a chest over a hopper or a lectern.
- A mob aboard a player's boat that throws or drops what it holds. It needs the mob in the boat.
- A record of text that compresses to almost nothing is under the limit at many megabytes, and each capture of
  it writes all of it on the server's thread: a tick of tens of milliseconds, once a second at the most. No
  copy; a cost. A limit on the size before compression waits for the mod's owner.
- A player who carries hundreds of KB and whose inventory changes costs their server a tick of 50 to 70 ms
  every six seconds or so: their record is compressed on the server's thread at each save. Older than the rule
  (2026-10-25), found by the mod's profile of 2026-12-07; the mod's docs are being corrected to say so.

If a mesh is ever to measure the rule itself, a handful of bots have to be made heavy on purpose: nothing in the
load client does that, and the mod's script step `papers <name> <count> <KB each> random`, written to the step
file of the server that holds the bot, does (on a local pair of 2026-12-07 a bot given 800 KB was refused the
pick-up of a paper of 150 KB and stayed saved). That is a suggestion, not a part of the recipe.

**What it loads.** 30 players a server, each in the cell it joined and 48 blocks over its lines (`--reach 48
--inset 8 --rise 3`). A fifth of the bots each role. Blocks, mobs and items act 12 times a bot a minute; fluids
0.5 and redstone 0.25, each on load clients of their own (`--activity-apart`), the redstone bots boxed on the lever
stages (`--stage-box redstone=levers`). Lever stages on 50 pairs at the ground's height; a clock and a piston ring
in glass on the four lines of nine servers, watched. The rates stay as they are from the join to the stop. On
2026-12-02 that sent 10,500 edits a minute to CK in the hold and added 540,958 rows in all (0.76 rows a write).

**What it costs.** 100 c3-8 and 13 b3-16 in a region away from the tier's own are $12.35 an hour. The second mesh
took 2 hours 36 minutes from the word to the last machine gone, 226 machine-hours, about $25. Fix a hard stop
before the first machine (five hours after the 102 are made: at most $63) and stop there whatever is open.

**What the mistakes of the runs taught.** Each of these cost a run or a result once.

- **Join once.** A name joined twice puts itself out again and again. `bots` asks the load clients what they hold
  and adds nothing unless it is what `--beside` says. It also refuses a name the payload did not whitelist.
- **A game rule is the cluster's.** A rule set on one server is set on every server: `gamerule spawn_mobs false`
  on the default server alone switched mob spawning off on all 101 for 26 minutes (2026-12-02). After any rule,
  ask a game server what its rule is (`rules` does), and read `mobsNow` before the join.
- **New names for an even start.** Players of an earlier run all start in that run's cells.
- **`--reach` and `--rise` together.** Bots that roam the whole grid gather on high ground (1 to 95 a server after
  an hour on 2026-12-01). With both, 30 a server at the join were 16 to 64 at the hold's end, still drifting.
- **Stages at the ground's height** (`stage --ground`), and the redstone bots put on them. A stage laid at one
  height stands under a hill or in the air, and a wandering bot does not find a lever.
- **Rings in glass** (`stage --box glass`), laid after the last restart, asked before the bots and at both ends
  of the hold. Open rings are washed out; a pair that stops half a minute apart loses a piston ring's blocks.
- **Reckon the edits before the join and keep one rate.** A rate cut in a hold makes it two loads. A lower fluids
  rate does not cut rows in step (a pour that lies longer stores more), and a redstone bot on a lever stores about
  28 edits an action.
- **Judge the game servers from every meter line of the logs, and the default server apart.** The ladder's own
  verdict counts the default server, which holds no player and runs over 50 ms at 101 servers.
- **Stop the bots when the hold ends.** They played five and a half minutes more while the last look was made,
  and wrote 45,000 rows.
- **Count answers, not the absence of complaints.** A helper that asked every boxed ring for players and fluid
  printed "0 found, 0 not answered" over nothing, because it never saw the answers. They were counted in the
  logs: 146 of 146 and 292 of 292.
- **New machine names for every run.** The tailnet keeps a deleted machine's name and gives a new machine of that
  name another. `loadgen-fleet.mjs` takes a machine's own name first, so `x-1` never takes `x-10`'s address;
  `names.py` asks every machine its own name before anything is installed.
- **Ubuntu's own upgrade run can hold apt for half an hour on a new machine**, and its process can outlive the
  service: install Java and the build tools ahead (`prewarm`).
- **Lay nothing and judge nothing on a first start you have not looked at.** `startlook.py` reads each server's
  log since its start: one start, the warm-up, the save slot, the links, the fleet session, and no neighbour that
  stores fluids the other way or runs an older jar.

**Afterwards.** The run leaves its players in the organization and its rows in the app.

- Players: "Players a run made", below. On dev, one `deleteManagedPlayers` call of 100 took 0.8 s; two and a half
  minutes later the app's manager asked every one of the app's 11,977 hubs about them, within a minute, with
  nothing held back and the two hub hosts at a load of 1.0 and 1.8 on 8 cores for that minute.
- Rows: `deleteVoxelUpdates(input: { appId, everything: true, dryRun: false })` with an app token of an admin of
  the organization, sent again until `complete`, with no server running. On dev 2,021,292 rows went in 11 calls
  and 168 s (2026-12-03). A world kept from before the removal holds edits CK no longer has: start it fresh.
- The tailnet still lists the deleted machines, offline. Removing them is the tailnet's admin's.

## The first run, step by step (2026-11-25)

How the first mesh was put up: bots flying, a session on every server. Kept because the commands are still the
tools' own; a run today follows the section above.

```
# 1. Machines. Names that tier-power does not match, so they are deleted by this state file and nothing else.
LOADGEN_PREFIX=mc-mesh-g  LOADGEN_STATE=$RUN/../game.json    node minecraft/loadgen-fleet.mjs up 101 c3-8
LOADGEN_PREFIX=mc-mesh-lg LOADGEN_STATE=$RUN/../loadgen.json node minecraft/loadgen-fleet.mjs up 12 b3-16

# 2. The plan: 10 x 10 cells of 12 chunks and a default server for the land around them. A cell edge at chunk 125
#    puts a line at block x = 2000, where the mod's scenarios expect one; --name-cell names that pair west and east.
python3 minecraft/mesh/mesh.py hosts --run $RUN --game-state $RUN/../game.json --loadgen-state $RUN/../loadgen.json
python3 minecraft/mesh/mesh.py plan  --run $RUN --cols 10 --rows 10 --cell 12 --origin-chunk-x 65 --origin-chunk-z -54 \
        --hosts $RUN/hosts.txt --name-cell 4,4=west --name-cell 5,4=east

# 3. The payload and the servers. A plain `up` copies the payload and keeps the world; --restart-only keeps the files
#    too (a changed flag, not a changed jar); --fresh starts from no world.
python3 minecraft/mesh/mesh.py payload --run $RUN --mod-jar <crowdycraft-server.jar> --fabric-api <jar> --fabric-launch <jar> \
        --bots 3200 --secrets-env <file> --country-database <GeoLite2-Country.mmdb> --xmx 3G
python3 minecraft/mesh/mesh.py up --run $RUN
python3 minecraft/mesh/mesh.py pregen --run $RUN          # once: every server makes its own chunks before anyone flies over them

# 4. The load client on the generators, then the bots. --wave is per generator: 12 generators x 5 every 5 s is
#    12 logins a second, which CK's dev tier took; 12 x 60 every 5 s is 144 a second, which it did not.
#    The rate asked is a ceiling: --wave 20 on 12 generators asks 48 a second and made 38, --wave 30 asks 72 and made 59.
python3 minecraft/mesh/mesh.py gen-install --run $RUN
python3 minecraft/mesh/mesh.py bots --run $RUN --count 3012 --wave 5 --wave-seconds 5 --roam --start

# 5. Watching.
python3 minecraft/mesh/mesh.py watch  --run $RUN            # every server's ticks a second and whole-tick times, the worst listed
python3 minecraft/mesh/mesh.py botctl --run $RUN --sum stats  # the bots: in play, closed, rejoins, crossings

# 6. Teardown. Then check the provider's instance list has none of the names left.
LOADGEN_PREFIX=mc-mesh-g  LOADGEN_STATE=$RUN/../game.json    node minecraft/loadgen-fleet.mjs down --confirm-benjamin-teardown
LOADGEN_PREFIX=mc-mesh-lg LOADGEN_STATE=$RUN/../loadgen.json node minecraft/loadgen-fleet.mjs down --confirm-benjamin-teardown
```

`mesh.py up` also does what a fresh Ubuntu VM needs before it can hold a game server steady: Java, needrestart in
list-only mode and the apt timers off (unattended upgrades restarted the game service three times in four minutes on
one VM, which looks exactly like a server dropping its players), and one iptables chain that lets only the run's own
machines reach the game and link ports. `mesh.py allow --run $RUN <address>` adds one more (a camera's, a tester's)
and keeps it across later `up`s.

## A mesh on fleet sessions, and the ladder

With a fleet session a game server opens one realtime session and carries its players on it, so a player who
crosses a line is carried by the next server and nobody signs in again. `payload --session-mode` picks how the
servers hold sessions:

| `--session-mode` | In `crowdedkingdoms-server.json` | What a crossing costs CK |
| --- | --- | --- |
| `fleet` (the default) | `cluster.fleetSession: true`, `sessionAtHome: false` | A carry on the next server's fleet session; no sign-in |
| `home` | `cluster.sessionAtHome: true` | One save and one claim; the server a load account joined keeps its session |
| `everywhere` (also `--session-everywhere`) | `cluster.sessionAtHome: false` | A sign-in and a new session on every server that plays the player |

`fleet` needs a jar built with fleet sessions and an org token with the scope `fleet:session` (the names in the
secrets file are the same). `payload` reads the jar: one whose config has no `cluster.fleetSession` would ignore the
switch and run as `everywhere`, so it is refused, and so is `fleet` with `--fake` on a jar whose in-memory CK has
no fleet session. `--force-session-mode` takes it anyway, and `run.json` says it was forced. Fleet is the default
since 2026-11-30 (fleet sessions are on the mod's `dev`); `home` and `everywhere` are asked for by name, as controls.

`payload` also writes `cluster.locatorBar: "off"`: CK's own mesh runs without the game's bar of where other players
are, and the mod's switch has no default of its own. `--locator-bar on` turns it on; `--locator-bar rule` writes
nothing and the world's own game rule stands. A jar without the switch is given a file without it, and that is said.

```
# 1 and 2 as above: machines, hosts, plan. Then the payload: fleet sessions, bots on the ground with a kit.
python3 minecraft/mesh/mesh.py payload --run $RUN --mod-jar <crowdycraft-server.jar> --fabric-api <jar> --fabric-launch <jar> \
        --bots 3200 --secrets-env <file> --country-database <GeoLite2-Country.mmdb> --xmx 3G \
        --session-mode fleet --ground --kit kit.json --label "101 servers, fleet, <jar commit>"
python3 minecraft/mesh/mesh.py up --run $RUN
python3 minecraft/mesh/mesh.py pregen --run $RUN

# The bots, walking. Then the stages: persistent builds across a line, on some pairs of servers.
python3 minecraft/mesh/mesh.py gen-install --run $RUN
python3 minecraft/mesh/mesh.py bots --run $RUN --count 3012 --wave 5 --wave-seconds 5 --roam --start --ground
#   (the full meshes of December did not roam: `--reach 48 --inset 8 --rise 3`, "How to run a mesh again")
python3 minecraft/mesh/mesh.py stage --run $RUN --list
python3 minecraft/mesh/mesh.py stage --run $RUN --stage <name> --pairs 10

# The ladder: seven steps, each held 10 minutes and read every 30 seconds.
python3 minecraft/mesh/ladder.py --run $RUN --versions-cmd <a command that prints the platform's versions>
python3 minecraft/mesh/mesh.py stage --run $RUN --stage <name> --pairs 10 --remove      # when the stages are done with
```

**`payload`'s new switches.** `--ground` sets `loadAccounts.ground` and leaves `flyAtY` out: no forced flight and
no height to start at. `--vulnerable` sets `loadAccounts.invulnerable` false (the mod's default keeps them unhurt).
`--kit <file.json>` is one object of item id to count (`{"minecraft:cobblestone": 64, "minecraft:water_bucket": 1,
"minecraft:redstone": 64, "minecraft:stick": 16}`: a block to build with, a bucket to pour, dust to lay, and
something that places nothing, which the load client's redstone bots click with; a lava bucket only if lava
flowing through the world is wanted), at most nine items: they are the hotbar's slots in the order listed, set when a load account joins, arrives or
respawns and filled again every `kitRefillSeconds`. `--load-accounts-json <object or file>` is laid over
`loadAccounts` last, and a key given as `null` is left out, so a key the mod adds or renames needs no change here:
`{"kitRefillSeconds": 30, "buildBox": {"above": 16, "below": 8, "insideGrid": true}}` are the mod's other two (a
build box keeps the bots' blocks and buckets near the ground and inside the grid).
`--label` names the run. Every `payload` writes `run.json` (the label, the session mode, the jar's sha256 and size,
the `cluster` and `loadAccounts` it wrote, the mesh's size; no secret) and adds the same line to `runs.jsonl`;
`watch --out` and the ladder put the label in every reading, so a result names what it measured. `payload` also
says when the jar's `loadAccounts` has none of a key it wrote: that server would ignore it.

**`bots`' new switches.** A bot flies at the height an `altitude` line names and walks on the ground without one,
and the height is the load client's for every bot, so `bots` says it each time: the payload's `flyAtY` (or
`--altitude <y>`), and `altitude off` with `--ground`. `--activity <role=share,...>` (or `off`; the roles are `blocks`, `fluids`, `redstone`, `mobs`
and `items`, a share is the part of the bots given that role, and the shares come to 1 at most), `--activity-rate
<n>` (actions a bot with a role starts in a minute), `--activity-flow <share>` (of the fluids poured, the part
left to flow) and `--activity-points <role>=x,y,z;x,y,z` (as often as needed; or `--activity-points-file
<run>/stages/<name>.json`) are sent to every load client once the bots are added, as its `activity`,
`activity-rate`, `activity-flow` and `activity-points` lines. A role's points are what its bots click (only
`redstone` bots click), and no bot of any role digs, builds or pours within six blocks of a point of any role. A wire,
lever or button within six blocks of another role's point and of no `redstone` point is not the redstone role's either:
no dust is laid beside it and it is not thrown, so a stage that only has guard points (a `clock`, a `pistonline` ring)
keeps running under the redstone role while the lever stages take the dust. A load client that does not know them answers `err
unknown`; `bots` prints that with the generator's name and exits 1. A bot whose first connect is refused or
closed is tried again up to ten times (`connect_retries`) and then closed for good: a few seconds after the last
wave (`--check-seconds`) `bots` names the ones of this call that are closed already, with the reason, so that
they can be added again (`--first`, `--count`) rather than found missing later. A bot told the shared world is
full is named apart, as told and not as failed ("Bots the sign-in line holds, and a full world"). On a local mesh `up` waits for each server's first meter
line before it returns, because the game says "Done" a moment before the mod takes logins. `botctl` sends any one line the same way
(`botctl --run $RUN activity off`), and `botctl --sum stats` adds up every `key=number` it is answered with, the
activities' `act_<role>_sent`, `_ok`, `_refused` and `act_skipped_no_item` among them (a key ending `_max` keeps the
most). `CK_MC_CONTROL_PORT` names another control port than 9100, for two local meshes on one machine.

**A small mesh: one game machine a cell.** `hosts --default-on-generator` puts the first generator first in
`hosts.txt`, so `plan` gives it the default server, which holds no players: a 2 x 2 grid then needs four game
machines and one generator. `hosts --clients N` writes N load clients a generator into `generators.txt`, each on a
control port of its own (9100, 9101, ...); `gen-install` builds the load client once a machine and makes a service
(`ck-mc-load-<port>`) and a journal (`bots-<port>.journal`) for each. With as many clients as the grid has servers,
`bots` gives each client the bots that join one server, and `botctl --only <client> bounds minX minZ maxX maxZ` moves
one cell's bots: into the middle of their cell, to a strip along a line. For that the bots must have no box of their
own: `bots --roam --process-box` adds them with none and sets the grid's box as each client's `bounds`.

Where the bots wander is one of three: `bots --roam`, the whole grid (they cross every line, and over an hour they
gather where the ground holds them: see "Limits found"); `bots` alone, each in the cell it joined less `--inset`
(no line is crossed); `bots --reach N`, each in the cell it joined and N blocks over its lines (the lines are
crossed, and a server can hold only its own bots and its neighbours' within N blocks of a line).

**How the bots walk: `bots --rise 3`.** The load client's `rise`: a walking bot goes up no more than three blocks
in one step, as it walks off no drop of more than three, so a step up can be taken back down. Without it the
ground lets a bot up everywhere and down only where a drop is short, and the bots end on the high ground and stop
travelling. On a local pair on a mesh's own hilly ground (2026-12-02, 60 bots each way, 25 minutes, free of both
cells): as the walk was, a bot ranged 140 blocks in its first five minutes and 24 in its last, 56 of 60 ended in
one of the two cells and 40 ended more than five blocks higher than they began (3 lower), with 143 crossings;
with `rise 3` it ranged 172 and 168, 39 of 60 ended in that cell, 31 ended higher and 16 lower, with 486
crossings. Off unless asked (`--rise 0` says so), so that a step can be compared with one of an earlier run.

**A role that needs a place: `bots --activity-apart ROLE --stage-box ROLE=STAGE`.** `--activity-apart` can be
given more than once, with a rate (`fluids=6`) or without (the general rate): each role apart takes its share of
the load clients, no client twice. With `--stage-box redstone=levers` the bots of the redstone role's clients are
boxed on their own server's half of the lever stage laid on a pair with that server (`stage_half`: a block inside
the room's edges and off the line, so they cross no line) and put there by their server once they have joined
(the script's `tp`). A redstone bot acts only with a lever within four blocks and nothing leads a wandering bot
to one: 596 redstone bots acted 548 times in 75 minutes on 100 servers, and 20 boxed ones acted 49 times in their
first 40 seconds on a local pair. `stage --stage levers --pairs N` with N half the grid's servers gives every
server one half.

**Stages at the ground's height, and rings whose rounds can be counted.** A stage's steps are written for a floor
at y 69. `stage --ground` lays it where the ground is: each of the pair's servers is asked how high its own half's
ground stands (nine columns, the game's own heightmap by `execute positioned over`, a marker a column, the
console's answers read from the log), and the middle answer of the eighteen is where the stage's air begins;
every y of the stage's steps, points, guard points and room moves by the difference, and the record keeps it
(`dy`, `ground`), so `--check`, `--remove` and `--watch-only` find the stage where it stands. `stage --watch`
tells each server, once the stage is laid, to log every change of the blocks the stage's own steps wait on (a
clock's lamp on each side of its line, the place the other side's piston pushes its block to), by the name
`<stage>.<west>-<east>.<owner>`: `Redstone watch <name> tick=<n> ...` with the tick the cluster counts together,
two lines a round a block. The mod's `tools/seam-rounds.py` counts the rounds from those lines. A server that
starts again forgets what it watches: `stage --stage <name> --watch-only` tells every pair of the record again.

**Fluids stored as sources: `payload --fluid-sources-only`.** `blocks.fluidSourcesOnly` in every server's config
(cks-minecraft-mod PR 61): a fluid's sources and what its flow makes or destroys are stored, the flowing blocks
are not. Refused on a jar without the switch, and `run.json` says how the run stored fluids.

**Stored edits read from CK's mark: `payload --edit-complete-through`.** `blocks.editCompleteThrough` in every
server's config (cks-minecraft-mod PR 100, off in the mod unless said): a read of stored edits asks from the mark
the Application API answers with (`completeThrough`, v2.97.0 and later), and each area is still read by the
server's own rule every half hour as a check. Refused on a jar without the switch; `run.json` says it under
`blocks`. The mod's owner asked that the next mesh sets it (2026-12-03); no mesh has run with it yet. On live CK,
`--versions-cmd <command>` has the tier's API read first: an instance that takes players and is older than
v2.97.0 refuses the payload, because on it every server is refused the field once and reads by its own rule.

**A server reads stored edits as itself: `payload --edit-server-reads`.** `blocks.editServerReads` in every
server's config (cks-minecraft-mod PR 128, off in the mod unless said): a server reads the app's stored edits
with the org token that opens its fleet session. It reads with no player on it, it reads its own ground as it
starts where the cluster's map bounds that ground (every game server of a mesh), and no neighbour reads for it.
Refused on a jar without the switch, and refused without a fleet session (`--session-mode home` or `everywhere`,
or `--cluster-json '{"fleetSession": false}'`), where the mod says the switch does nothing. The Application API
takes an org token for this read since v2.101.0: `--versions-cmd` refuses an older tier, and without it the
payload says `NOT CHECKED`. The token needs `fleet:session` and the app in its list, which nothing here checks
before the servers start. No mesh has run with it yet.

**Takes that would make a record too big: `payload --no-refuse-too-big-takes`.** The jar refuses such a take
by default since 2026-12-07 (`cluster.refuseTooBigTakes`, on; the decision of the mod's owner), and a payload
that says nothing leaves it so. The flag turns it OFF on every server, for a run that compares the two: a take
is then made, its player is told they carry too much and gives nothing until they have thrown enough down, as
until 2026-12-06. Refused on a jar without the switch. `run.json` keeps it (`config`), the payload's last line
says in capitals that takes are made, and the report says the run was a comparison.

**Any other key of the server's config: `payload --config-json`.** One JSON object of the config's sections, or
a file with one, laid over the config last: `--config-json '{"signIn": {"queueTicket": true}}'`. This is how
the `signIn.*` switches are set; they have no flags of their own, since no recipe sets them. Each key is checked
against the jar's own config classes (`ServerConfig` and the class of each section, read from the jar): a key the
jar does not have is refused, because a server ignores it and the run would say one thing and measure another;
so is a value of another kind than the key's (text where on or off belongs), because a server that cannot read
its config starts on the mod's defaults, and the mod's default environment is production. Refused too: a key
another flag sets and checks (`blocks.*` of the three flags above, `cluster.fleetSession`, `cluster.locatorBar`,
`loadAccounts`), and the tier's keys (`environment`, `environments`, `testOfflineMode`; "Another tier" below).
`run.json` keeps every key by its path (`config`: `{"signIn.queueTicket": true}`) and the payload's last line
names them. `--cluster-json` is as it was, with no such check: use it for the switches a run turns off to see
what they cost, and `--config-json` for a key whose spelling matters.

**What the servers say of the switches: `mesh.py switches --run $RUN`.** After an `up`, one line for each switch,
and the exit is 1 where a server does not run what the payload asked. It reads two things, on a local mesh from
each server's folder and otherwise over Tailscale SSH, and changes nothing:

- **Each server's log from its last start**, for the two stored-edit switches: how many servers say each is on,
  how many read their own ground as they started, how many CK refused. A server on which a switch that the
  payload asked for does nothing is named (`NOT AS ASKED`), and so is one that says a switch is on that the
  payload did not ask for.
- **The config each server wrote back as it started**, for `cluster.refuseTooBigTakes`, `signIn.early`,
  `signIn.lineMessage`, `signIn.queueTicket` and any key `--config-json` laid over. The mod writes its config
  again at every start with every key its jar knows, so the file says what that jar read, and a key that is not
  there is one the jar does not have. One line a switch: asked or not, and how many servers run it which way.
  Named as not as asked: a server that runs a key another way, or has no such key; servers that do not agree on
  a switch nobody asked for (two payloads, or two jars); a server whose log says another thing than its config
  (the mod says in its log when `signIn.early` is off and when `signIn.queueTicket` is on; of the other two it
  says nothing, and the line says so); a JVM flag of the payload that sets the switch another way
  (`--flag=-Dcrowdedkingdoms.server.refuseTooBigTakes=false` wins over the file); and a server that runs another
  `environment` than the payload wrote, which is one that could not read its config. The config holds no secret
  (the mod keeps its tokens in the environment file); only the keys named here are kept.
- **The API each server's log names** (`Crowded Kingdoms server: app ... at <origin>, identities from ...`, which
  the mod writes as it takes part in the shared world). One line: which hosts, on how many servers, and the
  host the payload was built for (`run.json`'s `origin`). Named as not as asked: a server whose log names
  another host, another tier's among them; one that names none, which has not taken part; on a payload for the
  in-memory CK, a server whose identities come from anywhere else.

`--json` adds what each server said.

**Another tier.** This tooling builds a mesh for dev, and no mesh has run anywhere else. The payload writes
`"environment": "dev"` into every server's config and nothing else of the tier: which tier's API the servers
talk to is decided by the secrets file, whose `CROWDY_API_ORIGIN` and `CROWDY_APP_ID` the mod takes before the
environment's own. The mod's `environment` then decides the rules: on `dev` a server with online-mode off takes
part in the shared world and load accounts are honoured; on `test` only with `testOfflineMode`; on production
never, since every player there is verified by Minecraft. A secrets file of another tier with this payload would
run dev's rules against that tier. So, since 2026-12-07, a payload is built only from a secrets file whose
origin is dev's:

- **What is read.** `CROWDY_API_ORIGIN`, the address, and nothing else of the file: it is read a line at a time
  as the mod reads it, only that line's value is kept, and of the three keys a server cannot start without only
  whether they have a value. The file itself is copied to the servers' `crowdy.env`, mode 600, as before. An
  error names a line by its number and never shows it. The refusal names the origin's host and nothing else.
- **What dev's origin is.** `TIER_HOSTS` in `mesh.py`: the hosts the mod itself uses for `dev`, `test` and
  `prod` when its environment file names none (`config/ServerConfig.java`, `defaultEnvironments`, read at
  `d7dbf23e` on 2026-12-07), which the platform's own table of its tiers has too, and production's bare name.
  Each payload reads the same addresses out of the jar it ships and is refused when the jar and the table
  differ, so a table gone stale is found at the payload.
- **What is refused.** Test's and production's origin, whatever is passed. An address of the platform's domain
  that the table does not have, and any other host, whatever is passed. No origin. An origin that is not a plain
  `https://host` address. A line that is not `KEY=value`; an origin line the mod would not read (`export`
  before the key); two origin lines that differ.
- **The one override: `payload --allow-loopback-origin`.** For a CK run on this machine, which is on no tier:
  it takes `localhost` or a loopback address, on a local plan only, and no other address. The in-memory CK
  (`--fake`) has no secrets file and no tier, and is as it was.
- **Where it is asked.** `mesh.py secrets-tier --secrets-env FILE` before a machine is made (the recipe's
  `vms_up`) and before the servers start (`up_mesh`); `payload` itself, before it writes anything; and after a
  start `switches` reads the API each server's log names. `run.json` keeps the host and the tier (`origin`).

A mesh as this builds it (offline-mode servers, bots that are load accounts) cannot run on production by the
mod's own rules, and on test it would need `environment` `test` and `testOfflineMode`, which `--config-json`
refuses on purpose. A mesh on test would be a change to this guard, made on purpose, with the tier named.
`managed_players.py` is held to the same rule since 2026-12-07 ("Players a run made"): it counts and deletes on
dev only, by `place_origin`, before any call and again at every request.

**Bots the sign-in line holds, and a full world.** A CrowdyCraft server signs a player in to CK while they log
in. Since Application API v2.99.0 a sign-in CK cannot take yet stands in a line, and the server turns the joining
player away with their place and when to join again; at the app's compute ceiling it tells them the shared world
is full. The game's own client shows those words and does nothing more: the player joins again by hand. Until
2026-12-06 the load client read neither. A bot told to wait joined again 2, 4, 8, 16 and 30 s later, six joins
where a player makes two, each one more sign-in for a CK that had just said it was busy, and after ten it was
closed and counted with the failed. On dev's retest of 2026-11-26 new players were told to wait from 38 joins a
second, so a ramp to 3,000 can meet the line. Now (`minecraft/cpp/CK-MC-LOAD.md`, "Turned away with words"):

- **Told to wait:** the bot stays away for the time the words name and joins again then, never sooner. It uses
  up no retry and is not closed. It is given no ticket, as a player's client is given none: the place is CK's.
- **Told the world is full:** the bot stops and is counted as told full, apart from the bots that failed. `bots
  --full-retry SECONDS` has such bots join again that much later instead. The mesh's owner chose on 2026-12-06
  that bots stop, which is the default: the players in play are then the ceiling's own number and stay there.
  With bots that come back, a run would also measure how the world refills as players leave, and would put a
  join every so many seconds for each waiting bot on a CK that is at its ceiling; nobody has asked for that.
- **What to read.** `look` and `watch --with-bots` have one line from the load clients: how many bots wait in
  the line now, how many got in after waiting and how long that took on average and at the longest, how many
  were told busy, how many were told full. `holdlog.py` has the servers' side of it under "Fleet sessions and
  sign-ins": joins held at login, joins turned away with a place (and how many players were turned away more
  than twice, which bots that wait as told are not), joins told the world is full.
- **A bot told at a join that another game of its is there.** A server lets one game of a player in at a time,
  and turns a login away with words when a game of theirs from before is still being saved there, or another
  login of theirs is still joining (the mod's PRs 141 and 144). A bot that joins again before the server is done
  with its last connection reads them: each is counted (`told_earlier_saving`, `told_still_joining`, at the end
  of that same line of `look` and `watch --with-bots`), and the bot joins again after a moment.
- **A bot told in play to join again.** A server that is moving a player to the next server holds what their
  game sends meanwhile, up to a megabyte, and disconnects a game that sends more, with words (the mod's PR 136).
  A bot that reads them is counted (`told_too_much_waiting`, at the end of that same line of `look` and `watch
  --with-bots`) and joins again after a moment, as a player would. `holdlog.py` has the servers' side under the
  joins: players disconnected for what their game left waiting, past their own bound or past the bound for all
  players. Both read 0 on a run whose bots do what the recipe gives them; above 0, the bots' own traffic was
  more than a player's.
- **Bots that leave and join again, and second windows.** Until 2026-12-08 no bot ever left, so a run put none
  of a server's work at a leaving and a joining under load: the record saved and let go, the next login's wait
  for it, the claim taken again after a late release. `bots --rejoin-rate N` has each bot close its connection
  and join again N times a minute: at once, after a second or after five; standing, within a second of a
  crossing, or in the tick after it set something down. `bots --second-rate N` has each bot open a second window
  of its own account N times a minute, as a player with two windows. Both join at the mesh's default server, as
  a player's game does (`--rejoin-at joined`: the server the bot was added to). Both are off unless set, and
  `botctl rejoin-rate N|off` and `botctl second-rate N|off` change them in a run. `look` and `watch --with-bots`
  have one more line when either was used: how many left and by which moment, how many are back, away now or
  never got back, the time from the close to play and of the join itself, and for the windows what each one and
  its first game were told. A second window that got into the world while the first game was never ended is two
  games of one account at once: it is counted apart and said loudly. `minecraft/cpp/CK-MC-LOAD.md`, "Leaving
  and joining again, and a second window".

**A look.** `mesh.py look --run $RUN --versions-cmd <command>` prints in a dozen lines what a join or a hold needs
looked at: how many play; how evenly they stand (least, middle, most, and every server more than half again over
or under the average); what each role did since the last look, with a role that did nothing while others acted
said in capitals; what the walk kept off; how many API instances the tier has and whether that changed since the
first look; what is stored a minute; the ticks of 100 ms or more. The versions command prints, among whatever
else, one line for every API instance the tier has: `api-instance <name> <status> ...` (`ReadyForClients` is one
that takes players). An instance made and taken back during a load gives players an address that then goes away
(2026-12-01), so the look counts them each time. The first look of a run folder is kept in `looks.json`.

**Reading a hold from the logs: `holdlog.py`.** `python3 minecraft/mesh/holdlog.py --run $RUN --logs <folder>
--from HH:MM:SS --to HH:MM:SS` reads every server's fetched log (`<id>.log` or `.log.gz`) and prints the window
as markdown: the two pace lines on every game server and how many kept both; every line that missed with what it
is put down to (what the meter line names, the ticks of 100 ms or more in its ten seconds with the largest part
of each, the block cache's hand-overs of a millisecond or more, seam waits and writes too short to be one tick,
the players when there were 80 or more, and what the mean tick was made of); the default server apart; the long
ticks counted and summed by cause, a server; fluids stored as sources (`feat9`); the block cache and stored
edits (the reads, CK's mark, a server's own reads and any CK refused, the rows a read left alone after an edit
with the most a server may remember, `feat11`, and edits sent again); players left standing on a closed
connection, tokens that ran out, lookups that failed; fleet sessions and sign-ins, with CK's sign-in line (joins
held at login, joins turned away with a place and how long they were told to wait, joins told the world is
full), the hubs' calls (a hub that could not start, the compute ceiling), stacks a full region left on their server's
ground and the order of the world's writes (`feat10`); the seam (let-gos with and without the neighbour's own
long tick, the head room's cuts, the warm-up); the servers by place. A group or a key an older jar does not
write is said as missing and the rest is read: a mesh may hold two jars during a roll. Since 2026-12-07 it also
prints "Players whose record was not saved": the gate's group of the meter (`feat12`, the mod's PR 122: things
stopped, items that came back, swaps not made, records encoded, and what asking cost), the players the servers'
own lines name as unsaved, and whether the payload turned the takes' switch off. And "The feature meter's
groups": which groups the servers wrote, on how many servers, and **any group this version of the tooling has no
line for, as a plain list of its keys and sums under its own name** (`watch` has the same line). The tooling
knows `feat` to `feat12`. A group beside these is one the mod added since: read the mod's
`docs/mesh-feature-meter.md`, give it a line, and add it to `KNOWN_GROUPS` in `mesh.py`. `--seam-rounds <the mod's tools/seam-rounds.py>` adds the rings' rounds, `--fleet-watch
<script>` the fleet agent's own report, `--json` writes the rows. It judges the game servers and reports the
default server apart, which the ladder's own verdict does not. Give it a window that is fixed before the hold
starts (the ladder's): two servers missed lines minutes outside the second mesh's.

**A 3 x 3: the first server with four lines.** The middle cell of a 3 x 3 has a neighbour across every side and
four more at its corners; on a 2 x 2 every server is a corner. `mesh.py layout --run $RUN` prints the plan as a
table (each server's cell, machine and ports, the server across each line and at each corner, and its place:
centre, edge or corner), `--json` the same as one object. Nine game machines and three generators:

```
python3 minecraft/mesh/mesh.py hosts --run $RUN --game-state game.json --loadgen-state loadgen.json \
        --default-on-generator --clients-in-all 9
python3 minecraft/mesh/mesh.py plan --run $RUN --name mesh9 --cols 3 --rows 3 --cell 12 --origin-chunk-x -37 \
        --origin-chunk-z 157 --hosts $RUN/hosts.txt [--keep-machines-of <the 2 x 2's mesh.json>]
python3 minecraft/mesh/mesh.py layout --run $RUN
python3 minecraft/mesh/mesh.py stage --run $RUN --stage clock --around s0101        # a ring on each of its four lines
python3 minecraft/mesh/mesh.py stage --run $RUN --stage clock --around s0104,s0107 --box glass   # several servers, each ring in a closed box
python3 minecraft/mesh/mesh.py stage --run $RUN --stage clock --check               # does every one still run?
```

- `--clients-in-all 9` puts nine load clients over the generators in runs (three a machine, one row of the grid a
  machine), named `-c0` to `-c8` in the grid's order, so client k holds the k-th server's bots.
- `--keep-machines-of` is for a grid grown from a smaller one: a server the earlier plan had keeps its machine, which
  holds its world and its block cache, and must have the same chunks; the new servers take the machines left.
- `stage --north A --south B` lays a stage across a line that runs east-west, turned: x and z change places and so do
  the directions its blocks face (the stage in a mirror along the diagonal, which dust, torches, repeaters, pistons
  and lamps do not mind). A block state it does not know how to turn (a rail's shape, a sign's rotation) is listed.
  `--around ID` lays the stage on every line of one server. Turned clocks and piston rings ran on a live 3 x 3 on
  2026-12-01. Pairs that share a server are laid one at a time: that server plays every pair's steps one after
  the other, and a ring whose second half is built after the first has settled never starts (dust laid beside an
  already powered wire over the line stayed unpowered).
- `stage --check` lays nothing and asks each pair whether the stage still runs, by the states its own steps wait for
  (a clock's lamp lit and dark, a piston's block over the line and back), each within `--check-seconds`. It exits 1
  when one stands still: read it at the start and the end of every hold. A wait that ran out counts for the pair
  whose wait it is, not for every pair of the server that logged it. Nine rings that run are asked in about 25
  seconds; each one that stands still adds its waits' limits.
- **A ring that stands still makes the next check slow.** Its waits run out one after the other on its servers'
  scripts, each for `--check-seconds`, and a server on several such pairs plays them all before anything sent after
  them: on 2026-12-01 seven still rings held the centre's script for six minutes, and steps sent for the next hold
  reached it 3 minutes 40 seconds late. Take a ring that is known to stand still out of the check (or lay it
  again) before a hold whose steps must arrive on time.
- **What stops a ring under the bots.** The guard points keep a bot's own digging, building and pouring six blocks
  from a stage's floor, and a fluid runs further: on 2026-12-01 two of five clocks were washed out in ten minutes
  of every role (wires and repeaters gone, the floor whole; lava and cobblestone in one). Ask a ring that stands
  still what is left of it, block by block, before calling it anything else.
- `bots --per-minute N` makes the pause between waves long enough that no more than N join in a minute over all the
  generators together (a player nobody has been is made at their first join, and an organization makes so many a
  minute). `bots --hazards off` and the ladder's `--hazards` (or a step's `"hazards"`) pick the load client's walk:
  `off` is the walk of the rungs before 2026-11-30, for a step that is compared with one of them.

- **Returning players do not start where they join.** A player CK has a record for is sent to the place the record
  names, so bots that played a smaller grid before all start in its cells (2026-12-01: 328 of 360 in four of nine
  cells), and the walk evens that out slowly if at all: a bot outside the box it is given stands where it is
  (`boxes --near 0` froze every such bot), and a `rally` walks straight and stops at the first drop or water.
  Read the players each server holds before a hold, and give a rung on a grown grid names nobody has used.
- `boxes` (for bots added with `--roam --process-box`) says where the bots wander: the whole grid for every load
  client, or with `--near N` (a load client a server) each client's bots within N blocks of the server they joined;
  `--near 0` keeps every bot in its own cell, with no crossing. A bot's wander turns at its box's edge, which
  spreads the bots evenly over the box, so the whole grid's box gives every server the same share but for the inset:
  kept 24 blocks from the grid's edge, a 3 x 3's centre holds 13.2% of the bots, an edge 11.6% and a corner 10.1%;
  with `--inset 8` it is 11.8, 11.3 and 10.8. Boxes grown over the lines overlap most in the middle, so `--near 96`
  puts about 60 of 360 on the centre: to compare the centre with an edge and a corner at the same load, use the
  whole grid with a small inset, and read the players each server held from the ladder's row.

`watch` and the ladder read the centre apart: `watch` prints one line by place (the centre, the edges, the corners:
lowest pace, mean tick, thread work, longest p95, players), and a ladder's `ladder.md` has a second table with the
same and `ladder.json` every server's own row. Every meter line under 19.5 ticks a second is put down to what it
names: a cache write (`feat7 cacheOnMaxUs` of a tick's length or more), an edit read (`editApplyMaxUs`, or a whole
read in the line), a save (the second the server said it saves in falls in the line; a neighbour's too), a let-go at
the seam (`feat6 seamLetGos`), a seam wait; a line that names none is unattributed. The stored-edit reads the logs
name are counted (`Loaded N block edits in area <area> (whole|since the last read): ...`, the area in any of the
four forms a jar from 2026-12-02 writes, with the reads made for a server that has no player counted apart, and
the line of the jars before it), the fleet session's gauges (`here`, `uncarried`, `idle`, `up`) are read as what is there now with the
most they were at a reading (`left` is a count), and a server that crashed, stopped or started inside a hold fails
the step. The seam is read pair by pair from its own per-neighbour lines: the share of a pair's ten-second samples in
which the first server's ticks waited for the second (`held=1`, the two in step), each way, with the median, the pair
least in step and the centre's own in the second table. A pair with no redstone over its line is not waited for and
reads 0% that way without anything being wrong; jars from 2026-12-01 count the ticks themselves at the end of that
line (`stepTicks=`, `freeTicks=`, `letGos=`), and `ladder.json`'s `seam.pairs` then has `stepTicksPct`, the share of
the ticks with something timed crossing the line that waited for the neighbour, which is the number to read. `ladder.py --judge lines` judges the pace on every meter line, not only on the readings; `--max-stuck N`
fails a step in which more than N bots were held where they stood.

**One feature off.** `payload --cluster-json '{"redstone": false}'` (or `{"blockMirror": false}`,
`{"presenceBlocks": 8}`; a file works too, and `null` leaves a key out) is laid over the config's `cluster` switches
last, as `--load-accounts-json` is over `loadAccounts`. It is for a step that turns one cross-server feature off to see
what it costs, not a setting to play on; `run.json` keeps what the servers were given.

**Stopping.** `down`, and the stop inside `up`, send a remote server the console's `stop` through its step file, wait
for the process to be gone (`down --wait`, 60 s; 90 in `up`) and only then stop the service. A SIGTERM alone ended the
server with status 143 and nothing in its log about saving. A ring laid before a restart may not run after it (a
pair whose servers stop half a minute apart loses a piston ring's moving blocks): lay rings after the last
restart, or take them down and lay them again (`stage --remove`, `stage`).

**`stage`.** A stage is a persistent build across a line: `clock`, `pistonline`, `waterfall`, `lavafall`,
`hopperline`, `levers` and `mobpen` in the mod's `tools/mesh-stages` (`--stages` names another folder; `--list`
names what is there). Each is `<name>.west` and `<name>.east`, in the language of the scenarios, written for the
line at block x = 2000, and says of itself in its first lines the room it takes (`# box: x1,y1,z1 x2,y2,z2`) and the
blocks a player's use is aimed at (`# points: x,y,z;...`, empty for all but `levers`). `stage --west <id> --east
<id>` lays it on that pair; `--pairs N` on N pairs spread over the grid's rows and columns, no server in two of
them while there are enough, and the same pairs for every stage. Every x is moved to the pair's own line and every
z, in whole chunks, to the free place nearest the middle of the pair's row: the stages all use the same box where
they are written, so a second stage on a pair goes a chunk beside the first, never on top of it (`--shift-z` names
another move; `--dry-run` prints the moved steps and sends nothing). The steps are sent to both servers and no pass
or fail is waited for; `stage` only waits until both logs say the steps were played (`--no-wait` does not) and
exits 1 if a step failed or a wait of the stage's own ran out. It prints, for each pair, the stage's points as the
load client takes them (`activity-points redstone x,y,z;x,y,z`; `--points-role` names another role), and keeps
them in `<run>/stages/<name>.json`, which `bots` and the ladder read. The record also holds guard points, eight
blocks apart over the stage's floor: sent with the others (under `blocks`, a role that clicks nothing), they keep
the bots from digging a stage up or pouring into it. A stage that says nothing of itself is placed
by the places its steps name and gets its levers and buttons as points; `--points role=regex` gives a role the
blocks whose id matches as well. `stage --remove` takes a stage back from where it was laid: with the stage's own
`<name>.remove.west` and `.remove.east`, and for a stage without them by setting every block it set that is not
floor (stone, smooth stone, dirt and the like) to air, last built first. What a machine moved or something summoned
is not taken back that second way, and it says so.

**`ladder.py`.** Run it once the servers are up and the bots have joined. The steps, in order:

| Step | The bots |
| --- | --- |
| `flying` | `altitude <the payload's flyAtY, or 210>`, `activity off`: the baseline of 2026-11-25 |
| `ground` | `altitude off`, `activity off` |
| `blocks` | `activity blocks=0.2`: a fifth of the bots dig and build |
| `fluids` | `activity fluids=0.2`: a fifth pour water and lava and take it up |
| `redstone` | `activity redstone=0.2`: a fifth use the stages' levers and buttons and lay dust; needs a stage with points (`levers`) |
| `mobs` | `activity mobs=0.2`: a fifth hit mobs |
| `all` | `activity blocks=0.2,fluids=0.2,redstone=0.2,mobs=0.2,items=0.2`: every role at once, items dropped and picked up too |

`--share` (0.2) is the part of the bots each role of a step gets, so the last step is the steps before it added
together; five roles never get more than a fifth each, since the shares come to 1 at most. A bot acts only on the
ground, and with what its kit gives it.

Each step sends its lines to every load client (with `activity-rate`, `--rate`, 12 actions a minute for a bot with
a role; `--flow` for `activity-flow`; and in a step that acts every place the stages named, the points to click
and the floors to keep off), waits `--settle` seconds (60), then holds `--hold` minutes (10) and reads the mesh
every `--every` seconds (30): one JSON object a reading in `<run>/ladder/<name>/samples/<step>.jsonl`, the same
object `watch --out --with-bots` writes. Then it writes the step's row to `steps/<step>.json` and the whole table
to `ladder.md` and `ladder.json`.

- **A row:** when; players in play (least to most over the readings); crossings; bots that joined again; the lowest
  TPS of any server in any reading; the whole tick's p95 as the median over servers (least to most) and the worst
  server; readings with a server at or over 50 ms; the servers' sign-ins; what the step added to the fleet
  session's counters and what the features did in it; the bots' actions taken and refused.
- **Pass or fail:** every server at 19.5 TPS or more and under 50 ms p95 in every reading, and under 1% of the
  bots out of play at any reading (`--min-tps`, `--max-p95`, `--max-disconnected`). A server with no meter line in
  a reading, and a step whose bots could not be read, do not pass. The row says which line failed and by how much.
  The lines are judged on the readings, as on 2026-11-25; the ladder also reads every meter line between two
  readings (one every ten seconds a server), and when one of them was lower or longer than any reading, a note
  under the table says so (`lowestTpsAnyLine`, `p95WorstAnyLine` in the row).
- **The platform under it:** with `--versions-cmd <command>` the platform's versions and service start times are
  read at each step's start and end and kept in the row. A step whose two readings differ (a service was rolled,
  or the command failed) is marked `rolled`, does not pass, and is run again at once (`--roll-repeats`, 1); a step
  still marked is run again the next time the ladder is started.
- **The bots must keep playing:** CK ends a realtime session after 15 minutes without gameplay input (the app's
  idle timeout), so a step whose bots would stand still that long needs them moving, or the app's timeout set to 0
  for the run and put back.
- **Resuming:** a step with a result is not run again. Start the same command again after a stop and it goes on
  with the first step without one. `--redo a,b` runs steps again, `--from <step>` that step and those after it,
  `--steps a,b` only those. The readings of a step that is run again are kept under another name.
- **One at a time:** `<run>/ladder.lock` holds the running ladder's process. A second one exits 3 and sends
  nothing. A lock left by a process of this machine that no longer runs is taken over.
- **A step that cannot be measured is not run:** a load client that answers `err` to an activity line, or a step
  that wants places (`redstone`) when no stage is laid, stops the ladder with exit 2 (`--allow-no-points` runs
  the step without places). The flying and ground steps run on a load client without activities.
- **A scenario during the hold:** `--scenario <name> --scenario-pair WEST,EAST --scenario-names Sa,Sb,...` plays
  one of the mod's scenarios on that pair in every step (a name prefix a step: a test player's name is used once),
  with `--strict` unless `--no-strict`. A scenario that does not pass fails the step.
- **Other steps:** `--steps-file <file.json>` is a list of `{"name", "what", "altitude", "roles" (each gets
  `--share`) or "activity" (as the load client takes it), "rate", "flow", "points", "hold", "settle", "lines"}`.
  `--dry-run` prints what each step would send.
- **Redstone needs bots near levers.** A redstone bot clicks the points in its reach (four blocks) and nothing
  else of a stage. On a local pair with one `levers` stage and six redstone bots roaming, none came into reach in
  ninety seconds (`act_skipped_no_target`): lay `levers` on many pairs (`--pairs`) before the redstone step.

The ladder is walked at 4, 10 and 101 servers: each size is a plan and a run folder of its own, and the label says
which. The session modes are compared at the baseline: make the payload with `--session-mode home`, run
`ladder.py --name home --steps flying`, make it again with `--session-mode fleet`, `up`, let the bots join, and run
the whole ladder. Each row keeps the label, mode and jar it was measured on, and the table says when a row's differ
from the run folder's.

## What the numbers mean

`watch` reads the server mod's meter (`-Dcrowdedkingdoms.server.meter=true`, which `payload` sets): ticks a second and
the whole tick's time, from the start of a server tick to the end of the mod's end-of-tick work. The game's own tick
time ends before Fabric's end-of-tick handlers, so it leaves out most of what the mod does; do not use it.

`watch` ends with two lines of sums. The second is the servers' sign-ins to CK since each started (the mod's
`signin[...]` on the meter line, from the build that waits and resends): sent, let in, told to wait
(`PLATFORM_BUSY`), let in after a wait, given up on, sessions that did not open, and the least and most
`retryAfterMs` CK named. They are totals, so a step's numbers are the difference of two readings; a server that
restarts starts again from zero. `--json` rows carry the same under `signin`.

The meter line (one every ten seconds) ends in groups, `name[key=number ...]`, and `watch` reads every one of them
the same way, so a group or a key the mod adds later needs no change here, and an older jar simply has fewer. Two
kinds have lines of their own in the summary:

- **`fleet[...]`, the fleet session, since the server started:** `carried` (players it carries now), `carries`
  (asked), `carryOk`, `carryFailed`, `released` (players another server took over), `moved` (times the session was
  placed on a realtime server again), `refreshes`, `carryMsP50` and `carryMsP99`, `tableFull`, `notPresent`,
  `recarried`, `tokenRefreshes`, `hubCalls`, `apiCalls` (this server's calls to CK's API for sessions and sign-ins:
  a crossing adds none) and `gqlCalls` (what its features asked as players). The line gives each count added up
  over the servers, and each percentile as the median over servers and the worst server. From the mod's jar of
  2026-12-06 the group ends with `sendsDeferred`, `sendsFailed` and `messagesDropped`, what the session's socket
  did not take: `watch` adds them up as it does any count, and the hold's report (`holdlog.py`) gives them a line
  of their own with the servers that failed a send. `sendsFailed` and `messagesDropped` should read 0.
- **`feat[...]`, `feat2[...]`, `feat3[...]`, what the game's features did across lines, in that one ten-second
  line:** block changes and the block mirror's edits and bytes, the redstone seam's waits, fluids, pistons, mobs,
  items and falling blocks over a line, hub mailbox calls, and what the server holds. The key says what it is: one
  ending `Now` is what is there as the line is written, `Us` or `Ms` a time spent, `MaxUs` the longest single one,
  anything else a count. The mod's `docs/mesh-feature-meter.md` has every key, and its `tools/meter-report.py`
  adds a log's lines up. The summary gives what moved, the largest first, as `key=sum(server with the most:its
  share)`, times in milliseconds.

Because the feature groups are of one line each, every line counts: `watch --every` and the ladder read each
server's log from where the reading before ended and add the lines up (`interval` in a row: how many lines, the
lowest TPS and longest p95 of any of them, and the feature groups summed; a `MaxUs` is the longest, a `Now` the
last). A single `watch` has no reading before it and counts each log's last line only. The sign-ins and the fleet
group count since each server started: a step's numbers are the difference of two readings, which the ladder works
out. A server with no meter line for 45 seconds is "no meter line", not its last one. `kind()` in `mesh.py` is
where all of this is said, should a key be read otherwise.

**Judge a step on ticks a second and on `busy`, not on the tick's time alone.** The game handles every player's
packets before each tick, outside what the tick's time counts, and runs other threads' tasks between ticks. With
players on the ground that is a fifth to a quarter of the server thread's work: 3.5 ms beside a 14.4 ms tick at 40 a
server on 2026-11-30, and the locator bar alone was 1.9 ms of it. A jar whose meter has `feat5[packetUs taskUs ...]`
gives both, and an `interval` then carries `avg` (the lines' mean tick), `packetMs`, `taskMs` and `busy` (the three
added: the thread's work a tick; a line is 200 ticks, however long they took). A ladder row has `tickMsMean`,
`busyMs` (the servers' mean and the worst server) and `packetMs`, and its table shows `busy` and, beside the lowest
reading, the lowest ten-second line: a 30-second reading can miss a line at 17.7. An older jar has no `busy`.

`watch --json` prints one line of rows a sample; each row has the columns, each group's text (`parts`, `sent`,
`link`, `signin`), `groups` (every group's numbers by name, from the last line) and `interval`. `watch --out
<file.jsonl>` adds one JSON object a sample to a file (the time, the run's label, every server's row, the sums,
with `--with-bots` the generators' `stats` added up, with `--versions-cmd` the platform's versions when they were
read), so a run's record is a file and not what scrolled past. `--every <seconds>` samples again until stopped, or
`--samples <n>` times.

`botctl --sum stats` adds up the generators. `play` counts clients in the play state; `closed` are bots the servers
refused at login (they are not retried); `rejoins` counts bots that lost their connection and joined again;
`crossings` counts changes of the server a bot is played on. `act_<role>_sent`, `_ok` and `_refused` count a role's
actions asked of the server, taken and refused, and `act_skipped_no_item` the actions a bot did not try for want of
the item.

## Scenarios on a live mesh

```
python3 minecraft/mesh/scenario.py --run $RUN --tests <mod>/tools/cluster-tests --scenario blocks \
        --west s0204 --east s0205 --names Sd --client-script <mod>/tools/vanilla-client.sh
```

A scenario's stage is at a z of its own, so the pair is the one whose row holds it: on the 10 x 10 plan above, rows
1 to 4 of columns 4 and 5 (`s0104`/`s0105` to `west`/`east`). A stage outside the grid is moved into a pair's row
with `--shift-z <blocks>` (every z in the steps moves; `--dry-run` prints the moved steps and any step with a
coordinate it did not know how to move). Giving `west` and `east` a second range out there instead did not work:
nothing crossed the line between two servers' second ranges. What to know before trusting a result:

- **Fresh names** (`--names Sd`: Tester1 plays as Sd1; or one by one, `--names Tester1=Cam3,Tester2=Cam4`). A new player starts in the chunks of the server they first
  join, which is where every scenario expects its players. Test players' records persist in CK, and scenarios end by
  sending them to 0, 0, the default server's land on a mesh; the runner sends them to the west server's middle
  instead. The names must be on the whitelist (`payload --players`).
- **The scripts' own clients** (`client Tester1 25599`) connect to the server's own port 25599 or 25600. Run a
  forwarder for each on both servers of the pair (`socat TCP-LISTEN:25599,bind=127.0.0.1,fork,reuseaddr
  TCP:<west address>:25565`, and 25600 to the east server).
- **One at a time.** Scenarios share the test players' clients on the machine that runs them, and a server plays its
  step file in order. A scenario that does not finish is aborted (the mod's script takes an `abort` line); the
  cleanup at its end goes with it, so put back any cluster-wide rule it changed (`spawn_mobs`, `mob_griefing`,
  the time).
- **A name is used once.** A used player keeps its place in CK, and a script's own client of that name stays in the
  server's process until it restarts, so the next scenario's `?client` is never met. Whitelist more names than
  scenarios times four.
- **Only a wait that ran out is a miss**, as in the mod's own runner. A step that "failed" (a tp of a player who is
  not on that server yet) is how some scenarios mark time; the result counts them as `stepsThatFailed` and lists
  them as `failedSteps`. **`--strict` makes them a fail** and the exit 1: a step that failed, a step the server does
  not know and a forceload whose chunks did not load. The ladder plays its scenarios strict.
- **An earlier run cannot fire into this one.** A server remembers how many lines of its step file it has read,
  plays what comes after, and reads the file from the top when it starts. Before a run each server of the pair is
  sent `abort` (it drops what it has not played) and, once its log says so, its step file is written again as that
  many empty lines. `--no-isolate` leaves the file alone. Nothing else may write to the pair's step files meanwhile
  (a `say`, a `stage`): the runner stops if the file changed under it.
- **A game client is waited for.** In a scenario with a `note client`, the steps after that note are held on both
  sides until the server's log says the client's player logged in (`--client-seconds`, 240, then the run is a
  fail); a cross, and the other side's wait for it, would otherwise start while the game is still opening.
  `--no-hold` sends everything at once.
- **A local mesh works too**: its servers' logs and step files are read in the run folder.
- **Steps a mesh cannot meet** are dropped by name (`--drop '^\?relays'`: "exactly one relay on this server").
- **Scenarios that restart a server** (`rules`) are refused. `sleep` needs half the world's players in bed.
- **Do not change the load while a scenario plays.** A crowd called to one corner, or the bots' speed raised, made
  scenarios fail that pass otherwise.

## Filming

`meshcam/build.sh` compiles the camera mod with javac against the 26.3 client jar (the game ships unobfuscated);
`meshcam/client.sh <name> <server address>` starts the stock client under Fabric with it. The mod writes the game's
own frames, so it works with the Mac's screen locked, when nothing outside the game can capture the window or send
it a key. It plays a script from `<game folder>/meshcam/control.txt` (`MeshCam.java` lists the steps) and writes the
game's frames a second to `stats.csv` every second.

```
printf 'f3 on\nrec flyover 50\nfly 2260 214 0 -90 6 48\n' > <game folder>/meshcam/control.txt
ffmpeg -framerate 20 -i <game folder>/meshcam/flyover/%05d.png -c:v libx264 -pix_fmt yuv420p out.mp4
```

Frames are written once a game tick, so the movie is 20 frames a second whatever the game's frame rate; the frame
rate is in `stats.csv` and on the F3 overlay in the frames.

With the screen unlocked, `meshcam/wall.py` films several clients at once at the screen's own rate. It needs the
Mac's Accessibility and Screen Recording permissions for the program that runs it, and `ffmpeg`.

```
python3 minecraft/mesh/meshcam/wall.py place  --names Cam1,Cam2,Cam3,Cam4      # a 2 by 2 wall of 1920x1080 windows, centred
python3 minecraft/mesh/meshcam/wall.py record --names Cam1,Cam2,Cam3,Cam4 --seconds 120 --out <take>
python3 minecraft/mesh/meshcam/wall.py split  <take>                           # one movie a window, cut from the take
```

`record` brings each window to the front first (anything over a game window is in the movie), captures the screen at
60 frames a second cropped to the wall (the hardware H.264 encoder refuses a frame 5,120 wide) and writes
`<take>.mp4` and `<take>.json` (when it began, UTC, and where each window is). `window.swift` moves and raises the
windows through Accessibility; it is compiled on first use into `meshcam/build/`. Each client still plays its own
`control.txt`, so a take is scripted the same way: `fly`, `walk`, `turn`, `hold tab`, `cmd tp @s ...`, `respawn`.
Four clients at 1920 by 1080 on a Mac Studio ran at 118 to 120 frames a second each while recording. Things that
spoiled takes: dusk (a day is 20 minutes; `time set` first), a survival camera drowned where its record left it
(`respawn`, then `cmd tp`), and a walker that drifted off its path (`cmd tp` back to the middle before each walk).

## Players a run made

A run that signs in players CK has never seen (a fresh `CROWDY_ID_PEPPER`) leaves them in the organization. Note the
time before the first joins, then:

```
python3 minecraft/mesh/managed_players.py count  --secrets-env <file> --org <organization id> --since <ISO time> [--until <ISO time>]
python3 minecraft/mesh/managed_players.py delete --secrets-env <file> --org <organization id> --since <ISO time> --until <ISO time> --tier dev --yes
```

**It counts and deletes on dev only.** A deletion on the wrong tier destroys accounts, so the tool places the
secrets file's API origin on a tier before it asks anything, by the rule a payload is held to (`mesh.py`'s
`read_secrets` and `place_origin`; "Another tier" above): dev's origin is taken; test's and production's are
refused whatever is passed, and so are a host that cannot be placed, a file with no origin and a file with a line
that is not `KEY=value`. `--allow-loopback-origin` takes a CK on this machine, which is on no tier. The rule is
asked again where each request is made, so a runner that calls `delete_bulk` with an origin of its own is held to
it too, and a redirect is not followed: the org token goes to the origin that was placed and nowhere else.

- **What a count says first:** `on dev (ck.dev.crowdedkingdoms.com), organization <id>: N of the organization's
  M managed players were made from ... to ...`.
- **What a delete needs:** `--tier`, which must be the tier that line named, and `--yes`. With either missing it
  deletes nothing and says which to pass. A `--tier` that is not the file's tier is refused before anything is
  read. Before its first call it says `deleting N managed player(s) of organization <id> on dev (<host>)`.
- **The token.** The tool reads the origin and the org token from the file and keeps no other value. The token is
  the bearer of its requests. It is not printed, logged, put in an error or written to a file, and the tool
  writes no file.
- **A runner of your own** that imports the tool, as the deletion of 2026-12-06 did (`secrets(path)`, then
  `delete_bulk(origin, token, org, ids, ...)`), runs as it did on dev's origin. On any other origin `delete_bulk`
  raises before a call is made. Its first line to `say` is the one above: do not swallow it.

It lists the organization's players with the org token (`players:manage`), keeps those made in the range and
deletes them through `deleteManagedPlayers(input: { orgId, externalIds })`, 100 a call (`--batch`), one call after
another and no faster than `--rate` players a second (100). The answer names each player `DELETED`, `NOT_FOUND`
(already gone: a call is safe to send again) or `LEGAL_HOLD` (kept as it was), and the last line counts them. When
CK says it is busy (`PLATFORM_BUSY`) it has deleted nothing of that call: the tool waits the `retryAfterMs` CK named
and sends the same call again. An API without the bulk mutation (before Application API v2.90.0) is asked one
`deleteManagedPlayer` a player instead, as before (about 3 a second on dev, a quarter of an hour for 3,000);
`--single` asks for that, `--single-rate` is its ceiling. `count` again says what is left.

**Whose players they are.** An external id is a keyed hash of the Minecraft id, so a player's name cannot be read
from it. The tool goes by when a player was made; to tell one test's players from another's in the same
organization, derive the ids again from the names and the pepper the test used. Delete what a test made and
nothing else: an organization can hold other tests' players (dev's held 100 of another load test in December).

**What a deletion does on the tier.** The players leave the organization's count at once. The API's erasure
worker comes to each within a round (two and a half minutes on dev at 4,600 rows waiting); the app's manager then
asks every hub of the app, and the players' own hubs go. An account's erasure stays open while any app of the
organization holds stored state of a node type it no longer deploys (CK's rule): on dev none of the
organization's erasures closed from 2026-11-26 to 2026-12-04 for that reason, behind an app that is not the
mesh's, until CK removed that state. Read what waits before deleting by the thousand, and say what you found.

**A deletion by the thousand, measured** (dev, 2026-12-06, 12,082 players in fourteen batches, about 10,000 hubs
in the app at the start). Delete in batches and begin the next only when every erasure of the one before is done:
a batch of 1,000 closed in 339 to 435 s, an erasure in 81 to 826 s (the middle one 328 s). For such a batch the
app's hubs were asked within 51 to 83 s and done by 83 to 179 s; in that pass the two hub hosts stood at 3 to 4.4
of 8 cores for about two and a half minutes. The API answered a small read in 0.20 to 0.52 s throughout, and
servers of the mesh ran live pairs on the tier meanwhile. **Start a batch in a minute's first seconds and keep it
shorter than the minute** (1,000 at 50 a second is 19 s): once, a call in flight when the erasures were first
asked of the apps was refused for 32 players ("the account row is not deleted"), and that app's part of the batch
then went one account at a time for eleven minutes before the rest was taken at once. Nothing was lost; it closed
by itself.

## Rows a run stored

Every edit a player makes is a row of the app, and every server reads the rows back as its ground. Count them
before a run and after (`voxelUpdateCount(input: { appId })` answers `edits`, `chunks` and `newestCreatedAt`). To
start an app from clean ground, with no server running:

```
mutation { deleteVoxelUpdates(input: { appId: "<app>", everything: true, dryRun: true }) { dryRun edits chunks complete } }
mutation { deleteVoxelUpdates(input: { appId: "<app>", everything: true, dryRun: false }) { dryRun edits chunks complete } }
```

Both calls want an app token of an account that manages the app (`mintAppToken` with an admin's session); a
session itself is refused `SCOPE_MISSING`. The removal works for up to 15 seconds a call: send it again until
`complete` is true, then count. On dev 2,021,292 rows went in 11 calls of about 15 s (2026-12-03), the API
answering other reads in under 0.3 s meanwhile. It cannot be undone. A server is not told of a removal, so a world
or block cache kept from before it holds edits CK no longer has: start those servers fresh (`up --fresh`).

## Limits found

- About 30 to 45 wandering players a server (c3-8) keeps every server at 20 ticks a second. **A crowd called to a
  corner where four servers meet does not hold**: with 72 to 111 players on each of the four, two fell to 7 and 11
  ticks a second, their players timed out and joined again, and the burst of sign-ins slowed CK for everyone.
- CK's dev tier took 12 sign-ins a second. Its service that runs hubs needed two settings changed to carry 3,000
  players' hubs (the platform team's handoff of 2026-11-25 has them). On dev's next versions (Application API
  v2.88.0, ck-exec 0.24.0) the same run passed with nothing changed by hand, and a sign-in at every crossing held
  3,012 players once the server waited as CK said.
- **A crowd in the middle of one cell holds to about 100**: a server ran 20 ticks a second with 105 players in an
  80-block square, 12.3 with 118 and 3.4 with 135, and then the whole mesh joined again. Stop the bots before the next run: their
  records all name that server, and the next ramp's first players are all sent there.
- **On the ground a server holds fewer players than in the air** (2026-11-29, 2 x 2 c3-8 servers, 12-chunk cells, the
  mod's feature-meter build, home sessions). At 40 a server the whole tick was 8.9 ms flying at y 210, 14.3 to 16.4 ms
  wandering on the ground and 9.9 ms on the ground with every mob removed: the difference is the mobs that live
  around players on the ground (about 520 on the four servers and 690 copies of them across the lines, against 130 and
  130), ticked by the game and walked by every player's move. With blocks, fluids, mob hits and items a fifth each,
  20 a server held 20 ticks a second, 40 did not (16.1) and 60 fell apart (4.3); flying, 40 held, 60 dipped to 18.2
  and 80 fell to 8.3. One player alone costs their server about 1.3 ms wherever they stand.
- **Every server saves at the same second when all were started together**, and through the redstone seam each waits
  for the others' long tick: a meter line of 19.1 to 19.5 TPS every five minutes at 40 ground players a server. With
  `cluster.redstone` off the same load reads 19.7.
- **A lever or a button on dust that crosses a line can stop its server for 3 to 5 s, and dust laid beside it for a
  minute** (2026-11-29, the mod's feature-meter build): `Too many chained neighbor updates`, then the watchdog. **Fixed
  in the mod's build of 2026-11-30** (its redstone fix): 40 bots laying dust on a lever stage and on the piston ring
  for ten minutes each, away from their home servers, cut no chain and stalled nothing. Dust can be in the kit again.
- **A redstone ring across a line (the `clock` and `pistonline` stages) stops when bots lay dust across it**: dust
  that joins the ring's two lines shorts it, as it would on one server (2026-11-30: with the bots' dust set to air
  both rings ran again at once). A step with the `redstone` role and dust in the kit therefore leaves the rings
  still or rewired: take them down and lay them again (`stage --remove`, then `stage`) before a step that needs them,
  and read `seamTimed` and `pistonMoves` with every step. On the build of 2026-11-30 both rings start by themselves
  after a restart; on the build of 2026-11-29 they stood until laid again, and stopped at a seam slip.
- A server ended by the watchdog is started again by systemd and plays its whole step file again: every stage step
  since the last `up`.
- Bots that can be hurt die about once a minute each, and not by mobs: they walk by the heightmap, over lava and off
  cliffs. A run with `--vulnerable` measures dying.
- A bot that joins a flying payload from a record on the ground can be held there by the server (one was sent 17,294
  positions at the same spot); a few such bots keep some hundred mobs alive under a flying crowd.
- On home sessions a bot's plain item drop was refused away from the server it joined (`Shared drop refused:
  NO_SESSION`, 2026-11-29): the `items` role's refusals there were the session mode's, not the load's. The build of
  2026-11-30 refused none (0 such lines in seven hours).
- **What the second ground ladder on the cloud found** (2026-11-30, the same four c3-8 servers, the mod's build with
  the redstone fix, the tracking-range change and `feat4`/`feat5`; home sessions; 40 a server unless said; `busy` is
  the server thread's work a tick):
  - The game's locator bar costs a quarter of the thread: ground wander read 18.0 ms busy with it on, 13.4 with
    `gamerule locator_bar false` (set on every server's console; it is kept in the world, so set it back), 18.2 on
    again. The mod's tracking-range change is worth 1.7 ms of the players' packets (busy 18.6 on, 20.2 off, 18.7 on).
  - Standing by a line costs the host nothing; the neighbour's players standing by it do. 40 of its own mid-cell:
    12.7 ms busy. The same with 40 of the neighbour's players within 18 blocks of the line: 3 to 6 ms more. Both
    sides on the line: 20.4. More than half of that is the locator bar's work over the neighbour's players: with the
    bar off, mid-cell read 8.3 and both sides on the line 12.1. `presenceBlocks` 8 changes none of it (18.3 with
    the players 10 to 18 blocks from the line and two thirds of the ghosts gone).
  - Starting the servers some time apart does not smooth the saves: each server's save (one tick of 100 to 240 ms
    every five minutes) makes its ring neighbour wait 100 ms three ticks running, whenever it falls. Started together
    there is one such event a pair every five minutes, started 75 s apart two. With no ring running across a line no
    server waits, and 60 a server wandering held 19.6 for 13 minutes.
  - The climb with all five roles, the bar off: 20 a server held (9.0 ms a tick), 30 and 40 dipped to 18.9 and 19.0
    at a save (12.4 and 17.8 ms), 50 read 24.4 ms and 18.0, 60 read 36.6 ms and 14.3 with every bot still in play.
  - The mobs around players on the ground are as many at noon as at midnight (505 on the four servers both times).
  - A baseline measured after the roles have run reads 3 ms higher than before them on the same uptime (items,
    fluids, dug ground): compare steps in the order they ran, and never across a restart.
- **100 servers and 3,000 players in normal play (2026-12-01, 10 x 10, c3-8, fleet sessions, every role a fifth of
  the bots).** In 45 minutes no game server had a meter line under 19.5 ticks a second and no server stopped; five
  had a line at p95 50 ms or over, three of them with 70 to 95 players where the plan had 30. What that run taught
  these tools:
  - **A stage the bots must not take apart goes in a box**: `stage --box glass`. Guard points keep a bot's own
    pour six blocks off, and a flow runs further: open rings were washed out in the nine-server check, and 73
    boxed rings all ran at the end here, dry.
  - **Join once.** `bots` asks the load clients what they hold and adds nothing unless it is what the join
    expects (`--beside N`, 0 unless said); a join in parts says how many are there to stay.
  - **A role's own rate is `--activity-apart ROLE=RATE`** (a step's `"apart": {"role": rate}` in the ladder): the
    load client has one rate for all its bots, so the role's share of the load clients hold only that role.
  - **Cutting the fluids rate does not cut the stored rows in step with it.** A bot that pours every five minutes
    leaves each pour lying that long, and on a slope it runs on: about 9 rows a fluid action at 12 a minute, 23
    at 1.2, 42 at 0.1 to 0.4 on hilly ground. Fewer fluids bots cut the rows; a lower rate cuts the pours.
  - **On ground nobody has dug a blocks bot acts 8.5 times a minute**, against once on ground dug over in earlier
    runs. Rows are written only while a role acts.
  - **The redstone role needs stages in reach, at the height of the ground**: 596 redstone bots acted 548 times
    in 75 minutes with 52 lever stages on 100 cells. A stage was laid at one height (y 70) whatever the ground is.
    Of the 24 lever stages a sampled bot walked over, the ground was within three blocks of the levers at 11 and
    12 to 104 blocks above them at 13. Nothing leads a redstone bot to a lever: it acts when its walk passes
    within four blocks of one. Since 2026-12-02: `stage --ground`, and `bots --stage-box redstone=levers`.
  - **Bots that roam the whole grid gather on high ground.** A walking bot rises onto any ground ahead of it and
    walks off no drop of more than three blocks, so the ground lets it up and not down. Of 462 bots whose
    journals were kept, 348 ended more than five blocks higher than they began and 31 lower; in their first ten
    minutes of walking they ranged 72 blocks (the median) and in their last ten 19. 30 a cell at the join were 1
    to 95 a cell an hour later, still spreading, and the carries a minute outside the token refreshes fell from
    about 370 to about 220. `bots --reach N` (without `--roam`) keeps each bot to the cell it joined and N blocks
    over its lines: it still crosses them, and no server fills from far cells or empties into them. The walk is
    not changed by that: a bot still ends on the high ground of its own box. `bots --rise 3` changes the walk
    (above, "How the bots walk"): use both.
  - **`pregen --remove` lets every forced chunk go, the stages' too.** Make the chunks before the stages are laid,
    or force the stages' chunks again afterwards.
  - **Servers of a pair that stop half a minute apart lose a piston ring's moving blocks** (`up` puts the payload
    on one machine after another). Lay piston rings after the last restart, and ask every ring before the bots.
  - **Ubuntu's own upgrade run can hold apt on a new machine for half an hour.** Install Java and the build tools
    ahead; `sudo systemctl stop --no-block apt-daily-upgrade.service` ends the run between packages.
  - **The default server is the first to run out**: with no player it ran a 43 ms tick at 101 servers, 19 to 21
    ms of it mob spawning over the 18,000 chunks it keeps for the 400 to 500 players in sight of a 10 x 10
    grid's edge. Around a 3 x 3 it kept 5,260 chunks and ran 15 ms: the tick goes with the grid's edge, not with
    the machine it shares (the first generator was 57% busy with it and six load clients, 31% with the clients
    alone). The ladder counts it with the others; judge the game servers apart.
  - **`Could not resolve hostname` on a server is first a question about the tier's API instances, not about the
    machine's resolver.** An app token names the API instance its player's calls go to, and the server uses that
    name for the token's life. Dev made a third instance while 3,000 players joined and took it back, name and
    all, 27 minutes later; the tenth of the players who had been given it failed every read and every token
    refresh (tried again each 10 s) until their tokens ran out, then were signed in again. A versions helper
    must list every API instance the tier has, not two by name.
- **The same mesh on the mod's fixes (2026-12-02, jar `integration/mesh-load-r5` at 1ddaed1, fluids stored as
  sources, the recipe of "How to run a mesh again").** All 3,000 players stayed in play through the 45 minutes:
  none closed, none joined again, nobody lost at a handoff, no server stopped. 97 of the 100 game servers kept
  both pace lines; three had lines at p95 50.1 to 54.0 ms (seven lines in all) and none had a line under 19.5.
  6,042 token refreshes, none failed. What it showed these tools:
  - **The three servers that missed held two and a half to three and a half times the middle server's mobs**
    (201 to 306 against 86) at 36 to 41 players, and their lines also named seam waits. A server with 55 players
    and 25 mobs kept both lines. Read `mobsNow` beside the players.
  - **The spread held far better and not flat**: 30 a server at the join, 16 to 64 at the hold's end
    (deviation 8.7, against 17.4 and 1 to 95 the day before).
  - **The redstone role acts when its bots stand on levers**: 9,410 actions, against 548.
  - **One rate from the join to the stop**: 540,958 rows added where 620,000 were reckoned; in the hold 160,942
    rows stored for fluids and 1,613,380 flowing blocks not stored.
  - **The first minute after a join is the servers' first reads.** Every line that missed in the join fell in
    its first ten seconds. In the first two minutes servers read 1.2 million rows for neighbours that had no
    player yet (the mod's servers wait before such a read since its PR 87).
  - **The default server ran over 50 ms all through, as before.** It ran with mob spawning on (above). Its
    spikes were the block mirror's hash round over 100 neighbours (the mod's PR 80).
  - **A hub that cannot start is not seen from the servers' pace.** The app's `names` hub had not started on
    the tier for a day; 46,431 calls were refused and every player still joined and crossed. Read
    `execInstances(appId, heldBack: true)` before a run.
  - **`holdlog.py` read the hold**, and `mesh-2026-12-02/bin/seamdir.py` the seam by direction: 92.9% of ticks
    in step at the middle ring direction, 12 of 74 under half; 73.5% of 139,551 ring rounds exactly 56 ticks.
- **What each role stores once fluids are stored as sources and the redstone bots stand on their stages
  (2026-12-02, a local pair on a mesh's own ground, in-memory CK; `voxOut`, the edits sent to CK):**
  - Blocks: 10 to 11 a bot a minute at 12 actions a minute on new ground, 1.2 an action that took.
  - Fluids: 73 a bot a minute at 12, 29 at 2, 8 at 0.5. For each action that took: 4.4, 9.9 and 11.1. A pour
    that lies longer makes and destroys more (cobblestone and stone where water meets lava, a row of air for
    each snow layer or plant it takes), up to about 11; the flowing blocks, 23 an action at 12, are not stored.
  - **Redstone: 207 a bot a minute at 12 and 25 at 1, about 28 for each action sent** (the lever, its dust on
    both sides of the line and the lamp; a button twice). The role stored next to nothing before, because its
    bots stood nowhere near a lever.
  - Five roles a fifth each at 12 are 46 a bot a minute: 139,000 a minute at 3,000 players, where a
    nine-server check sent 19,560 a minute and a full mesh 11,500 (which added 0.49 rows a write). Give the
    fluids and the redstone rates of their own (`--activity-apart fluids=1 --activity-apart redstone=0.25`)
    and reckon the edits before the join; `look` says what is sent a minute.
  - **Mob spawning cannot be switched off on the default server alone with a game rule.** On one local server
    `gamerule spawn_mobs false` took half of the default's spawning phase and a third of its tick. On a cluster a
    rule set on one server is every server's: set on the default, it switched spawning off on all 101
    (2026-12-02).
- **Look for bots that are stuck before believing put-backs.** Two of 160 stood walled in at one spot for the whole
  of 2026-11-30 and were sent a position at nearly every move: `feat4[putBacks]` read 13 a second on the grid
  wandering and 35 standing, all of it theirs (0 with the 80 bots that did not include them). Count ` at ` lines a
  bot in the load clients' journals; two names had 220,000 each and the next 848.
- A meter line is 200 ticks, not ten seconds: a time added up over lines is divided by 200 a line, or a server that
  is behind reads too high (the first ladder's figures for its collapsed steps were up to twice too high on the
  slowest server).
- Start a sampling loop as its own background command. One started inside a command that ends is killed with it.
- On 2026-11-25 the bots flew above the clouds and could not be hurt (`loadAccounts` in the server's config): those
  runs measured servers with mob spawning on, not players fighting mobs. `payload --ground` and the ladder's steps
  are for that.

## Dynamic meshing (`--dynamic`)

`mesh.py`, `holdlog.py`, and `ck-mc-load` (upgraded to Minecraft `26.4`, protocol `778`, deferred login compression)
support dynamic quadtree meshing topologies alongside fixed grids:

- `mesh.py plan --dynamic`: writes `mesh.json` and `cluster.json` with `coordinator` (`host`/`port`/`state_dir`), 1..N `chunkstores` (repeatable `--chunkstore [id=]host[:port][@ssh]` or `--chunkstores N`, plus backwards-compatible `chunkstore` alias; optional `--chunkstore-s3-bucket` and SQLite WAL tuning `--wal-checkpoint-interval-ms`, `--wal-soft-limit-mb`, `--wal-hard-limit-mb`), 1..N `--proxy` nodes, and a `sim` pool (`--active-sims`, `--standby-sims`, `--base-cell-shift`, `--max-players`, `--max-loaded-chunks`, `--target-mspt`, `--idle-release-ms`, `--auto-balance`, `--split-players`, `--split-mspt`, `--split-sustained-ms`, `--min-split-dwell-ms`, `--merge-sustained-ms`). Multi-shard plans wire an ordered shard CSV (`id1=host1:port1,id2=host2:port2,...`) to sims (`cluster.json` / `chunkStore`) and coordinator (`--chunkstore-control`). Role-specific compression flags control `network-compression-threshold` and JVM overrides: `--proxy-compression-threshold` (default `256`, `-1` disables), `--sim-compression-threshold` (default `-1` behind Stitching Proxies to avoid Sim <-> Proxy double-compression; static grids remain `256`), `--proxy-compression-level` (`1..12`, optional, forwards `-Dcrowdedkingdoms.server.compressionLevel=<n>` to proxy JVMs), and `--no-native-compression` (forwards `-Dcrowdedkingdoms.server.nativeCompression=false` to proxy and sim JVMs for A/B fallback testing).
- `mesh.py payload --dynamic`: packages the server mod jar (with Linux native `crowdy_server.so`), runnable fat JARs `--coordinator-jar` and `--chunkstore-jar` (built via `:coordinator:fatJar` and `:chunkstore:fatJar`), proxy config (`cluster.role="proxy"`, `cluster.coordinator=...`, `cluster.fleetSession=false`), sim config (`cluster.role="sim"`, `cluster.coordinator=...`, `cluster.chunkStore=...`), and per-node configs (`config/nodes/<id>.json`).
- `mesh.py up` / `down`: starts Coordinator -> all Chunk Store shards in parallel (`--control-bind`, `--enable-native-access=ALL-UNNAMED`, optional `--wal-*` flags, per-shard `mc-mesh-<id>` units) -> Sim Pool (`-Dcrowdedkingdoms.server.dynamicLeasing=true`, omitting static `-Dcrowdedkingdoms.server.cluster=...`, writing `network-compression-threshold=<sim_threshold>`) -> Proxies (`network-compression-threshold=<proxy_threshold>`, optional `-Dcrowdedkingdoms.server.compressionLevel=<n>`, and `-Dcrowdedkingdoms.server.nativeCompression=false` on proxy/sim JVMs when `--no-native-compression` is set) in strict dependency order, and stops them in reverse order (Proxies -> Sim Pool -> all Chunk Store shards in parallel -> Coordinator), locally or remotely over Tailscale SSH. Automatically strips `CROWDY_COORDINATOR_SECRET` from `crowdy.env` on sim and proxy VMs (least privilege).
- `mesh.py bots --roam --process-box` + `mesh.py botctl bounds minX minZ maxX maxZ`: connects bots through `proxy-1` (public IP + `GeoLite2-Country.mmdb`) and allows live switching between Spawn convergence and wide sparse dispersion.
- `mesh.py watch`: reads Coordinator, all Chunk Store shards, Sim, and Proxy logs and displays `activeCells`, `standbySims`, `loadedChunks` per sim, aggregated `chunkStoreCommitP99Ms` (max), `STALE_EPOCH` count (sum), WAL metrics (`walBytesMax`, `walCheckpointsTotal`, `walEscalationsTotal`), per-shard reporting, and `proxyClients`.
- `holdlog.py`: parses and reports `activeCells`, `standbySims`, `loadedChunks`, `cellMigrations`, `cutoverMs`, multi-shard `chunkStoreCommitP99Ms` (max across shards), WAL metrics (`walBytesMax`, `walCheckpoints`, `walEscalations`), and `staleEpochCount` (sum across shards with per-shard source attribution, flagging any `staleEpochCount > 0` as a failure and exiting non-zero).
- **Dev multi-VM proof (2026-12-15, OVH `US-EAST-VA-1`, 8 temporary `mc-dm-*` VMs against `dev` app `123159022046720`):** 240 live MC `26.4` bots converging on Spawn `0:0,0` (`baseShift=4`) automatically triggered quadtree subdivision across all 4 sims (`standbySims: 3 -> 0`, recovering overloaded sim from `8.7 -> 20.0 TPS`), expanded dynamically across `50` active cells (`1,280 x 1,280` blocks) on just 4 sim VMs at `20.0 TPS`, then coalesced via 14 automatic merge migrations (`40–93 ms`) and scaled cleanly back to `activeCells=0, standbySims=4` (`25` total migrations, `cutoverMs` p95 `199 ms` / max `462 ms`, `68,140` ChunkStore ops at `0.07 ms` p50 / `0.39 ms` steady p99, `0` crashes, `0` `STALE_EPOCH`).

## Testing these tools

```
python3 minecraft/mesh/tests/self_test.py          # all of it; ctest runs it as mesh_tools_self_test
python3 minecraft/mesh/ladder.py --self-test       # one script's part (also mesh.py, scenario.py, managed_players.py)
```

No game server is needed: recorded meter lines stand in for the servers' logs, a thread plays a step file the way
the mod's script does, a socket answers like the load client's control port and an HTTP server like the API. For
the real thing without a tier, `mesh.py plan` with no `--hosts` plans a mesh on this machine and `payload --fake`
runs it on the mod's in-memory CK: `up`, `bots --start`, `watch`, `stage`, `scenario.py` and `ladder.py` all work
on it (`CK_MC_LOAD` names the load client's binary). `plan --local-port` and `CK_MC_CONTROL_PORT` keep two local
meshes on one machine apart: look at what is listening before you start one. `down` waits for each local server to
be gone (`--wait`, 60 s) and keeps the pid file of one that is not, so that `up` does not start a second server
beside it; `--kill` ends it. A payload's switches can be checked this way with no machine: `payload --fake
--edit-complete-through --edit-server-reads`, `up`, `switches`; and so can `--no-refuse-too-big-takes` and
`--config-json`, which `switches` reads back from the configs the servers wrote. The in-memory CK keeps an edit log only when
asked (`payload --flag=-Dcrowdedkingdoms.server.fakeEditLog=true`); with it a server started over rows reads
them as itself with nobody online. Build the jar in a worktree of your own, and never run `gradlew --stop` on a shared
machine: it stops every Gradle daemon there, and other people's servers run inside them.
