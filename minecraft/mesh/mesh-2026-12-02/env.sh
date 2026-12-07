# env.sh: the functions the second full mesh (2026-12-02) was run with, in the order it used them. Source it under bash.
# The paths of the machine that ran it are variables here; set the ones marked "yours" first. No secret is in this file.
#
#   SIZE=9 source env.sh     the first nine cells and the default server, for the jar's first start
#   SIZE=100 source env.sh   the full 10 x 10
#
# Nothing here turns a tier on or off, and nothing here deletes a machine but vms_down, which deletes this run's own.
export LT=${LT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)}   # this checkout of cks-loadtest
export OUT=${OUT:?the folder this run keeps everything in, outside git (yours)}
export STATE=${STATE:-$OUT/machines}                  # the two fleet state files: the only record of which machines are this run's
export JAR=${JAR:?the server jar of cks-minecraft-mod as CI built it, its sha256 checked (yours)}
export CK_MOD_REPO=${CK_MOD_REPO:-$OUT/mod}            # tools/mesh-stages and tools/seam-rounds.py of the jar's own branch (stages_fetch)
export MOD_CHECKOUT=${MOD_CHECKOUT:?a checkout of cks-minecraft-mod to fetch the branch of the jar into (yours)}
export DIST=${DIST:?the folder with fabric-api.jar and fabric-server-launch.jar (yours)}
export SECRETS=${SECRETS:?the secrets file of the mesh, mode 600 (yours): CROWDY_API_ORIGIN, CROWDY_APP_ID, CROWDY_ORG_TOKEN, CROWDY_ID_PEPPER, CROWDY_CLUSTER_SECRET}
export COUNTRY_DB=${COUNTRY_DB:?GeoLite2-Country.mmdb (yours)}
export KIT=${KIT:-$LT/minecraft/mesh/mesh-2026-12-02/kit.json}
export OVH_ENV=${OVH_ENV:?the credentials file loadgen-fleet.mjs reads for the provider (yours)}
export SSH_PUBKEY=${SSH_PUBKEY:?the public key the machines take (yours)}
# A command that prints the tier's versions and service start times, and one line `api-instance <name> <status> ...` for
# every API instance the tier has. The ladder reads it at each step's start and end; `look` counts the instances.
export VERS=${VERS:?a versions command (yours)}
# Two reads of the tier, each printing one number: the app's stored rows (voxelUpdateCount) and the organization's open
# fleet sessions (orgManagedPlayerSettings.fleetSessionsOpen). The run reads both before, at every look and after.
ROWS_CMD=${ROWS_CMD:-echo unread}
SESSIONS_CMD=${SESSIONS_CMD:-echo unread}
export M=$LT/minecraft/mesh/mesh.py L=$LT/minecraft/mesh/ladder.py H=$LT/minecraft/mesh/holdlog.py FLEET=$LT/minecraft/loadgen-fleet.mjs
export B=$LT/minecraft/mesh/mesh-2026-12-02/bin
# A prefix nobody has used: the tailnet keeps a deleted machine's name, and a new machine of that name is given another.
export GAME_PREFIX=${GAME_PREFIX:-mc-mesh-h} GEN_PREFIX=${GEN_PREFIX:-mc-mesh-lh} REGION=${REGION:-US-WEST-OR-1}

export SIZE=${SIZE:-100}
if [ "$SIZE" = 9 ]; then
  export RUN=$OUT/run9 LADDER=K9 CLIENTS=12 FIRST=6361 COUNT=90 RING_CENTRES="s0101" LEVER_PAIRS=1 PARTS=1 PART=90
else
  export RUN=$OUT/run LADDER=F101 STEPS=$LT/minecraft/mesh/mesh-2026-12-02/steps.json CLIENTS=78 FIRST=3361 COUNT=3000 LEVER_PAIRS=50 PARTS=3 PART=1000
  export RING_CENTRES="s0101,s0104,s0107,s0401,s0404,s0407,s0701,s0704,s0707"
fi
export BOTS_MAX=6720                        # the whitelist: Rung1..Rung6720. Names nobody has played with: a returning player starts where its record says
export ROLES="blocks=0.2,fluids=0.2,redstone=0.2,mobs=0.2,items=0.2" RATE=12 FLOW=0.1
export FLUIDS_RATE=${FLUIDS_RATE:-0.5} RED_RATE=${RED_RATE:-0.25}   # one rate each from the join to the stop
export REACH=48 INSET=8 RISE=3
RINGS="clock pistonline"

note() { echo "$(date -u +%FT%TZ) $*" >> $OUT/notes.log; }
sshof() { python3 -c "import json;print([s['ssh'] for s in json.load(open('$RUN/mesh.json'))['servers'] if s['id']=='$1'][0])"; }
con() { python3 $M say --run $RUN "$@" 2>&1 | tail -1; }
rows() { $ROWS_CMD | tail -1; }
sessions() { $SESSIONS_CMD | tail -1; }

# ----- the tier: which tier the secrets file's API origin is on (added 2026-12-07). This tooling builds a mesh for dev: its payload
# writes dev's rules into every server (online-mode off, load accounts). A secrets file of another tier, one with no origin and one
# whose origin cannot be placed are refused, with what to check. It is asked before a machine is made (vms_up), again before the
# servers start (up_mesh), and `payload` asks it itself: a wrong file costs nothing. It reads the origin and nothing else of the file.
tier_check() { python3 $M secrets-tier --secrets-env "$SECRETS"; }

# ----- machines: one state file for the game machines and one for the generators -----
OVHVARS="LOADGEN_SECRETS_ENV=$OVH_ENV LOADGEN_SSH_PUBKEY=$SSH_PUBKEY LOADGEN_REGION=$REGION"
# vms_up GAME GENS: so many c3-8 and b3-16 in all (9 and 2 first, then 100 and 13: the tool makes what the state files lack)
vms_up() { tier_check || return 1; mkdir -p $STATE
  env $OVHVARS LOADGEN_PREFIX=$GAME_PREFIX LOADGEN_STATE=$STATE/game.json node $FLEET up $1 c3-8 2>&1 | tee -a $OUT/fleet-up-game.log | grep -v '^[ {}"\[]'
  env $OVHVARS LOADGEN_PREFIX=$GEN_PREFIX LOADGEN_STATE=$STATE/loadgen.json node $FLEET up $2 b3-16 2>&1 | tee -a $OUT/fleet-up-gen.log | grep -v '^[ {}"\[]'
  python3 $B/names.py $STATE/game.json $STATE/loadgen.json; }
# Java and the build tools ahead, all machines at once (Ubuntu's own upgrade run can hold apt for half an hour: upstop.sh ends it)
ips() { python3 -c "import json;print(' '.join(v['tailnetIp'] for v in json.load(open('$1'))['vms']))"; }
prewarm() { for ip in $(ips $STATE/game.json); do bash $B/upstop.sh $ip < /dev/null > /dev/null; bash $B/prewarm.sh java $ip < /dev/null & done
            for ip in $(ips $STATE/loadgen.json); do bash $B/upstop.sh $ip < /dev/null > /dev/null; bash $B/prewarm.sh build $ip < /dev/null & done; wait
            bash $B/prewarm.sh java $(ips $STATE/loadgen.json | cut -d' ' -f1) < /dev/null; }   # the default server runs on the first generator
# every machine of this run deleted, then its state files; then read the provider's own list: it must name none of them
vms_down() { cp -p $STATE/game.json $OUT/game.deleted.json; cp -p $STATE/loadgen.json $OUT/loadgen.deleted.json; chmod 600 $OUT/*.deleted.json
  env $OVHVARS LOADGEN_PREFIX=$GAME_PREFIX LOADGEN_STATE=$STATE/game.json node $FLEET down --confirm-benjamin-teardown 2>&1 | tee -a $OUT/fleet-down.log | tail -1
  env $OVHVARS LOADGEN_PREFIX=$GEN_PREFIX LOADGEN_STATE=$STATE/loadgen.json node $FLEET down --confirm-benjamin-teardown 2>&1 | tee -a $OUT/fleet-down.log | tail -1
  rm -f $STATE/game.json $STATE/loadgen.json; }

# ----- the mesh -----
stages_fetch() { local branch=$1; mkdir -p $CK_MOD_REPO; git -C $MOD_CHECKOUT fetch -q origin $branch &&
  git -C $MOD_CHECKOUT archive FETCH_HEAD tools/mesh-stages tools/cluster-tests tools/seam-rounds.py | tar -x -C $CK_MOD_REPO && ls $CK_MOD_REPO/tools/mesh-stages | wc -l; }
plan_mesh() { local n=3; [ "$SIZE" = 100 ] && n=10
  python3 $M hosts --run $RUN --game-state $STATE/game.json --loadgen-state $STATE/loadgen.json --default-on-generator --clients-in-all $CLIENTS &&
  python3 $M plan --run $RUN --name mesh$SIZE --cols $n --rows $n --cell 12 --origin-chunk-x -37 --origin-chunk-z 157 --hosts $RUN/hosts.txt \
    $([ "$SIZE" = 100 ] && [ -e $OUT/run9/mesh.json ] && echo --keep-machines-of $OUT/run9/mesh.json) && python3 $M layout --run $RUN | head -3
  mkdir -p $RUN/stages; }
# the payload: fleet sessions, fluids stored as sources, players on the ground with the kit, the build box.
# PAYLOAD_EXTRA: more flags for `payload`. The second mesh ran with none. Added 2026-12-06 for the next mesh, which sets
# both stored-edit switches: PAYLOAD_EXTRA="--edit-complete-through --edit-server-reads --versions-cmd $VERS" (../README.md,
# "The next mesh: both stored-edit switches"). The last four lines are shown: a switch the tier was not read for says NOT CHECKED there.
PAYLOAD_EXTRA=${PAYLOAD_EXTRA:-}
payload_mesh() { python3 $M payload --run $RUN --mod-jar $JAR --fabric-api $DIST/fabric-api.jar --fabric-launch $DIST/fabric-server-launch.jar --bots $BOTS_MAX --bot-prefix Rung \
    --secrets-env $SECRETS --country-database $COUNTRY_DB --xmx 3G --view-distance 6 --simulation-distance 4 --difficulty normal \
    --session-mode fleet --fluid-sources-only --ground --kit $KIT --load-accounts-json '{"kitRefillSeconds": 30, "buildBox": {"above": 16, "below": 8, "insideGrid": true}}' \
    $PAYLOAD_EXTRA --label "full mesh, $SIZE servers" 2>&1 | tail -4 | cut -c1-600; }
install_clients() { python3 $M gen-install --run $RUN 2>&1 | tail -3; }
# `switches` (added 2026-12-06): what each server's log says of the stored-edit switches the payload asked for; it names a server on which
# one does nothing and exits 1. With no switch asked it says so in two lines.
up_mesh() { tier_check || return 1
            python3 $M up --run $RUN --workers 24 2>&1 | tail -1; sleep 20; alive | tail -1; python3 $B/startlook.py; python3 $M switches --run $RUN 2>&1 | tail -8 | cut -c1-400
            echo "fleet sessions open: $(sessions)"; }
# The world's rules, once, on new worlds: midnight for good, mobs spawning, no fire spread. A game rule set on one server
# of a cluster is every server's: do not set one on the default server alone (2026-12-02: mob spawning went off on all 101).
rules() { con "gamerule advance_time false"; con "time set 18000"; con "gamerule spawn_mobs true"; con "gamerule fire_spread_radius_around_player 0"
          sleep 3; python3 $M say --run $RUN "gamerule spawn_mobs" | tail -1; python3 $B/gauges.py mobsNow | tail -1; }
# every server makes its own chunks and the margin around them, then lets them go; stages are laid after that
pregen_mesh() { python3 $M pregen --run $RUN 2>&1 | tail -1; }
pregen_done() { python3 $B/gauges.py chunksNow | tail -1; python3 $M pregen --run $RUN --remove 2>&1 | tail -1; }
alive() { python3 $B/alive.py; }
fetch() { mkdir -p $OUT/logs; python3 $B/fetch.py; }

# ----- stages, after the last restart: lever stages at the ground's height on LEVER_PAIRS pairs (half the servers: every server
# one half); a clock and a piston ring in glass on every line of RING_CENTRES, watched -----
stages_lay() { python3 $M stage --run $RUN --stage levers --pairs $LEVER_PAIRS --ground --seconds 300 2>&1 | grep -E "ground's height|NOT|failed|not moved|^stage:" | cut -c1-200 | tee -a $OUT/stages.out | tail -4
  for stage in $RINGS; do python3 $M stage --run $RUN --stage $stage --around $RING_CENTRES --box glass --watch --seconds 300 2>&1 | grep -E "NOT|failed|not moved|^stage:" | cut -c1-200 | tee -a $OUT/stages.out; done
  python3 $B/forceloads.py; }
ring_check() { local out="" rc=0 one; for stage in $RINGS; do one=$(python3 $M stage --run $RUN --stage $stage --check --check-seconds 60 2>&1); [ $? -ne 0 ] && rc=1
                 out="$out$(echo "$one" | grep -E "STANDS STILL|NOT checked|runs on" | tr '\n' ';')"; done; echo "$out"; return $rc; }

# ----- bots: join N is the N-th part of the players, each in the cell it joined and REACH blocks over its lines, RISE blocks up
# a step at most; the redstone role apart at RED_RATE and boxed on the lever stages, the fluids apart at FLUIDS_RATE.
# The join asks the load clients what they hold first and adds nothing unless it is what --beside says. -----
join() { local n=$1 first=$((FIRST + ($1 - 1) * PART)) beside=${2:-$((($1 - 1) * PART))}
  local files=$(for f in $RUN/stages/*.json; do echo "--activity-points-file $f"; done)
  echo "$(date -u +%FT%TZ) part $n: Rung$first to Rung$((first + PART - 1)), beside $beside"
  python3 $M bots --run $RUN --first $first --count $PART --wave 1 --per-minute 480 --ground --reach $REACH --inset $INSET --rise $RISE --hazards on --beside $beside $([ "$n" = 1 ] && echo --start) \
    --activity "$ROLES" --activity-rate $RATE --activity-flow $FLOW --activity-apart redstone=$RED_RATE --activity-apart fluids=$FLUIDS_RATE --stage-box redstone=levers $files 2>&1 | cut -c1-600; }
inplay() { python3 $M botctl --run $RUN --sum stats | cut -c1-260; }
stuck() { python3 $M botctl --run $RUN 'list stuck' | cut -c1-400; }
# one look: the tool's dozen lines (spread, roles, API instances against the first look), then the tier's own counts
look() { local name=$1; shift; mkdir -p $OUT/looks
  python3 $M look --run $RUN --name $name --versions-cmd $VERS --out $OUT/looks/looks.jsonl "$@" 2>&1 | tee -a $OUT/looks/$name.txt
  echo "  stored rows $(rows); fleet sessions open $(sessions)" | tee -a $OUT/looks/$name.txt; }

# ----- one measured hold: the rings asked and every server's process counted at both ends, the tier's versions at both ends (the ladder) -----
hold() { local step=$1; shift; local r0 r1 a0 a1 rc
  r0=$(ring_check); a0=$(alive | tail -1); note "$step start rings: $r0 | $a0 | rows $(rows) | stuck: $(stuck | tr '\n' ' ' | cut -c1-300)"
  python3 $L --run $RUN --name $LADDER --steps-file $STEPS --steps $step --versions-cmd $VERS --judge lines --every 30 --roll-repeats 0 "$@" >> $OUT/ladder.log 2>&1; rc=$?
  r1=$(ring_check); a1=$(alive | tail -1); note "$step end rings: $r1 | $a1 | rows $(rows) (ladder exit $rc)"
  echo "$step rings start: $r0 | end: $r1" | tee -a $OUT/rings.log
  [ "$a0" = "$a1" ] || echo "$step SERVERS CHANGED: before $a0 after $a1" | tee -a $OUT/rings.log
  return $rc; }

# ----- the end: the bots' own counts kept, the bots stopped at once, the servers stopped from their consoles, every whole log and
# the load clients' journals copied, the tier read; then vms_down -----
finish() { python3 $M botctl --run $RUN --json --sum stats > $OUT/bots-final.txt 2>&1
  python3 $M botctl --run $RUN stop-all | tail -1; sleep 30; inplay
  python3 $B/gauges.py carried here uncarried idle editWaitingNow fluidWaitingNow editUnechoedNow | cut -c1-200
  python3 $M down --run $RUN --wait 120 2>&1 | tail -1; sleep 20; alive | tail -1; fetch
  mkdir -p $OUT/journals; for ip in $(ips $STATE/loadgen.json); do
    ( tailscale ssh ubuntu@$ip 'cd /opt/ck-mc-load && tar -czf - bots-*.journal ck-mc-load-*.log 2>/dev/null' < /dev/null > $OUT/journals/$ip.tgz ) & done; wait
  echo "stored rows $(rows); fleet sessions open $(sessions)"; }
# a window read from the fetched logs: read_hold NAME FROM TO
read_hold() { mkdir -p $OUT/analysis
  python3 $H --run $RUN --logs $OUT/logs --from $2 --to $3 --seam-rounds $CK_MOD_REPO/tools/seam-rounds.py ${FLEET_WATCH:+--fleet-watch $FLEET_WATCH} --json $OUT/analysis/$1.json > $OUT/analysis/$1.md
  python3 $B/seamdir.py $OUT/logs $2 $3 > $OUT/analysis/seam-$1.md; }
