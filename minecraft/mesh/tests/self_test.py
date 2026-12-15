#!/usr/bin/env python3
"""The mesh tools' self-test: no game server, no machine but this one, no network beyond 127.0.0.1.

    python3 minecraft/mesh/tests/self_test.py            every section
    python3 minecraft/mesh/tests/self_test.py ladder     one of: mesh, scenario, managed_players, ladder

(`mesh.py --self-test`, `scenario.py --self-test`, `managed_players.py --self-test` and `ladder.py --self-test` run
their own section.) What stands in for the rest: recorded meter lines for the servers' logs, a thread that plays a
step file the way the mod's script does (reads the lines past its count, logs each), a socket that answers like the
load client's control port, and an HTTP server that answers like the API's GraphQL.
"""
import contextlib
import copy
import gzip
import http.server
import io
import json
import os
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import holdlog  # noqa: E402
import ladder  # noqa: E402
import managed_players  # noqa: E402
import mesh  # noqa: E402
import scenario  # noqa: E402

# A line a server of the local mesh of 2026-11-25 wrote, as it was.
RECORDED = ("[14:56:53] [Server thread/INFO]: Crowded Kingdoms meter: tps=20.0 msptAvg=1.9 msptP95=2.8 msptMax=5.7 players=9 links=2 heapMB=663 "
            "parts[cluster-link=0.10 sessions=0.08 relay=0.05 stand-ins=0.04 border-mirror=0.03 presence=0.03] "
            "sent[11:626/52 26:46/40 10:400/30 14:400/6 33:29/4] link[out=0 in=0 direct=0 refused=0] "
            "signin[sent=51 ok=45 told=6 retried=6 gaveUp=0 openFailed=0 waitedMs=7256 afterMs=1200-1200 codes=PLATFORM_BUSY:6]")
# A jar before the sign-in counters: fewer groups.
OLD = "[03:10:00] [Server thread/INFO]: Crowded Kingdoms meter: tps=19.8 msptAvg=21.0 msptP95=44.1 msptMax=80.2 players=31 links=8 heapMB=1900 parts[relay=3.10 presence=1.20]"


def meter(tps=20.0, p95=10.0, players=30, fleet=None, feat=None, extra="", at="12:00:00"):
    """A meter line as the mod writes it: the groups of 2026-11-25, then fleet[...] (the fleet branch) and feat[...],
    feat2[...], ... feat7[...] (the feature meter's; `feat` here is a list of dicts in that order, or one dict)."""
    line = (f"[{at}] [Server thread/INFO]: Crowded Kingdoms meter: tps={tps} msptAvg={p95 / 2:.1f} msptP95={p95} msptMax={p95 * 2:.1f} players={players} links=4 heapMB=900 "
            "parts[game=2.95 relay=0.50 block-mirror=0.20 seam-wait=0.11 seam-work=0.07 mirror-in=0.05 players-in=0.03 crossings=0.01] sent[11:10/2] "
            "link[out=0 in=0 direct=0 refused=0] signin[sent=10 ok=10 told=0 retried=0 gaveUp=0 openFailed=0 waitedMs=0 afterMs=0-0 codes=-]")
    if fleet is not None:
        line += " fleet[" + " ".join(f"{k}={v}" for k, v in fleet.items()) + "]"
    for name, group in zip(("feat", "feat2", "feat3", "feat4", "feat5", "feat6", "feat7"), [feat] if isinstance(feat, dict) else feat or []):
        line += f" {name}[" + " ".join(f"{k}={v}" for k, v in group.items()) + "]"
    return line + extra


# The fleet group as the mod's fleet branch writes it: counts since the server started, `carried` players now.
FLEET = {"carried": 30, "carries": 100, "carryOk": 99, "carryFailed": 1, "released": 70, "moved": 0, "refreshes": 2, "carryMsP50": 3, "carryMsP99": 20,
         "tableFull": 0, "notPresent": 0, "recarried": 0, "tokenRefreshes": 4, "hubCalls": 57, "apiCalls": 4, "gqlCalls": 8}
# The feature meter's three groups (a few of its keys): each number is of one ten-second line. ...Us and ...Ms are
# times, ...MaxUs the longest single one, ...Now what is there as the line is written.
FEAT = [{"blockChanges": 40, "mirEdit": 12, "mirBytes": 3000, "mirrorUs": 1500, "fluidOver": 2},
        {"seamWaits": 5, "seamWaitUs": 800, "seamWaitMaxUs": 400, "seamPeersNow": 2, "mobOut": 1, "itemOut": 0},
        {"boxPass": 7, "boxMs": 14, "entitiesNow": 120}]


def feat(**changed):
    """FEAT with some keys set otherwise."""
    return [{key: changed.get(key, value) for key, value in group.items()} for group in FEAT]


# The groups after them, as the jar of the 3 x 3 rung writes them (a few keys each): feat5's work outside the tick,
# feat6's seam rule (cks-minecraft-mod PR 47 with 52) and feat7's block cache and stored edits (PR 51).
FEAT5 = {"packetUs": 400000, "taskUs": 20000, "keptWriteMaxUs": 0}
FEAT6 = {"seamHeldNow": 4, "seamLetGoNow": 0, "seamLetGos": 0, "seamTakeBacks": 0, "seamHiccups": 0, "seamMovedUs": 0, "seamSkipped": 0}
FEAT7 = {"cacheWrites": 1, "cacheRecords": 40, "cacheBytes": 900, "cacheOffUs": 3000, "cacheOnUs": 80, "cacheOnMaxUs": 45, "cacheEntriesNow": 331000,
         "editReads": 0, "editWhole": 0, "editCalls": 0, "editRows": 0, "editNews": 0, "editSet": 0, "editSent": 0, "editTaken": 0, "editApplyUs": 0,
         "editApplyMaxUs": 0, "editQueueNow": 0, "editWaitingNow": 0}


def seam_line(peer, held, need=80, slips=0, at="16:15:21", ticks=None):
    """The seam's line for one neighbour, as a server of 2026-11-30 wrote it; with ticks (step, free, let-gos), as a
    jar of 2026-12-01 ends it."""
    return (f"[{at}] [Server thread/INFO]: Crowded Kingdoms redstone seam: {peer} tick=130490 sent=58819 applied=32186 frameKB=1789 waits=331 waitAvgMs=1.42 waitMaxMs=46.9 "
            f"slips={slips} frees=1 conflicts=0 divergences=48 snapshotsSent=84 snapshotsTaken=80 tps=20.0 held={held} kept=731 need={need} budgetMs=3.0 slackMs=-0.5 waitMs=471 "
            "movedMs=598.5 hiccups=18 skipped=90749 taken=10" + ("" if ticks is None else f" stepTicks={ticks[0]} freeTicks={ticks[1]} letGos={ticks[2]}"))


def late(seam=None, cache=None, kept=None, **feats):
    """The seven feature groups of one line: FEAT, a feat4, then feat5, feat6 and feat7 with some keys set otherwise."""
    return feat(**feats) + [{"moves": 9}, dict(FEAT5, **(kept or {})), dict(FEAT6, **(seam or {})), dict(FEAT7, **(cache or {}))]


CHECKS = {"n": 0}


def check(condition, what):
    CHECKS["n"] += 1
    if not condition:
        raise AssertionError(what)


def equal(got, want, what):
    CHECKS["n"] += 1
    if got != want:
        raise AssertionError(f"{what}: got {got!r}, wanted {want!r}")


@contextlib.contextmanager
def quiet():
    """What the tools print, kept instead of shown: (stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


def exits(function, *args):
    """The exit code (or message) a SystemExit carried, or None when the call returned."""
    try:
        with quiet():
            function(*args)
    except SystemExit as e:
        return e.code if e.code is not None else 0
    return None


# ----- stand-ins -----

class Bots:
    """Answers like the load client's control port: one reply line a command line. `stats` counts up a little each
    time it is asked; an `activity` this client does not know is answered `err unknown` when asked to (old)."""

    def __init__(self, old=False, play=100, drop_after=None, turn_away=()):
        self.lines, self.old, self.play, self.asked, self.drop_after = [], old, play, 0, drop_after
        self.turn_away, self.told_full, self.closed = set(turn_away), set(), ["Load1:stopped"]
        # More keys for `stats`, as a load client of 2026-12-06 has them (the sign-in line, the world full).
        self.extra = ""
        self.lock = threading.Lock()
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                for raw in self.rfile:
                    line = raw.decode().strip()
                    if not line:
                        continue
                    self.wfile.write((outer.answer(line) + "\n").encode())
                    self.wfile.flush()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, line):
        with self.lock:
            self.lines.append(line)
            if line == "stats":
                self.asked += 1
                n = self.asked
                play = self.play if self.drop_after is None or n <= self.drop_after else self.play - 5
                return (f"ok total={self.play} connecting={self.play - play} login=0 config=0 play={play} placed={play} closed=0 transfers=0 rejoins={0 if play == self.play else 5} "
                        f"deaths=0 respawns=0 crossings={n * 50} tick_ms_max={3 + n % 2} act_blocks_sent={n * 12} act_blocks_ok={n * 10} act_blocks_refused={n * 2} "
                        f"act_skipped_no_item={n}{self.extra}")
            if self.old and line.split()[0].startswith("activity"):
                return "err unknown"
            if line == "list closed":
                return "ok " + ",".join(self.closed) if self.closed else "ok"
            if line.startswith("add ") and line.split()[1] in self.turn_away:
                self.closed.append(line.split()[1] + ":connection closed")
            if line.startswith("add ") and line.split()[1] in self.told_full:
                self.closed.append(line.split()[1] + ":told the shared world is full")
            return "ok"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ScriptServer:
    """Plays a step file the way the mod's server script does: remembers how many lines it has read, reads the ones
    past that count into its list of steps to play, drops the ones not yet played when it reads `abort`, and logs
    each step as it plays it. A step named boom fails, bogus is not known, ?never is a wait that runs out. With
    from_top it has just started and reads the file from its first line; with delay it reads for the first time
    that many seconds from now (a server busy with something else)."""

    def __init__(self, folder, from_top=False, delay=0.0, miss=("?never",)):
        self.miss = tuple(miss)
        self.folder = Path(folder)
        self.steps, self.log = self.folder / "steps.txt", self.folder / "server.log"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.steps.touch()
        self.log.touch()
        self.count = 0 if from_top else self.steps.read_bytes().count(b"\n")
        self.played, self.stop, self.delay = [], False, delay
        # How high this server's ground is (where a marker stands on it); None: its console does not answer.
        self.ground, self.markers = None, {}
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def say(self, text):
        with open(self.log, "a") as file:
            file.write(f"[12:00:00] [Server thread/INFO]: {text}\n")

    def loop(self):
        time.sleep(self.delay)
        while not self.stop:
            lines = self.steps.read_text().split("\n")[:-1]
            queue = []
            for line in lines[self.count:]:
                line = line.strip()
                if line == "abort":
                    self.say(f"Server script: aborted, {len(queue)} steps dropped")
                    queue = []
                elif line:
                    queue.append(line)
            self.count = len(lines)
            for line in queue:
                self.played.append(line)
                if line.startswith(self.miss):
                    self.say(f"Server script: {line} not met after 60 s")
                elif line.startswith("bogus"):
                    self.say(f"Server script: unknown step {line}")
                else:
                    self.say(f"Server script: {line}")
                    if line.startswith("boom"):
                        self.say(f"Server script: {line} failed")
                    # The console's answers to the steps that ask how high the ground is (mesh.ground_steps).
                    summoned = re.match(r'console execute positioned (\S+) 0 (\S+) positioned over \S+ run summon minecraft:marker ~ ~ ~ \{Tags:\["(\S+)"\]\}', line)
                    if summoned:
                        self.markers.setdefault(summoned.group(3), []).append((summoned.group(1), summoned.group(2)))
                    asked = re.match(r"console execute as @e\[type=minecraft:marker,tag=(\S+)\] run data get entity @s Pos", line)
                    if asked and self.ground is not None:
                        for x, z in self.markers.get(asked.group(1), []):
                            self.say(f"System chat: Marker has the following entity data: [{x}d, {self.ground}d, {z}d]")
            time.sleep(0.05)

    def close(self):
        self.stop = True
        self.thread.join(2)


def local_mesh(tmp, cols=2, rows=1, logs=None, origin_x=113, origin_z=-66):
    """A local mesh's run folder as `plan` writes it, with a log and a step file for each server."""
    run = Path(tmp) / "run"
    with quiet():
        mesh.main(["plan", "--run", str(run), "--cols", str(cols), "--rows", str(rows), "--cell", "12", "--origin-chunk-x", str(origin_x),
                   "--origin-chunk-z", str(origin_z), "--local-port", "25598"])
    grid = mesh.load(run)
    for server in grid["servers"]:
        folder = run / "local" / server["id"]
        folder.mkdir(parents=True)
        (folder / "steps.txt").write_text("")
        (folder / "server.log").write_text((logs or {}).get(server["id"], meter()) + "\n")
        (folder / "config").mkdir()
        (folder / "config" / "crowdedkingdoms-server.json").write_text(json.dumps(server_config()))
    (run / "settings.json").write_text(json.dumps({"fake": True, "botPrefix": "Load", "bots": 100, "flyAtY": 210, "ground": False}))
    return run, grid


def server_config(environment="dev", **changed):
    """The config a server of the mod's dev of 2026-12-07 writes back as it starts: every key its jar knows, the
    environments among them (which a payload's file does not have). `changed`: a path with __ for the dot, to a
    value, or to None for a key that jar does not have (signIn__early=False, cluster__refuseTooBigTakes=None)."""
    config = {"version": 2, "environment": environment, "environments": {"dev": {"origin": "https://example.invalid", "appId": "1"}},
              "cluster": {"file": "", "serverId": "", "fleetSession": True, "refuseTooBigTakes": True}, "blocks": {"editCompleteThrough": False, "editServerReads": False},
              "signIn": {"lineMessage": True, "queueTicket": False, "early": True}}
    for path, value in changed.items():
        section, key = path.split("__")
        if value is None:
            config[section].pop(key, None)
        else:
            config[section][key] = value
    return config


def class_file(name, fields, strings=()):
    """A compiled class's bytes with those fields ({name: descriptor}) and no code: what mesh.class_fields reads. A
    static field named NOT_A_KEY is added, which is no key of the config. `strings` are string constants of its
    code, as a default written into a method is."""
    pool = []

    def utf(text):
        pool.append(b"\x01" + struct.pack(">H", len(text.encode())) + text.encode())
        return len(pool)

    def klass(text):
        pool.append(b"\x07" + struct.pack(">H", utf(text)))
        return len(pool)

    this, parent = klass(name), klass("java/lang/Object")
    for text in strings:
        pool.append(b"\x08" + struct.pack(">H", utf(text)))
    entries = [(0x0001, utf(field), utf(descriptor)) for field, descriptor in fields.items()] + [(0x0019, utf("NOT_A_KEY"), utf("Ljava/lang/String;"))]
    return (b"\xca\xfe\xba\xbe" + struct.pack(">HHH", 0, 69, len(pool) + 1) + b"".join(pool) + struct.pack(">HHHH", 0x0031, this, parent, 0)
            + struct.pack(">H", len(entries)) + b"".join(struct.pack(">HHHH", access, field, descriptor, 0) for access, field, descriptor in entries) + struct.pack(">HH", 0, 0))


# The Application API's origin on each tier, as the mod's ServerConfig names them for its environments.
TIER_ORIGINS = ("https://ck.dev.crowdedkingdoms.com", "https://ck.test.crowdedkingdoms.com", "https://ck.prod.crowdedkingdoms.com")


def real_jar(path, takes=True, sign_in=("lineMessage", "queueTicket", "early"), origins=TIER_ORIGINS):
    """A zip whose ServerConfig classes are real class files, with the fields the mod's dev of 2026-12-07 has
    (`takes`: cluster.refuseTooBigTakes among them; `sign_in`: the signIn keys) and the origins it names for its
    environments as string constants. Nothing in it runs."""
    base = "com/crowdedkingdoms/minecraft/server/"
    inner = "L" + base + "config/ServerConfig$%s;"
    cluster = {"file": "Ljava/lang/String;", "serverId": "Ljava/lang/String;", "relay": "Z", "redstone": "Z", "blockMirror": "Z", "presenceBlocks": "I", "spawnWhereJoined": "Z",
               "sessionAtHome": "Z", "locatorBar": "Ljava/lang/String;", "fleetSession": "Z", "showLines": "Z"}
    if takes:
        cluster["refuseTooBigTakes"] = "Z"
    with zipfile.ZipFile(path, "w") as jar:
        jar.writestr(base + "config/ServerConfig.class", class_file(base + "config/ServerConfig", {
            "version": "I", "environment": "Ljava/lang/String;", "environments": "Ljava/util/Map;", "testOfflineMode": "Z", "viewDistanceBlocks": "I",
            "cluster": inner % "Cluster", "blocks": inner % "Blocks", "signIn": inner % "SignIn", "loadAccounts": inner % "LoadAccounts", "geoip": inner % "GeoIp"},
            ("dev", "test", "prod", "100038969531392", "") + tuple(origins)))
        jar.writestr(base + "config/ServerConfig$Cluster.class", class_file(base + "config/ServerConfig$Cluster", cluster))
        jar.writestr(base + "config/ServerConfig$Blocks.class", class_file(base + "config/ServerConfig$Blocks", {
            "fluidSourcesOnly": "Z", "fluidOrderSeconds": "I", "editCompleteThrough": "Z", "editServerReads": "Z"}))
        jar.writestr(base + "config/ServerConfig$SignIn.class", class_file(base + "config/ServerConfig$SignIn", {key: "Z" for key in sign_in}))
        jar.writestr(base + "config/ServerConfig$LoadAccounts.class", class_file(base + "config/ServerConfig$LoadAccounts", {
            "names": "Ljava/lang/String;", "flyAtY": "I", "ground": "Z", "invulnerable": "Z", "kit": "Ljava/util/Map;"}))
        jar.writestr(base + "config/ServerConfig$GeoIp.class", class_file(base + "config/ServerConfig$GeoIp", {"serverCountry": "Ljava/lang/String;", "countryDatabase": "Ljava/lang/String;"}))
        jar.writestr(base + "ck/FakeTransport.class", b"\xca\xfe sessions openFleetSession")
    return path


def fake_jar(path, fleet_config=False, fake_fleet=False, load_fields=("names", "flyAtY"), locator=False, sources=False, mark=False, reads=False):
    """A zip with the class names and words jar_support looks for; nothing in it runs."""
    base = "com/crowdedkingdoms/minecraft/server/"
    with zipfile.ZipFile(path, "w") as jar:
        jar.writestr(base + "config/ServerConfig$Cluster.class", b"\xca\xfe sessionAtHome " + (b"fleetSession " if fleet_config else b"") + (b"locatorBar" if locator else b""))
        jar.writestr(base + "config/ServerConfig$LoadAccounts.class", b"\xca\xfe " + " ".join(load_fields).encode())
        jar.writestr(base + "ck/FakeTransport.class", b"\xca\xfe sessions " + (b"openFleetSession" if fake_fleet else b""))
        if sources or mark or reads:
            jar.writestr(base + "config/ServerConfig$Blocks.class", b"\xca\xfe" + (b" fluidSourcesOnly" if sources else b"") + (b" editCompleteThrough" if mark else b"")
                         + (b" editServerReads" if reads else b""))
    return path


# ----- mesh.py -----

def test_meter():
    row = mesh.parse_meter(RECORDED)
    equal((row["tps"], row["avg"], row["p95"], row["max"], row["players"], row["links"], row["heap"]), (20.0, 1.9, 2.8, 5.7, 9, 2, 663), "the head of a recorded line")
    equal(row["groups"]["parts"]["cluster-link"], 0.10, "a part's time")
    equal(row["groups"]["link"], {"out": 0, "in": 0, "direct": 0, "refused": 0}, "the link group")
    equal(row["groups"]["signin"]["sent"], 51, "sign-ins sent")
    check("afterMs" not in row["groups"]["signin"] and "codes" not in row["groups"]["signin"], "a range and a list are not numbers")
    check(row["text"]["signin"].endswith("codes=PLATFORM_BUSY:6"), "the group's text is kept as it was")
    equal(mesh.sign_ins([mesh.server_row({"id": "a"}, RECORDED)]),
          "sent=51 ok=45 told=6 retried=6 gaveUp=0 openFailed=0 waitedMs=7256 afterMs=1200-1200 codes=PLATFORM_BUSY:6", "the sign-in sum of 2026-11-25")
    old = mesh.parse_meter(OLD)
    equal((old["tps"], old["groups"].get("fleet"), sorted(old["groups"])), (19.8, None, ["parts"]), "an old jar's line has only what it has")
    new = mesh.parse_meter(meter(fleet=FLEET, feat=FEAT, extra=" later[a=1 b=2.5 c=x-y]"))
    equal(new["groups"]["fleet"], FLEET, "fleet[...]")
    equal((new["groups"]["feat"], new["groups"]["feat2"], new["groups"]["feat3"]), tuple(FEAT), "feat[...], feat2[...], feat3[...]")
    equal(new["groups"]["later"], {"a": 1, "b": 2.5}, "a group nobody has named yet")
    check(mesh.parse_meter("Crowded Kingdoms meter: nothing") is None, "not a meter line")
    row = mesh.server_row({"id": "s0000"}, "\n".join([meter(tps=18.0), "Can't keep up!", meter(tps=19.9, fleet=FLEET)]))
    equal((row["tps"], row["behind"], row["groups"]["fleet"]["carries"], row["parts"][:9]), (19.9, 1, 100, "game=2.95"), "the last line wins, the columns stay")
    equal([mesh.kind("fleet", key) for key in ("carried", "carries", "carryMsP99", "apiCalls")], ["now", "count", "most", "count"], "the fleet group's keys: since the server started")
    equal([mesh.kind("feat2", key) for key in ("seamWaits", "seamWaitUs", "seamWaitMaxUs", "seamPeersNow")], ["tally", "tally", "most", "now"], "the feature meter's: of one line each")
    equal(mesh.kind("signin", "sent"), "count", "sign-ins count since the server started")
    lines = mesh.meter_lines("\n".join([meter(tps=20.0, p95=10, feat=feat(seamWaits=5, seamWaitMaxUs=400, entitiesNow=120)), "something else",
                                         meter(tps=19.2, p95=61, feat=feat(seamWaits=7, seamWaitMaxUs=900, entitiesNow=130)),
                                         meter(tps=20.0, p95=12, feat=feat(seamWaits=1, seamWaitMaxUs=100, entitiesNow=125))]))
    together = mesh.fold(lines)
    equal((together["lines"], together["tpsMin"], together["p95Max"]), (3, 19.2, 61.0), "three lines together: the lowest pace and the longest p95 of any")
    equal((together["groups"]["feat2"]["seamWaits"], together["groups"]["feat2"]["seamWaitUs"], together["groups"]["feat2"]["seamWaitMaxUs"],
           together["groups"]["feat3"]["entitiesNow"], together["groups"]["feat"]["mirBytes"]), (13, 2400, 900, 125, 9000),
          "a count and a time are added up, a longest is the longest, a now is the last")
    check("fleet" not in mesh.fold(mesh.meter_lines(meter(fleet=FLEET)))["groups"], "a group that counts since the server started is not added up over lines")
    # The server thread's work a tick: the mean tick, and what feat5 says of the packets and the tasks outside it, over 200 ticks a line.
    equal((together["avg"], "busy" in together), (round((5.0 + 30.5 + 6.0) / 3, 3), False), "the mean tick of the lines; no busy from a jar without feat5")
    outside = [meter(p95=20, feat=FEAT + [{"moves": 9}, {"packetUs": 600000, "taskUs": 40000, "trackUs": 100}]),
               meter(p95=24, feat=FEAT + [{"moves": 9}, {"packetUs": 800000, "taskUs": 0, "trackUs": 100}])]
    busy = mesh.fold(mesh.meter_lines("\n".join(outside)))
    equal((busy["avg"], busy["packetMs"], busy["taskMs"], busy["busy"]), (11.0, 3.5, 0.1, 14.6), "busy: mean tick 11 ms, packets 1.4 s over 400 ticks, tasks 40 ms")
    check("busy" not in mesh.fold(mesh.meter_lines("\n".join([outside[0], meter(feat=FEAT)]))), "a line without feat5 among them: no busy rather than a wrong one")


def test_slow_lines():
    """What a meter line under the pace is put down to, the fleet session's gauges, and the stored-edit reads a log names."""
    equal([mesh.kind("fleet", key) for key in ("here", "uncarried", "idle", "up", "left", "released")], ["now", "now", "now", "now", "count", "count"],
          "the fleet session's gauges are what is there now; `left` counts carries let go since the server started")
    equal([mesh.kind("feat6", key) for key in ("seamHeldNow", "seamLetGoNow", "seamLetGos", "seamMovedUs", "seamSkipped")], ["now", "now", "tally", "tally", "tally"], "feat6's keys by their names")
    equal([mesh.kind("feat7", key) for key in ("cacheOnMaxUs", "editApplyMaxUs", "cacheEntriesNow", "editQueueNow", "editRows", "cacheOffUs")],
          ["most", "most", "now", "now", "tally", "tally"], "feat7's keys by their names")
    line = mesh.parse_meter(meter(tps=19.3, p95=22, at="14:01:10", feat=late(cache={"cacheOnMaxUs": 163000})))
    equal((line["at"], line["groups"]["feat7"]["cacheOnMaxUs"], line["groups"]["feat6"]["seamHeldNow"]), ("14:01:10", 163000, 4), "a line's time of day, and feat6 and feat7 read like the rest")
    equal(mesh.parse_meter("Crowded Kingdoms meter: tps=20.0 msptAvg=1 msptP95=2 msptMax=3 players=0 links=0 heapMB=1")["at"], None, "a line without its head has no time")
    equal(mesh.causes(line), [("cache write", "cache write 163 ms")], "a cache hand-over of a tick's length or more is named")
    equal(mesh.causes(mesh.parse_meter(meter(feat=late(cache={"cacheOnMaxUs": 48})))), [], "48 microseconds is not")
    equal(mesh.causes(mesh.parse_meter(meter(feat=late(cache={"editApplyMaxUs": 230000, "editWhole": 1})))), [("edit read", "edit read 230 ms")], "stored edits put in for a tick's length")
    equal(mesh.causes(mesh.parse_meter(meter(feat=late(cache={"editWhole": 2, "editRows": 785000, "editSet": 110000, "editApplyMaxUs": 6000})))),
          [("edit read", "whole edit read (785000 rows, 110000 set)")], "a whole read in the line is named though no piece of it was long")
    both = mesh.causes(mesh.parse_meter(meter(feat=late(seam={"seamLetGos": 2}, seamWaitMaxUs=200000, kept={"keptWriteMaxUs": 61000}))))
    equal([cause for cause, _ in both], ["kept write", "let-go", "seam wait"], "a let-go, a wait at the seam's cap and a kept write: a line may name several")
    slot = mesh.save_slot("[10:49:07] [Server thread/INFO]: Crowded Kingdoms server: saves the world 185 s into every 300 s of the clock, apart from the cluster's other servers "
                          "(place 2 of 5); next in 238 s")
    equal((slot, mesh.save_slot("nothing of the kind")), ((185, 300), None), "the second a server says it saves in")
    saved = mesh.parse_meter(meter(tps=19.4, at="16:03:14"))
    equal((mesh.saved_in(saved, slot), mesh.saved_in(mesh.parse_meter(meter(at="16:03:30")), slot), mesh.saved_in(saved, None)), (True, False, False),
          "16:03:05 is 185 s into its five minutes: the line that ends nine seconds later holds it, the next does not")
    equal(mesh.causes(saved, slot, {"s0001": (70, 300), "s0100": (190, 300), "s0102": (195, 300)}), [("save", "own save"), ("neighbour's save", "s0100 saves")],
          "this server's save and a neighbour's in the same ten seconds")
    lines = mesh.meter_lines("\n".join([meter(tps=20.0), meter(tps=19.3, p95=22, at="14:01:10", feat=late(cache={"cacheOnMaxUs": 163000})), meter(tps=19.4, p95=30, at="14:02:00")]))
    slow = mesh.slow_lines(lines)
    equal([(one["at"], one["tps"], one["causes"]) for one in slow], [("14:01:10", 19.3, ["cache write"]), ("14:02:00", 19.4, ["unattributed"])], "the lines under 19.5, each with its cause")
    equal(slow[1]["why"], "unattributed (longest tick 60 ms)", "a line that names nothing says its longest tick")
    new = ("[14:59:01] [Server thread/INFO]: Crowded Kingdoms: Loaded 6000 block edits in area a-3,21 (since the last read): 40 new to this server, 31 put in, 5 waiting for their chunks, "
           "4 sent to the servers that run them\n[14:59:02] [Server thread/INFO]: Crowded Kingdoms: Loaded 311000 block edits in area a-2,21 (whole): 120 new to this server, 100 put in, "
           "0 waiting for their chunks, 20 sent to the servers that run them\n")
    equal(mesh.edit_reads(new), {"reads": 2, "whole": 1, "rows": 317000, "new": 160, "putIn": 131, "waiting": 5, "sent": 24}, "the read's line of the jar of 2026-11-30, added up")
    equal(mesh.edit_reads("[11:29:14] [Server thread/INFO]: Loaded 35334 block edits around cell -2,4,13\n"), {"reads": 1, "whole": 0, "rows": 35334, "oldLines": 1},
          "the line of the jars before it still counts as a read")
    equal(mesh.edit_reads("no reads here"), None, "a piece of log with none")
    four = ("Loaded 5 block edits in area a14,4 (whole): 5 new to this server, 4 put in, 0 waiting for their chunks, 0 sent to the servers that run them\n"
            "Loaded 40 block edits in area a15,3:1f1f1f1f1f1f1f1f (since the last read): 40 new to this server, 38 put in, 0 waiting for their chunks, 0 sent to the servers that run them\n"
            "Loaded 2535 block edits in area a16,2@s0007 (whole): 2535 new to this server, 0 put in, 0 waiting for their chunks, 2535 sent to the servers that run them\n"
            "Loaded 1138 block edits in area a-15,2@east:e0e0e0e0e0e0e0e0 (since the last read): 1135 new to this server, 0 put in, 0 waiting for their chunks, 1135 sent to the servers that run them\n")
    equal(mesh.edit_reads(four), {"reads": 4, "whole": 2, "rows": 3718, "new": 3715, "putIn": 42, "waiting": 0, "sent": 3670, "forOthers": 2, "forOthersRows": 3673},
          "the four names an area has in the jar that reads a server's own columns, and the reads made for another server")
    row = mesh.server_row({"id": "s0101"}, new + "[15:00:00] [Server thread/ERROR]: Encountered an unexpected exception\n[15:02:00] [Server thread/INFO]: Done (12.3s)! For help\n"
                          + meter(tps=19.3, at="15:02:10", feat=late(seam={"seamLetGos": 1})), context={"place": "centre"})
    equal((row["place"], row["interval"]["slow"][0]["causes"], row["interval"]["editReads"]["whole"], row["interval"]["ended"]),
          ("centre", ["let-go"], 1, {"crashed": 1, "stopping": 0, "started": 1}), "a server's row: its place, its slow lines, its reads, and that it ended and started")
    first = mesh.server_row({"id": "s0101"}, new + meter(), context={"counted": False})
    check("editReads" not in first["interval"] and "ended" not in first["interval"], "the end of a log read for the first time is not counted as this reading's")
    equal(mesh.seam_peers("\n".join([seam_line("s0100", 1, slips=40), seam_line("s0100", 0, need=160, slips=41), seam_line("out", 1), "something else"])),
          {"s0100": {"lines": 2, "held": 1, "needMost": 160, "slips": 41}, "out": {"lines": 1, "held": 1, "needMost": 80, "slips": 0}},
          "the seam's own lines, a neighbour each: in how many it was waited for, the most it was asked to keep up for, the slips so far")
    equal(mesh.seam_peers("\n".join([seam_line("s0100", 1, ticks=(1000, 10, 1)), seam_line("s0100", 1, ticks=(1180, 30, 2)), seam_line("out", 1)])),
          {"s0100": {"lines": 2, "held": 2, "needMost": 80, "slips": 0, "stepFirst": 1000, "stepLast": 1180, "freeFirst": 10, "freeLast": 30, "letGosFirst": 1, "letGosLast": 2},
           "out": {"lines": 1, "held": 1, "needMost": 80, "slips": 0}},
          "a jar that counts them: the ticks in step and out of it and the let-gos, as the piece's first and last line have them")


def test_layout():
    with tempfile.TemporaryDirectory() as tmp:
        run, grid = local_mesh(tmp, cols=3, rows=3, origin_x=-49, origin_z=157)
        near = mesh.neighbours(grid)
        equal((near["s0101"]["west"], near["s0101"]["east"], near["s0101"]["north"], near["s0101"]["south"], near["s0101"]["corners"], near["s0101"]["lines"], near["s0101"]["place"]),
              ("s0100", "s0102", "s0001", "s0201", ["s0000", "s0002", "s0200", "s0202"], 4, "centre"), "the middle of a 3 x 3: four line neighbours and four corners")
        equal((near["s0001"]["north"], near["s0001"]["south"], near["s0001"]["lines"], near["s0001"]["place"], near["s0001"]["corners"]), (None, "s0101", 3, "edge", ["s0100", "s0102"]),
              "an edge: three lines, two corners, the default's ground on the fourth side")
        equal((near["s0000"]["lines"], near["s0000"]["place"], near["s0000"]["corners"]), (2, "corner", ["s0101"]), "a corner: two lines that meet, one corner neighbour")
        equal(mesh.places(grid), {"centre": ["s0101"], "edge": ["s0001", "s0100", "s0102", "s0201"], "corner": ["s0000", "s0002", "s0200", "s0202"]}, "one centre, four edges, four corners")
        with quiet() as (out, _):
            mesh.main(["layout", "--run", str(run), "--json"])
        plan = json.loads(out.getvalue())
        centre = next(row for row in plan["servers"] if row["id"] == "s0101")
        equal((plan["cellBlocks"], plan["lines"], plan["x"], plan["z"]), (192, {"x": [-592, -400], "z": [2704, 2896]}, [-784, -209], [2512, 3087]), "the grid's blocks and its four lines")
        equal((centre["x"], centre["z"], centre["port"], centre["link"], centre["place"]), ([-592, -401], [2704, 2895], 25598 + 5, 25598 + 1000 + 5, "centre"),
              "a server's cell and, on one machine, a game and a link port of its own")
        equal(len({(row["port"], row["link"]) for row in plan["servers"]}), 10, "ten servers, ten pairs of ports")
        with quiet() as (out, _):
            mesh.main(["layout", "--run", str(run)])
        text = out.getvalue()
        check("lines at x -592, -400 and z 2704, 2896" in text and "-- centre: s0101; edge: s0001, s0100, s0102, s0201; corner: s0000, s0002, s0200, s0202" in text, f"the table's head and foot:\n{text}")
        check(re.search(r"s0101\s+centre\s+-592\.\.-401\s+2704\.\.2895\s+local\s+127\.0\.0\.1:25603\s+26603\s+s0100\s+s0102\s+s0001\s+s0201\s+s0000,s0002,s0200,s0202", text), f"the centre's row:\n{text}")
        check(re.search(r"out\s+default", text), "and the default's")
        with quiet() as (out, _):
            mesh.main(["plan", "--run", str(Path(tmp) / "p"), "--cols", "3", "--rows", "3"])
        check("plan: centre: s0101; edge: " in out.getvalue(), "`plan` says the places too")
    with tempfile.TemporaryDirectory() as tmp:
        _, two = local_mesh(tmp, cols=2, rows=2)
        equal(mesh.places(two), {"corner": ["s0000", "s0001", "s0100", "s0101"]}, "on a 2 x 2 every server is a corner")
    with tempfile.TemporaryDirectory() as tmp:
        _, strip = local_mesh(tmp, cols=3, rows=1)
        equal(mesh.places(strip), {"strip": ["s0001"], "end": ["s0000", "s0002"]}, "a grid one cell wide: its ends, and the ones between")
    with tempfile.TemporaryDirectory() as tmp:
        _, one = local_mesh(tmp, cols=1, rows=1)
        equal(mesh.places(one), {"alone": ["s0000"]}, "one cell")


def test_summary():
    rows = [mesh.server_row({"id": "a"}, meter(tps=20.0, p95=10, fleet=dict(FLEET, carryMsP99=20), feat=feat(seamWaits=5))),
            mesh.server_row({"id": "b"}, "\n".join([meter(tps=19.9, p95=20, fleet=FLEET, feat=feat(seamWaits=50, seamWaitMaxUs=7000)),
                                                    meter(tps=19.4, p95=55, fleet=dict(FLEET, carryMsP99=85, carryFailed=4), feat=feat(seamWaits=40))])),
            mesh.server_row({"id": "c"}, meter(tps=20.0, p95=12, fleet=dict(FLEET, carryMsP99=30))),
            mesh.server_row({"id": "d"}, "")]
    s = mesh.summarize(rows)
    equal((s["servers"], s["reporting"], s["players"], s["tpsMin"], s["tpsMinServer"], s["under19_5"], s["over50"]), (4, 3, 90, 19.4, "b", 1, 1), "the old sums")
    equal(s["fleet"]["carried"]["now"], 90, "carried, added up: it is players now")
    equal((s["fleet"]["carryFailed"]["sum"], s["fleet"]["carryFailed"]["worstServer"]), (6, "b"), "carryFailed and where")
    equal((s["fleet"]["carryMsP99"]["median"], s["fleet"]["carryMsP99"]["worst"], s["fleet"]["carryMsP99"]["worstServer"]), (30, 85, "b"), "a percentile: median and worst over servers")
    equal((s["feat"]["seamWaits"]["sum"], s["feat"]["seamWaits"]["worst"], s["feat"]["seamWaits"]["worstServer"]), (95, 90, "b"), "a feature's count: every line of every server, and the worst server")
    equal((s["feat"]["seamWaitMaxUs"]["worst"], s["feat"]["seamWaitMaxUs"]["worstServer"], s["feat"]["entitiesNow"]["now"]), (7000, "b", 240), "a longest, and what is there now")
    check("feat2" not in s and "boxPass" in s["feat"] and "mirEdit" in s["feat"], "feat, feat2 and feat3 are one list of keys")
    equal((s["meterLines"], s["tpsMinAnyLine"], s["p95WorstAnyLine"]), (2, 19.4, 55.0), "every line since the reading before")
    check("carried=90 carries=300" in mesh.totals_line(s["fleet"]) and "carryMsP99 median 30 worst 85 (b)" in mesh.totals_line(s["fleet"]), "the fleet line of the summary")
    line = mesh.features_line(s["feat"])
    check("seamWaits=95(b:90)" in line and "mirrorUs=4.5ms(b:3)" in line and "seamWaitMaxUs=7000(b)" in line and "entitiesNow=240" in line and "itemOut" not in line,
          f"the features line: what moved, times in ms, a longest with its server: {line}")
    check(line.index("mirBytes") < line.index("seamWaits"), "the largest first")
    equal(mesh.summarize([mesh.server_row({"id": "a"}, OLD)]).get("fleet"), None, "no fleet line for a jar without one")


def test_show():
    equal([mesh.show(v) for v in (1234567, 20.0, 19.45, 0.1, 3)], ["1234567", "20", "19.45", "0.1", "3"], "numbers are written in full")
    equal([mesh.show(v, True) for v in (1234567, 2500.5)], ["1,234,567", "2,500.5"], "and with thousands in a table")
    big = mesh.sum_stats(["ok crossings=1234567 play=3000", "ok crossings=7654321 play=12"])
    equal("crossings=" + mesh.show(big["crossings"]), "crossings=8888888", "a sum in the millions is not rounded")


def test_stats():
    replies = ["ok total=10 play=9 tick_ms_max=4 act_blocks_sent=12 act_blocks_ok=10 act_blocks_refused=2 act_skipped_no_item=1 crossings=7",
               "ok total=10 play=10 tick_ms_max=9 act_blocks_sent=8 act_blocks_ok=8 act_blocks_refused=0 act_skipped_no_item=0 act_new_thing=3 crossings=5", "no reply"]
    equal(mesh.sum_stats(replies), {"total": 20, "play": 19, "tick_ms_max": 9, "act_blocks_sent": 20, "act_blocks_ok": 18, "act_blocks_refused": 2,
                                    "act_skipped_no_item": 1, "crossings": 12, "act_new_thing": 3}, "every numeric key is added up, _max keeps the most")


def test_payload():
    with tempfile.TemporaryDirectory() as tmp:
        run, _ = local_mesh(tmp)
        tmp = Path(tmp)
        (tmp / "api.jar").write_bytes(b"api")
        (tmp / "launch.jar").write_bytes(b"launch")
        old = fake_jar(tmp / "old.jar")
        fleet = fake_jar(tmp / "fleet.jar", fleet_config=True, load_fields=("names", "flyAtY", "ground", "invulnerable", "kit"))
        both = fake_jar(tmp / "both.jar", fleet_config=True, fake_fleet=True, load_fields=("names", "flyAtY", "ground", "invulnerable", "kit"))
        (tmp / "kit.json").write_text(json.dumps({"minecraft:cobblestone": 64, "minecraft:water_bucket": 1}))
        base = ["payload", "--run", str(run), "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"), "--bots", "5", "--fake"]

        def config():
            return json.loads((run / "payload" / "config" / "crowdedkingdoms-server.json").read_text())

        refused = str(exits(mesh.main, base + ["--mod-jar", str(old)]))
        check("no cluster.fleetSession" in refused and "--session-mode home" in refused, f"fleet is the default: a jar without the switch is refused, and home is named: {refused}")
        equal(exits(mesh.main, base + ["--mod-jar", str(old), "--session-mode", "home"]), None, "home, asked for by name")
        equal(config()["cluster"], {"spawnWhereJoined": True, "presenceBlocks": 32, "redstone": True, "blockMirror": True, "relay": True, "sessionAtHome": True},
              "home writes what it wrote before fleet sessions (and no locator bar switch for a jar that has none)")
        equal(config()["loadAccounts"], {"names": "Load[0-9]+", "flyAtY": 210}, "load accounts as before")
        equal(mesh.run_record(run)["sessionMode"], "home", "run.json names the mode")
        base += ["--locator-bar", "rule"]
        equal(exits(mesh.main, base + ["--mod-jar", str(old), "--session-everywhere"]), None, "--session-everywhere still works")
        equal((config()["cluster"]["sessionAtHome"], "fleetSession" in config()["cluster"], mesh.run_record(run)["sessionMode"]), (False, False, "everywhere"), "everywhere")
        equal(exits(mesh.main, base + ["--mod-jar", str(old), "--session-mode", "everywhere"]), None, "--session-mode everywhere")
        check(isinstance(exits(mesh.main, base + ["--mod-jar", str(old), "--session-everywhere", "--session-mode", "fleet"]), str), "the alias and another mode are refused")
        check("no cluster.fleetSession" in str(exits(mesh.main, base + ["--mod-jar", str(old), "--session-mode", "fleet"])), "fleet on a jar without the switch is refused")
        check("in-memory CK" in str(exits(mesh.main, base + ["--mod-jar", str(fleet), "--session-mode", "fleet"])), "fleet with --fake is refused when the fake has no fleet")
        equal(exits(mesh.main, base + ["--mod-jar", str(fleet), "--session-mode", "fleet", "--force-session-mode"]), None, "and taken when forced")
        equal(mesh.run_record(run)["modJar"]["forced"], True, "run.json says it was forced")
        equal(exits(mesh.main, base + ["--mod-jar", str(both), "--session-mode", "fleet", "--label", "fleet 2x1", "--ground", "--vulnerable", "--kit", str(tmp / "kit.json"),
                                       "--load-accounts-json", '{"topUpSeconds": 30, "invulnerable": null}']), None, "fleet with --fake on a jar whose fake has fleet sessions")
        equal((config()["cluster"]["fleetSession"], config()["cluster"]["sessionAtHome"]), (True, False), "fleet: fleetSession on, sessionAtHome off")
        equal(config()["loadAccounts"], {"names": "Load[0-9]+", "ground": True, "kit": {"minecraft:cobblestone": 64, "minecraft:water_bucket": 1}, "topUpSeconds": 30},
              "ground has no flyAtY; the kit; the passthrough is laid over last and null leaves a key out")
        record = mesh.run_record(run)
        equal((record["label"], record["sessionMode"], record["modJar"]["sha256"], record["modJar"]["fakeFleetSession"]),
              ("fleet 2x1", "fleet", mesh.sha256_file(both), True), "run.json: the label, the mode, the jar's sha256")
        check("CROWDY" not in json.dumps({k: v for k, v in record.items()}) and "secret" not in json.dumps(record).lower(), "no secret in run.json")
        equal(len((run / "runs.jsonl").read_text().splitlines()), 5, "every payload made is a line of runs.jsonl")
        check("loadAccountsClass" not in json.dumps(record), "what was read of the jar's classes is not written into run.json")
        settings = json.loads((run / "settings.json").read_text())
        equal((settings["sessionMode"], settings["ground"], settings["flyAtY"]), ("fleet", True, 0), "settings.json")
        with quiet() as (_, err):
            mesh.main(base + ["--mod-jar", str(old), "--ground", "--session-mode", "home"])
        check("has no ground" in err.getvalue(), "a jar whose loadAccounts has no `ground` is said so")
        (tmp / "big-kit.json").write_text(json.dumps({f"minecraft:item_{i}": 1 for i in range(10)}))
        check("at most nine" in str(exits(mesh.main, base + ["--mod-jar", str(both), "--kit", str(tmp / "big-kit.json")])), "a kit of ten items is refused: the hotbar has nine slots")
        with quiet() as (_, err):
            mesh.main(base + ["--mod-jar", str(both), "--ground", "--load-accounts-json", '{"kitRefillSeconds": 30, "buildBox": {"above": 16, "below": 8, "insideGrid": true}}'])
        check("has no buildBox, kitRefillSeconds" in err.getvalue(), "a key the jar's loadAccounts does not have is named, whatever the key")
        equal(config()["loadAccounts"]["buildBox"], {"above": 16, "below": 8, "insideGrid": True}, "and is written all the same")
        # --cluster-json: one feature off to see what it costs; null leaves a key out; run.json keeps what was written.
        equal(exits(mesh.main, base + ["--mod-jar", str(old), "--session-mode", "home", "--cluster-json", '{"redstone": false, "presenceBlocks": 8, "relay": null}']), None, "--cluster-json is taken")
        equal(config()["cluster"], {"spawnWhereJoined": True, "presenceBlocks": 8, "redstone": False, "blockMirror": True, "sessionAtHome": True},
              "the cluster's switches with the object laid over them last")
        equal(mesh.run_record(run)["cluster"]["redstone"], False, "and run.json says what the servers were given")
        (tmp / "list.json").write_text("[1]")
        check("one JSON object" in str(exits(mesh.main, base + ["--mod-jar", str(old), "--session-mode", "home", "--cluster-json", str(tmp / "list.json")])), "--cluster-json that is not an object is refused")
        (tmp / "bad-kit.json").write_text(json.dumps({"minecraft:cobblestone": "many"}))
        check("a kit is one object" in str(exits(mesh.main, base + ["--mod-jar", str(both), "--kit", str(tmp / "bad-kit.json")])), "a kit that is not item id to count is refused")
        # The 3 x 3 rung's recipe: fleet sessions without being asked, and the locator bar off unless a flag turns it on.
        base = base[:-2]
        rung = fake_jar(tmp / "rung.jar", fleet_config=True, fake_fleet=True, locator=True)
        with quiet() as (out, err):
            mesh.main(base + ["--mod-jar", str(rung)])
        equal((config()["cluster"]["fleetSession"], config()["cluster"]["sessionAtHome"], config()["cluster"]["locatorBar"]), (True, False, "off"),
              "the default payload: fleet sessions, and cluster.locatorBar off")
        check("sessions: fleet; locator bar off;" in out.getvalue() and err.getvalue() == "", f"and it says so: {out.getvalue()}")
        equal((mesh.run_record(run)["sessionMode"], mesh.run_record(run)["cluster"]["locatorBar"], mesh.run_record(run)["modJar"]["locatorBar"]), ("fleet", "off", True),
              "run.json: the mode, the bar, and that the jar has the switch")
        equal(exits(mesh.main, base + ["--mod-jar", str(rung), "--locator-bar", "on"]), None, "--locator-bar on")
        equal(config()["cluster"]["locatorBar"], "on", "the flag turns it on")
        equal(exits(mesh.main, base + ["--mod-jar", str(rung), "--locator-bar", "rule"]), None, "--locator-bar rule")
        check("locatorBar" not in config()["cluster"], "rule writes nothing: the world's own game rule stands")
        equal(exits(mesh.main, base + ["--mod-jar", str(rung), "--cluster-json", '{"locatorBar": "on"}']), None, "--cluster-json over it")
        equal(config()["cluster"]["locatorBar"], "on", "--cluster-json is still laid over the switches last")
        with quiet() as (_, err):
            mesh.main(base + ["--mod-jar", str(both)])
        check("has no cluster.locatorBar" in err.getvalue() and "locatorBar" not in config()["cluster"], "a jar without the switch is given a file without it, and that is said")
        # Fluids stored as sources only: said in the config and the record; refused on a jar without the switch.
        equal(("blocks" in config(), record["blocks"]), (False, {}), "nothing of fluids unless asked")
        check("no blocks.fluidSourcesOnly" in str(exits(mesh.main, base + ["--mod-jar", str(both), "--fluid-sources-only"])), "sources-only on a jar without the switch is refused")
        sourced = fake_jar(tmp / "sources.jar", fleet_config=True, fake_fleet=True, sources=True)
        equal(exits(mesh.main, base + ["--mod-jar", str(sourced), "--fluid-sources-only"]), None, "and taken on a jar that has it")
        equal((config()["blocks"], mesh.run_record(run)["blocks"]), ({"fluidSourcesOnly": True}, {"fluidSourcesOnly": True}), "the config and run.json say it")
        # Stored edits read from CK's mark: the same shape. A jar with the fluid switch alone does not have it.
        check("no blocks.editCompleteThrough" in str(exits(mesh.main, base + ["--mod-jar", str(sourced), "--edit-complete-through"])), "the mark on a jar without the switch is refused")
        marked = fake_jar(tmp / "mark.jar", fleet_config=True, fake_fleet=True, sources=True, mark=True)
        equal(exits(mesh.main, base + ["--mod-jar", str(marked), "--edit-complete-through"]), None, "and taken on a jar that has it")
        equal((config()["blocks"], mesh.run_record(run)["blocks"]), ({"editCompleteThrough": True}, {"editCompleteThrough": True}), "alone, the config and run.json say it alone")
        equal(exits(mesh.main, base + ["--mod-jar", str(marked), "--fluid-sources-only", "--edit-complete-through"]), None, "both switches together")
        equal(config()["blocks"], {"fluidSourcesOnly": True, "editCompleteThrough": True}, "and both are written")
        equal(exits(mesh.main, base + ["--mod-jar", str(marked)]), None, "neither asked")
        check("blocks" not in config(), "and with neither asked the config has no blocks at all, as before")
        # A server's own reads of stored edits: the same shape, and one thing more. The mod's switch does nothing
        # without a fleet session, so a payload without one is refused.
        check("no blocks.editServerReads" in str(exits(mesh.main, base + ["--mod-jar", str(marked), "--edit-server-reads"])), "server reads on a jar without the switch are refused")
        reading = fake_jar(tmp / "reads.jar", fleet_config=True, fake_fleet=True, locator=True, sources=True, mark=True, reads=True)
        refused = str(exits(mesh.main, base + ["--mod-jar", str(reading), "--edit-server-reads", "--session-mode", "home"]))
        check("does nothing without a fleet session" in refused and "--session-mode home" in refused and "Ask for --session-mode fleet" in refused,
              f"server reads without a fleet session are refused, and the mode is named: {refused}")
        check("does nothing without a fleet session" in str(exits(mesh.main, base + ["--mod-jar", str(reading), "--edit-server-reads", "--cluster-json", '{"fleetSession": false}'])),
              "and with the fleet session switched off by --cluster-json too")
        with quiet() as (out, err):
            mesh.main(base + ["--mod-jar", str(reading), "--edit-server-reads"])
        equal((config()["blocks"], mesh.run_record(run)["blocks"], mesh.run_record(run)["tier"]), ({"editServerReads": True}, {"editServerReads": True}, {}),
              "alone, the config and run.json say it alone; on the in-memory CK there is no tier to read")
        check("stored edits read by the server rule, by each server as itself (its org token);" in out.getvalue() and err.getvalue() == "", f"and the payload's line says it: {out.getvalue()} {err.getvalue()}")
        equal(exits(mesh.main, base + ["--mod-jar", str(reading), "--edit-complete-through", "--edit-server-reads"]), None, "the mark and server reads together: the next mesh's two")
        equal(config()["blocks"], {"editCompleteThrough": True, "editServerReads": True}, "and both are written")
        equal(exits(mesh.main, base + ["--mod-jar", str(reading), "--fluid-sources-only", "--edit-complete-through", "--edit-server-reads"]), None, "all three")
        equal((config()["blocks"], config()["cluster"]["fleetSession"]), ({"fluidSourcesOnly": True, "editCompleteThrough": True, "editServerReads": True}, True),
              "all three are written, beside the fleet session server reads need")
        with quiet() as (out, _):
            mesh.main(base + ["--mod-jar", str(reading)])
        check("blocks" not in config() and "stored edits read by the server rule, with players' tokens;" in out.getvalue(), "none asked: no blocks, and the line says how edits are read")
        # On live CK a switch can be written for a tier whose API does not take it yet. With a versions command the
        # tier is read and an older API refuses the payload; without one that is said, loudly. The secrets file is a
        # stand-in: no key of it is a real one.
        (tmp / "secrets.env").write_text("CROWDY_API_ORIGIN=https://ck.dev.crowdedkingdoms.com\nCROWDY_ORG_TOKEN=stand-in\nCROWDY_ID_PEPPER=stand-in\nCROWDY_CLUSTER_SECRET=stand-in\n")
        live = [word for word in base if word != "--fake"] + ["--secrets-env", str(tmp / "secrets.env"), "--mod-jar", str(reading)]

        def tier(*lines):
            script = tmp / "versions.sh"
            script.write_text("#!/bin/sh\n" + "".join(f"echo '{line}'\n" for line in lines))
            script.chmod(0o755)
            return ["--versions-cmd", str(script)]

        with quiet() as (out, err):
            mesh.main(live + ["--edit-complete-through", "--edit-server-reads"])
        check("NOT CHECKED: --edit-server-reads needs an Application API of v2.101.0 or later" in err.getvalue()
              and "NOT CHECKED: --edit-complete-through needs an Application API of v2.97.0 or later" in err.getvalue() and "mesh.py switches" in err.getvalue(),
              f"with no versions command each switch is said as not checked, and what to run after the first start: {err.getvalue()}")
        equal(mesh.run_record(run)["tier"], {"editCompleteThrough": {"least": "v2.97.0", "checked": False}, "editServerReads": {"least": "v2.101.0", "checked": False}},
              "and run.json says it was not checked")
        check("the same token reads the app's stored edits" in out.getvalue(), "the org token's part is said")
        old_api = tier("ck-api host-1 v2.100.0 since Sat 2026-12-05 19:00:26 UTC", "api-instance api-1 ReadyForClients v2.100.0 last written t", "api-instance api-3 Offline v2.94.0")
        refused = str(exits(mesh.main, live + ["--edit-server-reads"] + old_api))
        check("--edit-server-reads needs an Application API of v2.101.0 or later" in refused and "api-1 v2.100.0" in refused and "api-3" not in refused and "Leave --edit-server-reads out" in refused,
              f"an API that takes players and is older than the switch needs refuses the payload; an instance that is offline is not counted: {refused}")
        equal(exits(mesh.main, live + ["--edit-complete-through"] + old_api), None, "the mark needs v2.97.0, which that tier has")
        equal(mesh.run_record(run)["tier"], {"editCompleteThrough": {"least": "v2.97.0", "checked": True, "instances": {"api-1": "v2.100.0"}}}, "and run.json names what was read")
        check("--edit-complete-through needs an Application API of v2.97.0" in str(exits(mesh.main, live + ["--edit-complete-through"] + tier("api-instance api-1 ReadyForClients v2.96.1"))),
              "the mark on a tier before v2.97.0 is refused the same way")
        with quiet() as (_, err):
            mesh.main(live + ["--edit-complete-through", "--edit-server-reads"] + tier("api-instance api-1 ReadyForClients v2.101.0", "api-instance api-2 ReadyForClients v2.101.0"))
        equal((err.getvalue(), mesh.run_record(run)["tier"]["editServerReads"]), ("", {"least": "v2.101.0", "checked": True, "instances": {"api-1": "v2.101.0", "api-2": "v2.101.0"}}),
              "a tier that takes both: nothing is said as unchecked, and run.json names the instances")
        with quiet() as (_, err):
            mesh.main(live + ["--edit-server-reads"] + tier("ck-api host-1 v2.101.0 since Sat 2026-12-05 19:00:26 UTC"))
        check("NOT CHECKED: --edit-server-reads" in err.getvalue() and "printed no line" in err.getvalue(), "a versions command with no `api-instance` line: not checked, and said")
        check("stand-in" not in json.dumps(mesh.run_record(run)) and "CROWDY" not in json.dumps(mesh.run_record(run)), "and still no secret in run.json")


def test_switches():
    """What the servers' logs say of the two stored-edit switches, against what the payload asked: `switches`."""
    equal(mesh.api_versions("ck-api one v1 since x\napi-instance api-1 ReadyForClients v2.101.0 last written t\napi-instance api-3 Offline v2.94.0\napi-instance api-4 Starting\n"),
          {"api-1": ("ReadyForClients", (2, 101, 0)), "api-3": ("Offline", (2, 94, 0)), "api-4": ("Starting", None)}, "the API's instances with their versions, as a versions command prints them")
    head = "[12:00:00] [main/INFO]: Loading Minecraft 26.3 with Fabric Loader 0.19.5"
    mark = ("[12:00:02] [Server thread/INFO]: Crowded Kingdoms server: reads of stored edits ask from CK's mark of how far the read before was complete "
            "(blocks.editCompleteThrough), and each area is read by the server's own rule every 1800 s as a check")
    reads = ("[12:00:03] [Server thread/INFO]: Crowded Kingdoms server: reads stored block edits as itself, with its org token, where Crowded Kingdoms takes that, "
             "and with a player's token where it does not (blocks.editServerReads)")
    no_fleet = ("[12:00:03] [Server thread/INFO]: Crowded Kingdoms server: blocks.editServerReads is on and does nothing without a fleet session (cluster.fleetSession): "
                "stored block edits are read with players' tokens")
    started = "[12:00:04] [Server thread/INFO]: Stored block edits: this server reads its own ground as it starts, as itself: 9 areas"
    refused = ("[12:00:05] [crowdedkingdoms-edits/INFO]: Stored block edits: Crowded Kingdoms does not let this server read them as itself here (ORG_TOKEN_NOT_ALLOWED; an "
               "Application API from v2.101.0 takes an org token that holds fleet:session). It reads with its players' tokens, as before, and asks as itself again every 30 minutes")
    again = "[12:31:00] [crowdedkingdoms-edits/INFO]: Stored block edits: Crowded Kingdoms lets this server read them as itself now; it reads with its org token"
    unanswered = ("[12:00:06] [crowdedkingdoms-edits/INFO]: Crowded Kingdoms does not say how far a read of stored edits is complete here (completeThrough, an Application API "
                  "before v2.97.0)")
    text = "\n".join([head, no_fleet, meter(), head, mark, reads, started, refused, meter()])
    equal(mesh.since_start(text).count("Loading Minecraft"), 1, "a log is read from its last start")
    said = mesh.switch_said(mesh.since_start(text))
    equal((said["mark"], said["reads"], said["readsNoFleet"], said["startRead"], said["startAreas"], said["readsRefused"], said["refusedCodes"], said["readsAgain"], said["markUnanswered"]),
          (1, 1, 0, 1, 9, 1, {"ORG_TOKEN_NOT_ALLOWED": 1}, 0, 0), "the lines of the last start: the mark, the server's own reads, its ground read as it started, a refusal with CK's code")
    equal(mesh.switch_said(text)["readsNoFleet"], 1, "and the whole log has the earlier start's line too")
    good = mesh.switch_said("\n".join([head, mark, reads, started]))
    default = mesh.switch_said("\n".join([head, mark, reads]))
    both = {"editCompleteThrough": True, "editServerReads": True}
    lines, problems = mesh.switch_findings(both, {"out": default, "s0000": good, "s0001": good})
    equal(problems, [], "every server says both: nothing to tell")
    check("blocks.editCompleteThrough asked: 3 of 3 servers say they read stored edits from CK's mark" in lines[0]
          and "blocks.editServerReads asked: 3 of 3 servers say they read stored edits as themselves; 2 read their own ground as they started (18 areas" in lines[1]
          and "CK refused the read on 0" in lines[1], f"and the two lines say how many: {lines}")
    lines, problems = mesh.switch_findings(both, {"out": default, "s0000": said, "s0001": mesh.switch_said(head), "s0002": mesh.switch_said("\n".join([head, mark, no_fleet])),
                                                  "s0003": mesh.switch_said("\n".join([head, mark, unanswered, reads, refused, again])), "s0004": None})
    check(any(line.startswith("s0004: its log was not read") for line in problems), "a server whose log was not read is a problem")
    check(any(line.startswith("s0000: CK refused its read as itself (ORG_TOKEN_NOT_ALLOWED 1") for line in problems), f"a server CK refuses reads the old way, and that is named: {problems}")
    check(sum(1 for line in problems if line.startswith("s0001: says nothing of")) == 2, "a server that says nothing of a switch that was asked: once for each switch")
    check(any(line.startswith("s0002: blocks.editServerReads is on and does nothing") for line in problems), "a server with the switch on and no fleet session")
    check(any(line.startswith("s0003: CK does not answer the mark here") for line in problems) and not any(line.startswith("s0003: CK refused") for line in problems)
          and any(line.startswith("s0003: CK refused its read as itself (ORG_TOKEN_NOT_ALLOWED 1) and has taken it again since") for line in lines),
          f"an API that does not answer the mark is a problem; a refusal CK has taken back since is told and is none: {problems} {lines}")
    lines, problems = mesh.switch_findings({}, {"s0000": good, "s0001": mesh.switch_said(head)})
    check(len(problems) == 2 and all(line.startswith("s0000: says it reads") and "did not ask for" in line for line in problems), f"a switch on that the payload did not ask for is told too: {problems}")
    equal(mesh.switch_findings({}, {"s0000": mesh.switch_said(head)})[1], [], "nothing asked and nothing said: no problem")
    with tempfile.TemporaryDirectory() as tmp:
        logs = {"out": "\n".join([head, mark, reads, meter(players=0)]), "s0000": "\n".join([head, no_fleet, head, mark, reads, started, meter()]),
                "s0001": "\n".join([head, mark, reads, started, meter()])}
        run, grid = local_mesh(tmp, logs=logs)
        (run / "run.json").write_text(json.dumps({"blocks": both}))
        with quiet() as (out, _):
            mesh.main(["switches", "--run", str(run)])
        check("switches: blocks.editServerReads asked: 3 of 3 servers" in out.getvalue() and "switches: every server says what the payload asked" in out.getvalue(),
              f"a local mesh's logs, read from each server's last start: {out.getvalue()}")
        (run / "local" / "s0001" / "server.log").write_text("\n".join([head, mark, reads, started, refused, meter()]) + "\n")
        equal(exits(mesh.main, ["switches", "--run", str(run)]), 1, "a server on which a switch does nothing: the exit is 1")
        with quiet() as (out, _):
            try:
                mesh.main(["switches", "--run", str(run), "--json"])
            except SystemExit:
                pass
        check("switches: NOT AS ASKED: s0001: CK refused its read as itself (ORG_TOKEN_NOT_ALLOWED 1" in out.getvalue() and '"problems": ["s0001: CK refused' in out.getvalue(),
              f"and it is named, on a line and in --json: {out.getvalue()}")
        (run / "run.json").write_text(json.dumps({"blocks": {}}))
        equal(exits(mesh.main, ["switches", "--run", str(run)]), 1, "a payload that asked for neither, on servers that say both: told, exit 1")
    # `watch` shows the rows left alone after an edit on a line of their own, with the most a server may remember.
    with tempfile.TemporaryDirectory() as tmp:
        held = " feat11[editReplacedLeft=1 editReplacedKeptNow={} editHeardNoted=4 editHeardLeft=2 editHeardKeptNow={}]"
        logs = {"out": meter(players=0), "s0000": meter(extra=held.format(210, 3)), "s0001": meter(extra=held.format(40, 0))}
        run, _ = local_mesh(tmp, logs=logs)
        with quiet() as (out, _):
            mesh.main(["watch", "--run", str(run), "--all"])
        check("-- rows a read left alone after an edit (feat11), in the meter lines since the reading before: after an own edit 2, after a heard one 4; heard edits noted 8; "
              "remembered now: own 250 (most on one server 210 of 65,536, 0.3%, s0000), heard 3 (most on one server 3 of 65,536, 0.0%, s0000)" in out.getvalue(),
              f"watch's line for feat11: {out.getvalue()}")
        equal(mesh.held_line({"seamWaits": {"sum": 3, "worst": 3, "worstServer": "s0000", "servers": 1}}), "", "and none on a mesh whose jars have no feat11")


def test_config_switches():
    """The mod's other switches: `payload` lays them over the config, each key checked against the jar's own config
    classes; `switches` reads them back from the config every server wrote as it started."""
    fields = mesh.class_fields(class_file("a/B", {"early": "Z", "presenceBlocks": "I"}))
    equal(fields, {"early": "Z", "presenceBlocks": "I"}, "a class's own fields with their kinds, the static one left out")
    try:
        mesh.class_fields(b"\xca\xfe not a class")
        check(False, "bytes that are not a class were read as one")
    except ValueError:
        check(True, "bytes that are not a class raise")
    with tempfile.TemporaryDirectory() as tmp:
        run, _ = local_mesh(tmp)
        tmp = Path(tmp)
        (tmp / "api.jar").write_bytes(b"api")
        (tmp / "launch.jar").write_bytes(b"launch")
        new = real_jar(tmp / "new.jar")
        before = real_jar(tmp / "before.jar", takes=False, sign_in=("lineMessage", "queueTicket"))
        stand_in = fake_jar(tmp / "stand-in.jar", fleet_config=True, fake_fleet=True, locator=True)
        got = mesh.config_fields(new)
        check(got["cluster"]["refuseTooBigTakes"] == "Z" and got["signIn"] == {"lineMessage": "Z", "queueTicket": "Z", "early": "Z"} and got[""]["environment"] == "Ljava/lang/String;",
              f"the keys a jar's config has, by section: {got}")
        equal(mesh.config_fields(stand_in), None, "a stand-in jar, whose classes are not class files: nothing can be read")
        base = ["payload", "--run", str(run), "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"), "--bots", "5", "--fake"]

        def config():
            return json.loads((run / "payload" / "config" / "crowdedkingdoms-server.json").read_text())

        # Nothing asked: the config says nothing of them, and the jar's own defaults stand.
        with quiet() as (out, err):
            mesh.main(base + ["--mod-jar", str(new)])
        check("refuseTooBigTakes" not in config()["cluster"] and "signIn" not in config() and mesh.run_record(run)["config"] == {},
              f"nothing asked: nothing written, and run.json says nothing was laid over: {config()}")
        check("is refused where the jar has the rule (cluster.refuseTooBigTakes left to the jar's own default" in out.getvalue()
              and "none, so signIn.* run as the jar has them" in out.getvalue() and err.getvalue() == "", f"and the payload's last line says so: {out.getvalue()}")
        # The takes' switch, off for a comparison run.
        with quiet() as (out, err):
            mesh.main(base + ["--mod-jar", str(new), "--no-refuse-too-big-takes"])
        equal((config()["cluster"]["refuseTooBigTakes"], mesh.run_record(run)["config"], mesh.run_record(run)["cluster"]["refuseTooBigTakes"], mesh.run_record(run)["environment"]),
              (False, {"cluster.refuseTooBigTakes": False}, False, "dev"), "--no-refuse-too-big-takes writes it off, in the config and in run.json, which names the environment written")
        check("is MADE (cluster.refuseTooBigTakes off: a comparison run" in out.getvalue().splitlines()[-1] and err.getvalue() == "", f"and the payload's last line says it loudly: {out.getvalue()}")
        refused = str(exits(mesh.main, base + ["--mod-jar", str(before), "--no-refuse-too-big-takes"]))
        check("has no cluster.refuseTooBigTakes in its config: its servers would ignore it" in refused, f"on a jar without the switch it is refused: {refused}")
        check("ask for one" in str(exits(mesh.main, base + ["--mod-jar", str(new), "--no-refuse-too-big-takes", "--config-json", '{"cluster": {"refuseTooBigTakes": true}}'])),
              "the flag and --config-json saying two things are refused")
        # --config-json: any key of the config, each checked.
        with quiet() as (out, err):
            mesh.main(base + ["--mod-jar", str(new), "--config-json", '{"signIn": {"queueTicket": true, "early": false}, "cluster": {"showLines": true}}'])
        equal((config()["signIn"], config()["cluster"]["showLines"], mesh.run_record(run)["config"]),
              ({"queueTicket": True, "early": False}, True, {"signIn.queueTicket": True, "signIn.early": False, "cluster.showLines": True}),
              "--config-json lays its keys over the config, and run.json keeps them by their path")
        check("cluster.showLines=true, signIn.early=false, signIn.queueTicket=true" in out.getvalue().splitlines()[-1] and "mesh.py switches" in out.getvalue().splitlines()[-1],
              f"and they are named in the payload's last line: {out.getvalue()}")
        (tmp / "over.json").write_text(json.dumps({"signIn": {"lineMessage": False}}))
        equal(exits(mesh.main, base + ["--mod-jar", str(new), "--config-json", str(tmp / "over.json")]), None, "from a file too")
        equal(config()["signIn"], {"lineMessage": False}, "which is laid over the same way")
        refused = str(exits(mesh.main, base + ["--mod-jar", str(before), "--config-json", '{"signIn": {"early": false}}']))
        check("has no signIn.early in its config" in refused, f"a key the jar does not have is refused: {refused}")
        check("has no signIn.erly" in str(exits(mesh.main, base + ["--mod-jar", str(new), "--config-json", '{"signIn": {"erly": false}}'])), "so is a key spelt wrong")
        check("has no cluster.NOT_A_KEY" in str(exits(mesh.main, base + ["--mod-jar", str(new), "--config-json", '{"cluster": {"NOT_A_KEY": "x"}}'])), "and a static field, which is no key")
        refused = str(exits(mesh.main, base + ["--mod-jar", str(new), "--config-json", '{"signIn": {"queueTicket": "yes"}}']))
        check('signIn.queueTicket is "yes"' in refused and "on or off (true or false)" in refused and "starts on the mod's defaults" in refused, f"a value of another kind is refused, and why: {refused}")
        check("a number" in str(exits(mesh.main, base + ["--mod-jar", str(new), "--config-json", '{"blocks": {"fluidOrderSeconds": true}}'])), "on or off where a number belongs is refused too")
        for text, words in (('{"environment": "test"}', "environment is the tier's, and this tooling builds a mesh for dev only"), ('{"testOfflineMode": true}', "the tier's"),
                            ('{"environments": {"dev": {"appId": "2"}}}', "the tier's"), ('{"blocks": {"editServerReads": true}}', "set by --edit-server-reads, which checks it"),
                            ('{"cluster": {"fleetSession": false}}', "set by --session-mode"), ('{"loadAccounts": {"ground": true}}', "set by --load-accounts-json"),
                            ('{"viewDistanceBlocks": 64}', "set by --ck-view"),
                            ('{"signIn": {"early": null}}', "A key left out keeps the jar's own default")):
            refused = str(exits(mesh.main, base + ["--mod-jar", str(new), "--config-json", text]))
            check(words in refused, f"--config-json {text} is refused ({words}): {refused}")
        (tmp / "list.json").write_text('["signIn"]')
        check("one JSON object of the server config's sections" in str(exits(mesh.main, base + ["--mod-jar", str(new), "--config-json", str(tmp / "list.json")])), "what is not an object is refused")
        # A jar whose config cannot be read: nothing is checked, and that is said last.
        with quiet() as (out, err):
            mesh.main(base + ["--mod-jar", str(stand_in), "--no-refuse-too-big-takes"])
        check(err.getvalue().startswith("payload: NOT CHECKED: this jar's config could not be read, so nothing says it has cluster.refuseTooBigTakes") and "mesh.py switches" in err.getvalue(),
              f"a jar that cannot be read: written, and said as not checked: {err.getvalue()}")

    # What every server wrote back, against what was asked.
    head = "[12:00:00] [main/INFO]: Loading Minecraft 26.3 with Fabric Loader 0.19.5"
    early_off = "[12:00:02] [Server thread/INFO]: Crowded Kingdoms server: a player whose sign-in is near its end has their session ended before they are signed in again, as until 2026-12-06 (signIn.early is off)"
    ticket_on = "[12:00:02] [Server thread/INFO]: Crowded Kingdoms server: a sign-in told to wait in CK's sign-in line goes again with its ticket (signIn.queueTicket)"
    said = mesh.config_said(json.dumps(server_config()))
    equal((said["written"], said["environment"], said["cluster.refuseTooBigTakes"], said["signIn.early"], said["signIn.queueTicket"], "environments" in said),
          (True, "dev", True, True, False, False), "a server's config as it wrote it, by path; the environments are not kept")
    equal((mesh.config_said("{"), mesh.config_said(None), mesh.config_said(json.dumps({"environment": "dev", "cluster": {}}))["written"]), (None, None, False),
          "what is not the file is none; a payload's own file, which no server has written back, says so")
    default = {sid: said for sid in ("out", "s0000", "s0001")}
    logs = {sid: head for sid in default}
    lines, problems = mesh.config_findings({}, default, logs)
    equal(problems, [], "nothing asked, and every server on the jar's defaults: nothing to tell")
    check(lines[0] == "environment: 3 of 3 servers run `dev`, as the payload wrote"
          and lines[1] == "cluster.refuseTooBigTakes not asked (the jar's own default): of 3 servers, on on 3; a server's log says nothing of it, so this is its config alone"
          and lines[2] == "signIn.early not asked (the jar's own default): of 3 servers, on on 3" and "signIn.queueTicket not asked (the jar's own default): of 3 servers, off on 3" in lines[4],
          f"a line for the environment and for each switch: {lines}")
    off = mesh.config_said(json.dumps(server_config(cluster__refuseTooBigTakes=False)))
    lines, problems = mesh.config_findings({"cluster.refuseTooBigTakes": False}, {"out": off, "s0000": off, "s0001": off}, logs)
    check(problems == [] and lines[1].startswith("cluster.refuseTooBigTakes asked off: of 3 servers, off on 3"), f"asked off and off everywhere: {lines} {problems}")
    older = mesh.config_said(json.dumps(server_config(cluster__refuseTooBigTakes=None)))
    lines, problems = mesh.config_findings({"cluster.refuseTooBigTakes": False}, {"out": off, "s0000": said, "s0001": older, "s0002": None,
                                                                                  "s0003": mesh.config_said(json.dumps({"environment": "dev", "cluster": {}}))}, logs)
    check("off on 1; on on 1" in lines[1] or "on on 1; off on 1" in lines[1], f"the servers by what they run: {lines[1]}")
    check("1 have no such key (a jar without the switch)" in lines[1], "and those whose jar has no such key")
    check("s0000: runs cluster.refuseTooBigTakes on, and the payload asked off" in problems, f"a server that runs it another way than asked: {problems}")
    check(any(line.startswith("s0001: has no cluster.refuseTooBigTakes in the config it wrote (a jar without the switch)") for line in problems), "a server whose jar ignores what was asked")
    check("s0002: its config was not read" in problems and any(line.startswith("s0003: has not written its config back") for line in problems), "a config not read, and one no server has written back")
    lines, problems = mesh.config_findings({}, {"out": said, "s0000": said, "s0001": off}, logs)
    check(problems == ["the servers do not agree on cluster.refuseTooBigTakes, which the payload did not ask: off on s0001; on on out, s0000"], f"a mesh that runs two ways, though nobody asked: {problems}")
    prod = mesh.config_said(json.dumps(server_config(environment="prod")))
    lines, problems = mesh.config_findings({}, {"out": said, "s0000": prod}, logs)
    check(lines[0] == "environment: 1 of 2 servers run `dev`, as the payload wrote" and any(line.startswith("s0000 (prod): runs another environment than the payload wrote: it could not read its config")
                                                                                         for line in problems), f"a server that started on the mod's defaults is named: {problems}")
    # The log beside the config, for the two switches a server speaks of.
    signed = mesh.config_said(json.dumps(server_config(signIn__early=False, signIn__queueTicket=True)))
    asked = {"signIn.early": False, "signIn.queueTicket": True}
    equal(mesh.config_findings(asked, {"s0000": signed}, {"s0000": "\n".join([head, early_off, ticket_on])})[1], [], "the config and the log agree")
    problems = mesh.config_findings(asked, {"s0000": signed}, {"s0000": head})[1]
    equal(problems, ["s0000: its log says signIn.early is on and its config says off", "s0000: its log says signIn.queueTicket is off and its config says on"],
          "a config that says one thing and a log that says another")
    equal(mesh.config_findings({}, {"s0000": said}, {"s0000": "\n".join([head, early_off])})[1], ["s0000: its log says signIn.early is off and its config says on"], "the other way round")
    # A JVM flag of the payload wins over the file.
    equal(mesh.flag_overrides(["-Xmx2G", "-Dcrowdedkingdoms.server.refuseTooBigTakes=false", "-Dcrowdedkingdoms.server.signInQueueTicket=true", "-Dcrowdedkingdoms.server.fakeEditLog=true"]),
          {"cluster.refuseTooBigTakes": False, "signIn.queueTicket": True}, "the switches a run's JVM flags set")
    lines, problems = mesh.config_findings({}, {"s0000": said}, {"s0000": "\n".join([head, ticket_on])}, ["-Dcrowdedkingdoms.server.refuseTooBigTakes=false", "-Dcrowdedkingdoms.server.signInQueueTicket=true"])
    check(problems == [] and "off on 1" in lines[1] and "-Dcrowdedkingdoms.server.refuseTooBigTakes=false in the payload's flags wins over the file" in lines[1], f"a flag wins, and is said: {lines}")
    problems = mesh.config_findings({"cluster.refuseTooBigTakes": True}, {"s0000": said}, {"s0000": head}, ["-Dcrowdedkingdoms.server.refuseTooBigTakes=false"])[1]
    equal(problems, ["s0000: runs cluster.refuseTooBigTakes off, and the payload asked on (a JVM flag of the payload wins over its file)"], "a flag against what was asked")
    # A key --config-json laid over that is none of the four is read back too.
    lines, problems = mesh.config_findings({"cluster.showLines": True}, {"s0000": mesh.config_said(json.dumps(server_config(cluster__showLines=True))), "s0001": said}, logs)
    check(any(line.startswith("cluster.showLines asked on: of 2 servers, on on 1; 1 have no such key") for line in lines) and any(line.startswith("s0001: has no cluster.showLines") for line in problems),
          f"any key that was asked: {lines} {problems}")

    # `switches`, on a local mesh's own folders.
    with tempfile.TemporaryDirectory() as tmp:
        run, grid = local_mesh(tmp, logs={sid: "\n".join([head, meter()]) for sid in ("out", "s0000", "s0001")})
        (run / "run.json").write_text(json.dumps({"blocks": {}, "config": {}}))
        with quiet() as (out, _):
            mesh.main(["switches", "--run", str(run)])
        check("switches: cluster.refuseTooBigTakes not asked (the jar's own default): of 3 servers, on on 3" in out.getvalue()
              and "switches: environment: 3 of 3 servers run `dev`" in out.getvalue() and "switches: every server says what the payload asked" in out.getvalue(),
              f"a mesh on the jar's defaults: {out.getvalue()}")
        (run / "run.json").write_text(json.dumps({"blocks": {}, "config": {"cluster.refuseTooBigTakes": False}}))
        equal(exits(mesh.main, ["switches", "--run", str(run)]), 1, "asked off and on everywhere: the exit is 1")
        for server in grid["servers"]:
            (run / "local" / server["id"] / "config" / "crowdedkingdoms-server.json").write_text(json.dumps(server_config(cluster__refuseTooBigTakes=False)))
        with quiet() as (out, _):
            mesh.main(["switches", "--run", str(run), "--json"])
        check("switches: cluster.refuseTooBigTakes asked off: of 3 servers, off on 3" in out.getvalue() and '"cluster.refuseTooBigTakes": false' in out.getvalue()
              and "appId" not in out.getvalue() and "origin" not in out.getvalue(), f"asked off and off everywhere; --json keeps the keys that were read and nothing else of a config: {out.getvalue()}")
        # A cluster key laid over with --cluster-json is asked too.
        (run / "run.json").write_text(json.dumps({"blocks": {}, "config": {}, "cluster": {"refuseTooBigTakes": True}}))
        equal(exits(mesh.main, ["switches", "--run", str(run)]), 1, "what --cluster-json asked is checked the same way")
        (run / "local" / "s0001" / "config" / "crowdedkingdoms-server.json").unlink()
        (run / "run.json").write_text(json.dumps({"blocks": {}, "config": {"cluster.refuseTooBigTakes": False}}))
        with quiet() as (out, _):
            try:
                mesh.main(["switches", "--run", str(run)])
            except SystemExit:
                pass
        check("switches: NOT AS ASKED: s0001: its config was not read" in out.getvalue(), f"a server with no config: {out.getvalue()}")


# The gate of a record that cannot be saved, as the mod's jar of 2026-12-07 writes it (cks-minecraft-mod PR 122).
FEAT12 = " feat12[unsavedGates={gates} unsavedGateUs={gateUs} unsavedMeasures={measures} unsavedMeasureUs={measureUs} unsavedStops={stops} unsavedCameBack={back} unsavedSwaps={swaps} unsavedWeighings={weighings} unsavedTakeAsks={asks} unsavedTakeAskUs={askUs}]"


def feat12(gates=400, gateUs=8000, measures=0, measureUs=0, stops=0, back=0, swaps=0, weighings=12, asks=90, askUs=2250):
    return FEAT12.format(gates=gates, gateUs=gateUs, measures=measures, measureUs=measureUs, stops=stops, back=back, swaps=swaps, weighings=weighings, asks=asks, askUs=askUs)


def test_unsaved_record():
    """The meter's group for a record that cannot be saved (feat12) in `watch` and in the hold's report, the players
    the servers' lines name, and a group this version of the tooling does not know."""
    quiet_line = mesh.unsaved_line(mesh.summarize([mesh.server_row({"id": "s0000"}, meter(extra=feat12()))])["feat"])
    equal(quiet_line, "a record that cannot be saved (feat12), in the meter lines since the reading before: things stopped 0, items that came back out of containers 0, swaps not made 0, "
                      "records encoded to learn whether they fit 0 (these four read 0 while every record is saved and no player carries much); packets that can take or give asked 400 at "
                      "20 millionths of a second each, pick-ups asked about 90 at 25 millionths of a second each, stacks weighed 12", "watch's line for feat12 on a mesh where nothing is stopped")
    equal(mesh.unsaved_line({"seamWaits": {"sum": 3, "worst": 3, "worstServer": "s0000", "servers": 1}}), "", "and none on a mesh whose jars have no feat12")
    equal(sorted(mesh.KNOWN_GROUPS, key=lambda name: int(name[4:] or 1))[-1], "feat12", "the groups this version has a line for end at feat12")
    with tempfile.TemporaryDirectory() as tmp:
        new = " feat13[shinyThings=5 shinyUs=1200 shinyMaxUs={most} shinyNow={now}]"
        logs = {"out": meter(players=0, extra=feat12(gates=0, gateUs=0, asks=0, askUs=0, weighings=0)),
                "s0000": meter(extra=feat12(stops=7, back=3, swaps=2, measures=4, measureUs=140000) + new.format(most=900, now=2)),
                "s0001": meter(extra=feat12() + new.format(most=400, now=1))}
        run, _ = local_mesh(tmp, logs=logs)
        with quiet() as (out, _):
            mesh.main(["watch", "--run", str(run), "--all"])
        check("-- a record that cannot be saved (feat12), in the meter lines since the reading before: things stopped 7 (most on s0000: 7), items that came back out of containers 3, "
              "swaps not made 2, records encoded to learn whether they fit 4 at 35000 millionths of a second each" in out.getvalue(), f"watch, with players stopped: {out.getvalue()}")
        check("-- feat13[...]: a group this version of the tooling does not know (read the mod's docs/mesh-feature-meter.md for it); its keys as the meter wrote them, added up over the "
              "servers that write it: shinyThings=10 shinyUs=2400 shinyNow=3; shinyMaxUs median 900 worst 900 (s0000)" in out.getvalue(), f"watch shows a group it does not know, every key: {out.getvalue()}")
        check("-- feat13[...] since the servers started" not in out.getvalue() and "-- featUnknown" not in out.getvalue(), "and shows it once, as what it is")
        equal(sorted(mesh.summarize(mesh.read_servers(run, mesh.load(run)))["featUnknown"]), ["feat13"], "and a reading's summary keeps it under its own name, for --json and --out")
    with tempfile.TemporaryDirectory() as tmp:
        known = {"s0000": meter(extra=feat12()), "s0001": meter(extra=feat12()), "out": meter(players=0, extra=feat12())}
        run, _ = local_mesh(tmp, logs=known)
        with quiet() as (out, _):
            mesh.main(["watch", "--run", str(run), "--all"])
        check("does not know" not in out.getvalue() and "featUnknown" not in json.dumps(mesh.summarize(mesh.read_servers(run, mesh.load(run)))), "a mesh with the known groups alone: no such line")

    # The hold's report.
    too_big = "[12:00:03] [Server thread/WARN]: Crowded Kingdoms cluster: Load7's record is 1184 KB, over 1024 KB: nothing leaves them until it is saved"
    gave = "[12:00:04] [Server thread/WARN]: Crowded Kingdoms cluster: a give of Load8's has waited too long for a save CK takes: nothing more leaves them until one is taken"
    session = "[12:00:05] [Server thread/WARN]: Crowded Kingdoms cluster: no save of Load9's record could be made for 5 s (their session is being opened again): nothing leaves them until one is taken"
    back = ("[12:00:04] [Server thread/WARN]: Crowded Kingdoms save order: Load8's record is not saved, and CK's copy still has what they put away since it was: 6 items came back to them; "
            "2 items had been moved on and stay (they are in the record too until it is saved)")
    taken = ("[12:00:06] [Server thread/WARN]: Crowded Kingdoms save order: Load7's record was not saved after they gave things to the world, and CK's copy still has them: "
             "1 entities and 3 items taken back out of the world")
    said = holdlog.unsaved_players("\n".join([too_big, too_big.replace("12:00:03", "11:00:00"), gave, session, back, taken]), "12:00:00", "12:00:59")
    equal((dict(said["tooBig"]), said["tooBigKb"], said["limitKb"], dict(said["giveWaited"]), dict(said["noSession"]), dict(said["cameBack"]), dict(said["takenBack"])),
          ({"Load7": 1}, 1184, 1024, {"Load8": 1}, {"Load9": 1}, {"Load8": 6}, {"Load7": 4}), "the players a server's own lines name as unsaved, in the window")

    def window(logs, record=None):
        with tempfile.TemporaryDirectory() as tmp:
            run, grid = local_mesh(tmp, logs=logs)
            folder = Path(tmp) / "logs"
            folder.mkdir()
            for sid, text in logs.items():
                (folder / f"{sid}.log").write_text(text + "\n")
            rows, under, over, stopped = holdlog.read_window(grid, folder, "12:00:00", "12:00:59")
            return rows, "\n".join(holdlog.report(grid, rows, under, over, stopped, "12:00:00", "12:00:59", None, record))

    two = lambda **changed: "\n".join([meter(at="12:00:00", feat=late(), extra=feat12(**changed)), meter(at="12:00:10", feat=late(), extra=feat12())])  # noqa: E731
    rows, text = window({"s0000": two(), "s0001": two(), "out": two(gates=0, gateUs=0)})
    part = text[text.find("### Players whose record was not saved"):text.find("### Seam")]
    check("- the gate (`feat12`, on 3 of 3 servers): **things stopped (`unsavedStops`) 0**; **items that came back to a player out of containers (`unsavedCameBack`) 0; swaps not made "
          "because what would have come back would have made the record too big (`unsavedSwaps`) 0; records encoded on the server's thread to learn whether they still fit "
          "(`unsavedMeasures`) 0**" in part, f"the report's line for the gate, on a mesh where nothing is stopped: {part}")
    check("packets that can take or give asked whether their player is unsaved (`unsavedGates`) 2,000 at 20 millionths of a second each, 0.040 ms a tick of the server's thread where it was "
          "most" in part and "pick-ups asked about before the game makes them (`unsavedTakeAsks`) 540 at 25 millionths of a second each; stacks encoded to learn their weight "
          "(`unsavedWeighings`) 72" in part, f"and what the asking cost: {part}")
    check("- What to look for: on a mesh whose players carry little and whose records CK takes, nothing is stopped" in part and "those four read 0" in part, "with one line of what to look for")
    check("players the servers' own lines name as unsaved in the window: record too big 0 player(s)**; **a give that waited too long for a save CK takes 0 player(s); no save for want of a "
          "session 0 player(s)**" in part, f"and nobody named: {part}")
    check("a pick-up left lying because the record would be too big with it has no key" in part and "with no key for a player who used it up" in part, "what the meter does not count is said")
    check("- the payload: `cluster.refuseTooBigTakes` as the jar has it" in part, "and what the payload asked of the takes")
    check("- groups in the window's meter lines: `feat`, `feat2`, `feat3`, `feat4`, `feat5`, `feat6`, `feat7`, `feat12`, each on all 3 servers" in text
          and "- unknown to this version of the tooling: none (it has a line for `feat` to `feat12`)" in text, f"the groups the servers wrote, and none unknown: {text[text.find('### The feature'):][:700]}")
    check("groups this version of the tooling knows that no server wrote: `feat8`, `feat9`, `feat10`, `feat11`" in text, "and the known ones that were not written")
    # Players stopped, a server on an older jar, a comparison run, and a group nobody has read.
    busy = "\n".join([meter(at="12:00:00", feat=late(), extra=feat12(stops=7, back=6, swaps=2, measures=4, measureUs=140000) + " feat13[shinyThings=5 shinyMaxUs=900 shinyNow=2]"),
                      too_big, gave, back, session, taken, meter(at="12:00:10", feat=late(), extra=feat12(stops=1) + " feat13[shinyThings=1 shinyMaxUs=300 shinyNow=4]")])
    rows, text = window({"s0000": busy, "s0001": "\n".join([meter(at="12:00:00", feat=late()), meter(at="12:00:10", feat=late())]), "out": two(gates=0, gateUs=0)},
                        {"config": {"cluster.refuseTooBigTakes": False}})
    part = text[text.find("### Players whose record was not saved"):text.find("### Seam")]
    check("(`feat12`, on 2 of 3 servers; not on s0001: a jar from before 2026-12-07): **things stopped (`unsavedStops`) 8**, most on s0000 (8); **items that came back to a player out of "
          "containers (`unsavedCameBack`) 6; swaps not made because what would have come back would have made the record too big (`unsavedSwaps`) 2; records encoded on the server's thread "
          "to learn whether they still fit (`unsavedMeasures`) 4 at 35000 millionths of a second each**" in part, f"players stopped, and a server whose jar has no such group: {part}")
    check("record too big 1 player(s) (Load7)**, the largest 1,184 KB of 1,024 KB; **a give that waited too long for a save CK takes 1 player(s) (Load8); no save for want of a session "
          "1 player(s) (Load9)**; items that came back to them out of containers 6 of 1 player(s); things taken back out of the world as a player left unsaved 4 of 1 player(s)" in part,
          f"and the players the servers name: {part}")
    check("- the payload: `cluster.refuseTooBigTakes` asked OFF (a comparison run)" in part, "a comparison run says so")
    check("- **`feat13`: unknown to this version of the tooling** (it has no line for it; read the mod's docs/mesh-feature-meter.md), on 1 of 3 servers." in text
          and "the most: shinyThings 6, shinyMaxUs 900, shinyNow 4" in text, f"a group nobody has read is shown, every key, by its kind: {text[text.find('### The feature'):][:900]}")
    check("`feat12` on 2 of 3 (not on s0001)" in text and "`feat13` on 1 of 3 (not on out, s0001)" in text, "and which servers wrote which group")
    rows, text = window({"s0000": "\n".join([meter(at="12:00:00", feat=late()), too_big, meter(at="12:00:10", feat=late())]), "out": meter(players=0, at="12:00:00", feat=late())})
    part = text[text.find("### Players whose record was not saved"):text.find("### Seam")]
    check("- No `feat12` group in the window: a jar from before 2026-12-07 (the mod's PR 122), or the meter off." in part and "record too big 1 player(s) (Load7)" in part,
          f"a jar without the group still parses, the report says the group is missing, and the servers' lines are still read: {part}")


def test_tier_guard():
    """A payload is built only from a secrets file whose API origin is dev's: `payload` and `secrets-tier` refuse
    another tier's, one with no origin and one that cannot be placed; the one override is for a CK on this machine;
    the recipe asks before a machine is made; `switches` reads the origin each server's log names. No value of the
    file but the origin's host is ever printed or kept."""
    dev = "https://ck.dev.crowdedkingdoms.com"
    # A stand-in secrets file: every value its own, none of them real, so that one that leaks is found by name.
    values = {"CROWDY_APP_ID": "STANDIN-APP-41c7", "CROWDY_ORG_TOKEN": "STANDIN-TOKEN-9d2e", "CROWDY_ID_PEPPER": "STANDIN-PEPPER-63fa", "CROWDY_CLUSTER_SECRET": "STANDIN-SECRET-b80c"}
    seen = []

    def secrets(folder, origin=dev, name="secrets.env", before="", after=""):
        path = Path(folder) / name
        path.write_text(before + (f"CROWDY_API_ORIGIN={origin}\n" if origin is not None else "") + "".join(f"{key}={value}\n" for key, value in values.items()) + after)
        path.chmod(0o600)
        return path

    def refused(function, *args):
        """The words a refusal carried ("" when there was none), kept for the look at the end."""
        try:
            function(*args)
        except mesh.Refused as e:
            seen.append(str(e))
            return str(e)
        return ""

    def run(*argv):
        """(the exit's code or message, or None; what was printed), both kept for the look at the end."""
        code = None
        with quiet() as (out, err):
            try:
                mesh.main(list(argv))
            except SystemExit as e:
                code = e.code if e.code is not None else 0
        seen.extend([str(code), out.getvalue(), err.getvalue()])
        return code, out.getvalue() + err.getvalue()

    # The table is the mod's own: dev, test and production, and production's other name.
    equal(mesh.TIER_HOSTS, {"ck.dev.crowdedkingdoms.com": "dev", "ck.test.crowdedkingdoms.com": "test", "ck.prod.crowdedkingdoms.com": "prod", "ck.crowdedkingdoms.com": "prod"},
          "the tiers' API hosts")
    check(all(host == "ck.crowdedkingdoms.com" or host.endswith(".crowdedkingdoms.com") for host in mesh.TIER_HOSTS) and mesh.PAYLOAD_TIER == "dev",
          "every one of them is of the platform's own domain, and the tier a payload is for is dev")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        # Reading the file: the origin's value and the names of the keys that have one, as the mod reads it.
        equal(mesh.read_secrets(secrets(tmp)), {"origin": dev, "keys": {"CROWDY_ORG_TOKEN", "CROWDY_ID_PEPPER", "CROWDY_CLUSTER_SECRET"}}, "the origin, and which keys have a value; nothing else")
        equal(mesh.read_secrets(secrets(tmp, origin=f'  "{dev}"  ', before="# a comment\n\n   \n"))["origin"], dev, "comments and blank lines skipped, the value trimmed and its double quotes unwrapped, as the mod does")
        equal(mesh.read_secrets(secrets(tmp, after=f"CROWDY_API_ORIGIN={dev}\n"))["origin"], dev, "the same origin said twice is one origin")
        equal(mesh.read_secrets(secrets(tmp, origin=None, after="CROWDY_API_ORIGIN=\nCROWDY_ID_PEPPER=\n")), {"origin": None, "keys": {"CROWDY_ORG_TOKEN", "CROWDY_ID_PEPPER", "CROWDY_CLUSTER_SECRET"}},
              "an empty origin is none; a key said again with no value does not unsay the first for the check that it is there")
        equal(mesh.read_secrets(secrets(tmp, origin=None))["origin"], None, "a file with no origin has none")
        words = refused(mesh.read_secrets, secrets(tmp, after="STANDIN-MALFORMED-55 this line has no equals sign\n"))
        check("line 6 is not KEY=value" in words and "STANDIN" not in words and "equals sign" not in words, f"a malformed line is named by its number and not shown: {words}")
        words = refused(mesh.read_secrets, secrets(tmp, before="=STANDIN-MALFORMED-56\n"))
        check("line 1 is not KEY=value" in words and "STANDIN" not in words, f"so is one that begins with the sign: {words}")
        words = refused(mesh.read_secrets, secrets(tmp, origin=None, before="export CROWDY_API_ORIGIN=https://ck.prod.crowdedkingdoms.com\n"))
        check("line 1 names CROWDY_API_ORIGIN in a way a server does not read" in words and "prod" not in words, f"an origin line the mod would not read is refused, by its number: {words}")
        words = refused(mesh.read_secrets, secrets(tmp, after="CROWDY_API_ORIGIN=https://ck.prod.crowdedkingdoms.com\n"))
        check("lines 1, 6 set CROWDY_API_ORIGIN to different addresses" in words, f"two origins that differ are refused: a server would take the last: {words}")
        words = refused(mesh.read_secrets, tmp / "no-such-file.env")
        check("the secrets file cannot be read" in words, f"a file that is not there: {words}")
        (tmp / "bytes.env").write_bytes(b"CROWDY_API_ORIGIN=\xff\xfe\n")
        check("line 1 sets CROWDY_API_ORIGIN to something that is not text" in refused(mesh.read_secrets, tmp / "bytes.env"), "an origin that is not text")

        # Placing an origin: dev's is taken, written any of the ways an address is.
        for origin in (dev, dev + "/", "https://CK.Dev.CrowdedKingdoms.com:443/graphql", "http://ck.dev.crowdedkingdoms.com."):
            equal(mesh.place_origin(origin, "the file"), {"host": "ck.dev.crowdedkingdoms.com", "tier": "dev"}, f"dev's origin is dev's: {origin}")
        # Another tier's is refused, whatever is passed.
        for origin, host, tier in (("https://ck.test.crowdedkingdoms.com", "ck.test.crowdedkingdoms.com", "test"), ("https://ck.prod.crowdedkingdoms.com", "ck.prod.crowdedkingdoms.com", "prod"),
                                   ("https://ck.crowdedkingdoms.com/graphql", "ck.crowdedkingdoms.com", "prod")):
            for allow, local in ((False, False), (True, True), (True, False)):
                words = refused(mesh.place_origin, origin, "the file", allow, local)
                check(f"points the servers at {host}, which is the Application API of {tier}" in words and "No flag changes this" in words and "builds a mesh for dev only" in words,
                      f"{tier}'s origin is refused (override {allow}, local plan {local}): {words}")
        # No origin, and what is no address: refused, with what to check.
        words = refused(mesh.place_origin, None, "the file")
        check("the file has no CROWDY_API_ORIGIN" in words and "dev's is https://ck.dev.crowdedkingdoms.com" in words, f"no origin: {words}")
        for origin in ("ck.dev.crowdedkingdoms.com", "ftp://ck.dev.crowdedkingdoms.com", "https://someone:STANDIN-PASSWORD-77@ck.dev.crowdedkingdoms.com", dev + "?tier=prod", "https://ck.dev.crowdedkingdoms.com\\@ck.prod.crowdedkingdoms.com",
                       "https://", "not an address"):
            words = refused(mesh.place_origin, origin, "the file", True, True)
            check("is not an address of the form https://host" in words and "STANDIN" not in words and "someone" not in words, f"what is not a plain address is not placed, and is not shown: {origin}: {words}")
        # An address of the platform that the table does not have, and any other host: refused whatever is passed.
        for origin, kind in (("https://api.crowdedkingdoms.com", "an address of Crowded Kingdoms that this tooling cannot place on a tier"), ("https://crowdedkingdoms.com", "an address of Crowded Kingdoms"),
                             ("https://ck.dev.crowdedkingdoms.com.example.net", "which this tooling cannot place on a tier"), ("https://10.0.0.7:3000", "which this tooling cannot place on a tier"),
                             ("https://100.101.102.103", "which this tooling cannot place on a tier")):
            words = refused(mesh.place_origin, origin, "the file", True, True)
            check(kind in words and "No flag changes this" in words, f"{origin} is refused whatever is passed: {words}")
        # A CK on this machine: on no tier, and taken only when asked for by name, for a local plan.
        for origin in ("http://127.0.0.1:3000", "http://localhost:3000/graphql", "http://[::1]:3000"):
            check("this machine's own address" in refused(mesh.place_origin, origin, "the file") and "payload --allow-loopback-origin" in seen[-1], f"a loopback origin is refused by default: {seen[-1]}")
            check("is for a local plan" in refused(mesh.place_origin, origin, "the file", True, False), "and with the flag on a plan with machines")
            placed = mesh.place_origin(origin, "the file", True, True)
            check(placed["tier"] is None and placed["loopback"] is True, f"with the flag, on a local plan, it is taken as no tier's: {placed}")
        # The jar's own statement of the same addresses.
        jar = real_jar(tmp / "new.jar")
        equal(mesh.jar_hosts(jar), {"ck.dev.crowdedkingdoms.com", "ck.test.crowdedkingdoms.com", "ck.prod.crowdedkingdoms.com"}, "the hosts a jar's config names for its environments")
        equal(mesh.jar_hosts(fake_jar(tmp / "stand-in.jar", fleet_config=True, fake_fleet=True)), set(), "a jar that cannot be read names none")
        equal(mesh.place_origin(dev, "the file", jar=mesh.jar_hosts(jar))["tier"], "dev", "a jar that names the table's addresses agrees with it")
        moved = real_jar(tmp / "moved.jar", origins=("https://api.dev.example.net", "https://ck.test.crowdedkingdoms.com", "https://ck.prod.crowdedkingdoms.com"))
        words = refused(mesh.place_origin, dev, "the file", False, False, mesh.jar_hosts(moved))
        check("api.dev.example.net" in words and "One of the two is out of date" in words and "does not have api.dev.example.net" in words, f"a jar whose own address for an environment the table lacks: refused, the table is stale: {words}")

        # `secrets-tier`, the check before a machine is made: it needs no run folder.
        code, said = run("secrets-tier", "--secrets-env", str(secrets(tmp)))
        check(code is None and "is dev's (ck.dev.crowdedkingdoms.com): a payload for dev may be built from it" in said, f"dev's file passes: {code} {said}")
        for origin, words in (("https://ck.test.crowdedkingdoms.com", "the Application API of test"), ("https://ck.prod.crowdedkingdoms.com", "the Application API of prod"),
                              (None, "has no CROWDY_API_ORIGIN"), ("http://127.0.0.1:3000", "a mesh on machines cannot use it"), ("https://example.net", "cannot place on a tier")):
            code, said = run("secrets-tier", "--secrets-env", str(secrets(tmp, origin=origin)))
            check(str(code).startswith("secrets-tier: REFUSED: ") and words in str(code), f"secrets-tier refuses {origin}: {code}")
        code, said = run("secrets-tier", "--secrets-env", str(secrets(tmp, after="STANDIN-MALFORMED-55 no equals sign\n")))
        check("line 6 is not KEY=value" in str(code) and "STANDIN" not in str(code), f"and a malformed line, by its number: {code}")

        # `payload` on live CK.
        local, _ = local_mesh(tmp)
        (tmp / "api.jar").write_bytes(b"api")
        (tmp / "launch.jar").write_bytes(b"launch")
        base = ["payload", "--run", str(local), "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"), "--bots", "5", "--mod-jar", str(jar)]
        code, said = run(*base, "--secrets-env", str(secrets(tmp)))
        check(code is None and "payload: the servers talk to the Application API at ck.dev.crowdedkingdoms.com, dev's, the tier this payload is for" in said, f"dev's file: the payload is built, and says where the servers talk to: {code} {said}")
        record = mesh.run_record(local)
        equal((record["origin"], record["environment"], record["fake"]), ({"host": "ck.dev.crowdedkingdoms.com", "tier": "dev"}, "dev", False), "run.json names the host and the tier")
        env = local / "payload" / "crowdy.env"
        equal((env.read_bytes(), env.stat().st_mode & 0o777), (secrets(tmp).read_bytes(), 0o600), "the servers' crowdy.env is the secrets file as it is, mode 600")
        for name in ("run.json", "settings.json", "runs.jsonl"):
            (local / name).unlink()
        shutil.rmtree(local / "payload")
        (local / "payload.tar").unlink()
        for origin, more, words in (("https://ck.test.crowdedkingdoms.com", [], "the Application API of test"), ("https://ck.prod.crowdedkingdoms.com", [], "the Application API of prod"),
                                    ("https://ck.test.crowdedkingdoms.com", ["--allow-loopback-origin"], "No flag changes this"),
                                    ("https://ck.prod.crowdedkingdoms.com", ["--allow-loopback-origin", "--force-session-mode"], "No flag changes this"),
                                    ("https://ck.crowdedkingdoms.com", ["--allow-loopback-origin"], "the Application API of prod"),
                                    (None, [], "has no CROWDY_API_ORIGIN"), ("https://example.net", ["--allow-loopback-origin"], "cannot place on a tier"), ("http://127.0.0.1:3000", [], "payload --allow-loopback-origin")):
            code, said = run(*base, "--secrets-env", str(secrets(tmp, origin=origin)), *more)
            check(str(code).startswith("payload: REFUSED: ") and words in str(code), f"payload refuses {origin} {more}: {code}")
            check(not any((local / name).exists() for name in ("run.json", "settings.json", "runs.jsonl", "payload", "payload.tar")), f"and nothing is written for it: {origin} {more}")
        code, said = run(*base, "--secrets-env", str(secrets(tmp, after="STANDIN-MALFORMED-55 no equals sign\n")))
        check(str(code).startswith("payload: REFUSED: ") and "line 6 is not KEY=value" in str(code) and "STANDIN" not in str(code) and not (local / "payload").exists(),
              f"a malformed line refuses the payload, and the line is not shown: {code}")
        code, said = run(*base[:-1], str(moved), "--secrets-env", str(secrets(tmp)))
        check(str(code).startswith("payload: REFUSED: the jar's own config names the API of its environments at") and not (local / "payload").exists(), f"a jar and a table that differ refuse the payload: {code}")
        code, said = run(*base, "--secrets-env", str(tmp / "missing.env"))
        check("the secrets file cannot be read" in str(code), f"a secrets file that is not there: {code}")
        short = tmp / "short.env"
        short.write_text(f"CROWDY_API_ORIGIN={dev}\nCROWDY_ORG_TOKEN=STANDIN-TOKEN-9d2e\nCROWDY_ID_PEPPER=\n")
        code, said = run(*base, "--secrets-env", str(short))
        check(str(code).endswith("has no CROWDY_ID_PEPPER") and "STANDIN" not in str(code), f"a key with no value is said to be missing, as before: {code}")
        # A CK on this machine, for a local plan, by its own flag.
        code, said = run(*base, "--secrets-env", str(secrets(tmp, origin="http://127.0.0.1:3000")), "--allow-loopback-origin")
        check(code is None and "at 127.0.0.1, this machine's own address and no tier's (--allow-loopback-origin)" in said, f"a loopback origin with the flag, on a local plan: {code} {said}")
        equal(mesh.run_record(local)["origin"], {"host": "127.0.0.1", "tier": None, "loopback": True}, "and run.json says it is no tier's")
        # The in-memory CK is as it was: no secrets file, no tier, and a secrets file passed beside --fake is not read.
        code, said = run(*base, "--fake")
        check(code is None and "in-memory CK" in said and "Application API at" not in said, f"--fake needs no secrets file and names no origin: {code} {said}")
        equal(mesh.run_record(local)["origin"], {"inMemory": True}, "run.json says the CK is in memory")
        code, said = run(*base, "--fake", "--secrets-env", str(secrets(tmp, origin="https://ck.prod.crowdedkingdoms.com")))
        check(code is None and "STANDIN" not in (local / "payload" / "crowdy.env").read_text() and "CROWDY_ORG_TOKEN" not in (local / "payload" / "crowdy.env").read_text(),
              "with --fake a secrets file is neither read nor copied: the servers get the run's own sealing secret alone")
        kept = "".join((local / name).read_text() for name in ("run.json", "settings.json", "runs.jsonl"))

        # The recipe asks before a machine is made, and again before the servers start.
        if shutil.which("bash"):
            marker = tmp / "node-ran"
            (tmp / "bin").mkdir()
            (tmp / "bin" / "node").write_text(f"#!/bin/sh\ntouch {marker}\n")
            (tmp / "bin" / "node").chmod(0o755)
            recipe = HERE.parent / "mesh-2026-12-02" / "env.sh"

            def recipe_run(secrets_file, call):
                env = dict(os.environ, PATH=f"{tmp / 'bin'}:{os.environ['PATH']}", OUT=str(tmp / "out"), JAR=str(jar), MOD_CHECKOUT=str(tmp), DIST=str(tmp), SECRETS=str(secrets_file),
                           COUNTRY_DB=str(tmp / "c.mmdb"), OVH_ENV=str(tmp / "ovh.env"), SSH_PUBKEY=str(tmp / "key.pub"), VERS="true", SIZE="9")
                (tmp / "out").mkdir(exist_ok=True)
                result = subprocess.run(["bash", "-c", f'source "{recipe}"; {call}; echo "returned $?"'], env=env, capture_output=True, text=True, timeout=120)
                seen.extend([result.stdout, result.stderr])
                return result.stdout + result.stderr

            said = recipe_run(secrets(tmp, origin="https://ck.prod.crowdedkingdoms.com"), "vms_up 1 1")
            check("secrets-tier: REFUSED" in said and "returned 1" in said and not marker.exists(), f"vms_up with production's file: refused, and no machine is asked for: {said}")
            said = recipe_run(secrets(tmp, origin="https://ck.prod.crowdedkingdoms.com"), "up_mesh")
            check("secrets-tier: REFUSED" in said and "returned 1" in said and "up:" not in said, f"up_mesh with production's file: refused before a server is started: {said}")
            said = recipe_run(secrets(tmp), "vms_up 1 1")
            check("is dev's (ck.dev.crowdedkingdoms.com)" in said and marker.exists(), f"vms_up with dev's file goes on to the machines: {said}")
        else:
            print("     (the recipe's check is not run without bash)")

    # `switches`: the origin each server's log names, against the payload.
    head = "[12:00:00] [main/INFO]: Loading Minecraft 26.3 with Fabric Loader 0.19.5"
    at = "[12:00:03] [Server thread/INFO]: Crowded Kingdoms server: app 116176140200192 at {}, identities from {}"
    live, memory = "org-managed players (org token)", "the in-memory test identity"
    built = {"fake": False, "origin": {"host": "ck.dev.crowdedkingdoms.com", "tier": "dev"}}
    logs = {sid: "\n".join([head, at.format(dev, live)]) for sid in ("out", "s0000", "s0001")}
    lines, problems = mesh.origin_findings(built, logs)
    check(problems == [] and lines == ["API origin, as the servers' logs name it: ck.dev.crowdedkingdoms.com (dev) on 3, of 3 servers; the payload was built for ck.dev.crowdedkingdoms.com"],
          f"every server names dev's API: {lines} {problems}")
    lines, problems = mesh.origin_findings(built, dict(logs, s0000="\n".join([head, at.format("https://ck.prod.crowdedkingdoms.com", live)]), s0001=head, s0002=None))
    check("s0000: its log names the API at ck.prod.crowdedkingdoms.com, prod's, and the payload was built for ck.dev.crowdedkingdoms.com" in problems
          and "s0001: its log does not name the API it talks to: it has not taken part in the shared world since its start" in problems and len(problems) == 2,
          f"a server on another tier's API, and one that names none; a log that was not read is the other checks' to name: {problems}")
    check("ck.prod.crowdedkingdoms.com (prod) on 1" in lines[0], f"and the line counts them by host: {lines}")
    lines, problems = mesh.origin_findings({}, dict(logs, s0000="\n".join([head, at.format("https://ck.test.crowdedkingdoms.com", live)]), s0001=head))
    equal(problems, ["s0000: its log names the API at ck.test.crowdedkingdoms.com, which is test's: this tooling builds a mesh for dev only"],
          "a run folder from before the guard: another tier's API is still named; a server that names none is not")
    equal(mesh.origin_findings({}, {"s0000": head, "s0001": head}), ([], []), "a run folder from before, whose logs name nothing: nothing to say")
    lines, problems = mesh.origin_findings(built, dict(logs, s0000="\n".join([head, at.format(dev, memory)])))
    equal(problems, ["s0000: says its identities are the in-memory CK's, and the payload is for live CK"], "a server on the in-memory CK under a payload for live CK")
    fake = {"fake": True, "origin": {"inMemory": True}}
    lines, problems = mesh.origin_findings(fake, {sid: "\n".join([head, at.format(dev, memory)]) for sid in ("out", "s0000")})
    check(problems == [] and lines[0].startswith("API origin: the payload is for the in-memory CK, which is on no tier: 2 of 2 servers say their identities are the in-memory CK's"),
          f"an in-memory mesh: the address its logs name is not talked to: {lines} {problems}")
    lines, problems = mesh.origin_findings(fake, {"s0000": "\n".join([head, at.format("https://ck.prod.crowdedkingdoms.com", live)])})
    equal(problems, ["s0000: the payload is for the in-memory CK, and its log says its identities are from org-managed players (org token) at ck.prod.crowdedkingdoms.com"],
          "a server of an in-memory payload that talks to a live API")
    with tempfile.TemporaryDirectory() as tmp:
        local, _ = local_mesh(tmp, logs={sid: "\n".join([head, at.format(dev, live), meter()]) for sid in ("out", "s0000", "s0001")})
        (local / "run.json").write_text(json.dumps(dict(built, blocks={}, config={})))
        code, said = run("switches", "--run", str(local))
        check(code is None and "switches: API origin, as the servers' logs name it: ck.dev.crowdedkingdoms.com (dev) on 3, of 3 servers" in said, f"switches on a local mesh's logs: {code} {said}")
        (local / "local" / "s0001" / "server.log").write_text("\n".join([head, at.format("https://ck.prod.crowdedkingdoms.com", live), meter()]) + "\n")
        code, said = run("switches", "--run", str(local), "--json")
        check(code == 1 and "switches: NOT AS ASKED: s0001: its log names the API at ck.prod.crowdedkingdoms.com, prod's" in said and '"apiOrigin": {"host": "ck.dev.crowdedkingdoms.com"' in said,
              f"a server on production's API: named, and the exit is 1: {code} {said}")

    # No value of the stand-in secrets file but its origin is in anything that was printed, raised or kept.
    everything = "\n".join(seen) + kept
    for key, value in values.items():
        check(value not in everything, f"{key}'s value was printed or kept")
    check("STANDIN" not in everything and len(seen) > 60, f"and nothing else of the stand-ins either, in {len(seen)} outputs")


def test_hosts():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        run = tmp / "run"
        (tmp / "game.json").write_text(json.dumps({"vms": [{"name": f"g-{i}", "ip": f"192.0.2.{i}", "tailnetIp": f"100.64.0.{i}"} for i in (1, 2)] + [{"name": "g-3"}]}))
        (tmp / "lg.json").write_text(json.dumps({"vms": [{"name": "lg-1", "ip": "192.0.2.9", "tailnetIp": "100.64.0.9"}]}))
        with quiet() as (out, _):
            mesh.main(["hosts", "--run", str(run), "--game-state", str(tmp / "game.json"), "--loadgen-state", str(tmp / "lg.json")])
        equal((run / "hosts.txt").read_text().split(), ["g-1", "192.0.2.1", "100.64.0.1", "g-2", "192.0.2.2", "100.64.0.2"], "hosts.txt: the game machines that have addresses")
        check("g-3 has no address yet" in out.getvalue(), "a machine with no address is left out and named")
        with quiet():
            mesh.main(["hosts", "--run", str(run), "--game-state", str(tmp / "game.json"), "--loadgen-state", str(tmp / "lg.json"), "--default-on-generator"])
        equal([line.split()[0] for line in (run / "hosts.txt").read_text().splitlines()], ["lg-1", "g-1", "g-2"], "--default-on-generator: the first generator is the first host")
        equal(json.loads((run / "allow.json").read_text()), ["192.0.2.1", "192.0.2.2", "192.0.2.9"], "and every machine of the run may reach the ports")
        with quiet():
            mesh.main(["plan", "--run", str(run), "--cols", "2", "--rows", "1", "--hosts", str(run / "hosts.txt")])
        grid = mesh.load(run)
        equal([(s["id"], s["vm"]) for s in grid["servers"]], [("out", "lg-1"), ("s0000", "g-1"), ("s0001", "g-2")], "the default is planned on the generator, the grid on the game machines")
        check("needs --loadgen-state" in str(exits(mesh.main, ["hosts", "--run", str(tmp / "other"), "--game-state", str(tmp / "game.json"), "--default-on-generator"])),
              "--default-on-generator without a generator is refused")
        # Several load clients on one generator, each on a control port of its own.
        with quiet():
            mesh.main(["hosts", "--run", str(run), "--game-state", str(tmp / "game.json"), "--loadgen-state", str(tmp / "lg.json"), "--default-on-generator", "--clients", "2"])
        equal((run / "generators.txt").read_text().splitlines(), [f"lg-1-c0 192.0.2.9 100.64.0.9:{mesh.CONTROL_PORT}", f"lg-1-c1 192.0.2.9 100.64.0.9:{mesh.CONTROL_PORT + 1}"],
              "--clients 2: two rows a generator, each with its control port")
        equal((run / "hosts.txt").read_text().splitlines()[0], "lg-1 192.0.2.9 100.64.0.9", "the default's row is still the machine's")
        grid["local"] = False
        gens = mesh.generators(run, grid)
        equal([(g["id"], g["ssh"], g["port"], g["unit"], g["journal"]) for g in gens],
              [("lg-1-c0", "100.64.0.9", mesh.CONTROL_PORT, f"ck-mc-load-{mesh.CONTROL_PORT}", f"bots-{mesh.CONTROL_PORT}.journal"),
               ("lg-1-c1", "100.64.0.9", mesh.CONTROL_PORT + 1, f"ck-mc-load-{mesh.CONTROL_PORT + 1}", f"bots-{mesh.CONTROL_PORT + 1}.journal")],
              "a client's control port, service and journal come from its row")
        (run / "generators.txt").write_text("lg-1 192.0.2.9 100.64.0.9\n")
        equal([(g["port"], g["unit"], g["journal"]) for g in mesh.generators(run, grid)], [(mesh.CONTROL_PORT, "ck-mc-load", "bots.journal")], "a row with no port is as before")
        # Nine game machines and three generators: nine clients in all, three a generator, the default beside the first.
        (tmp / "game9.json").write_text(json.dumps({"vms": [{"name": f"g-{i}", "ip": f"192.0.2.{i}", "tailnetIp": f"100.64.0.{i}"} for i in range(1, 10)]}))
        (tmp / "lg3.json").write_text(json.dumps({"vms": [{"name": f"lg-{i}", "ip": f"192.0.2.{20 + i}", "tailnetIp": f"100.64.1.{i}"} for i in range(1, 4)]}))
        nine = tmp / "nine"
        with quiet():
            mesh.main(["hosts", "--run", str(nine), "--game-state", str(tmp / "game9.json"), "--loadgen-state", str(tmp / "lg3.json"), "--default-on-generator",
                       "--clients-in-all", "9"])
        rows = [line.split() for line in (nine / "generators.txt").read_text().splitlines()]
        equal([row[0] for row in rows], ["lg-1-c0", "lg-1-c1", "lg-1-c2", "lg-2-c3", "lg-2-c4", "lg-2-c5", "lg-3-c6", "lg-3-c7", "lg-3-c8"],
              "--clients-in-all 9 over three generators: three each, numbered in all")
        equal([row[2] for row in rows[2:5]], [f"100.64.1.1:{mesh.CONTROL_PORT + 2}", f"100.64.1.2:{mesh.CONTROL_PORT}", f"100.64.1.2:{mesh.CONTROL_PORT + 1}"],
              "each machine's clients on its own ports, from the first")
        equal((nine / "hosts.txt").read_text().splitlines()[0], "lg-1 192.0.2.21 100.64.1.1", "the default's row is the first generator's machine")
        with quiet():
            mesh.main(["plan", "--run", str(nine), "--cols", "3", "--rows", "3", "--hosts", str(nine / "hosts.txt")])
        planned = mesh.load(nine)
        equal([(s["id"], s["vm"]) for s in planned["servers"]][:4] + [(planned["servers"][-1]["id"], planned["servers"][-1]["vm"])],
              [("out", "lg-1"), ("s0000", "g-1"), ("s0001", "g-2"), ("s0002", "g-3"), ("s0202", "g-9")], "a 3 x 3 on nine game machines, the default on the generator")
        equal(sorted({(s["port"], s["link"]) for s in planned["servers"]}), [(mesh.GAME_PORT, mesh.LINK_PORT)], "a machine a server: every one on the game's own ports")
        # A 2 x 2 grown into the 3 x 3: its four servers stay on the machines that hold their worlds, the five new ones take the rest.
        (tmp / "four.txt").write_text("lg-1 a a\ng-1 a a\ng-2 a a\ng-3 a a\ng-4 a a\n")
        with quiet():
            mesh.main(["plan", "--run", str(tmp / "old"), "--cols", "2", "--rows", "2", "--hosts", str(tmp / "four.txt")])
            mesh.main(["plan", "--run", str(nine), "--cols", "3", "--rows", "3", "--hosts", str(nine / "hosts.txt"), "--keep-machines-of", str(tmp / "old" / "mesh.json")])
        equal({s["id"]: s["vm"] for s in mesh.load(nine)["servers"]},
              {"out": "lg-1", "s0000": "g-1", "s0001": "g-2", "s0002": "g-5", "s0100": "g-3", "s0101": "g-4", "s0102": "g-6", "s0200": "g-7", "s0201": "g-8", "s0202": "g-9"},
              "--keep-machines-of: s0100 and s0101 keep g-3 and g-4; the third column and the third row take g-5 to g-9")
        moved = str(exits(mesh.main, ["plan", "--run", str(nine), "--cols", "3", "--rows", "3", "--origin-chunk-x", "12", "--hosts", str(nine / "hosts.txt"),
                                      "--keep-machines-of", str(tmp / "old" / "mesh.json")]))
        check("holds another cell's world" in moved, f"a grid whose cells moved is refused: {moved}")
        (tmp / "few.txt").write_text("lg-1 a a\ng-1 a a\ng-2 a a\n" + "".join(f"x-{i} a a\n" for i in range(7)))
        check("does not name" in str(exits(mesh.main, ["plan", "--run", str(nine), "--cols", "3", "--rows", "3", "--hosts", str(tmp / "few.txt"), "--keep-machines-of",
                                                       str(tmp / "old" / "mesh.json")])), "a kept machine that is not among the hosts is refused")
        with quiet():
            mesh.main(["plan", "--run", str(nine), "--cols", "3", "--rows", "3", "--hosts", str(nine / "hosts.txt")])
        gens = mesh.generators(nine, planned)
        equal([gens[k]["id"] for k in (0, 4, 8)], ["lg-1-c0", "lg-2-c4", "lg-3-c8"], "client k is the k-th in generators.txt: `bots` gives it the k-th grid server's bots")
        with quiet():
            mesh.main(["hosts", "--run", str(nine), "--game-state", str(tmp / "game9.json"), "--loadgen-state", str(tmp / "lg.json") + "," + str(tmp / "lg3.json"),
                       "--clients-in-all", "9"])
        equal([line.split()[0].rsplit("-c", 1)[0] for line in (nine / "generators.txt").read_text().splitlines()], ["lg-1"] * 3 + ["lg-1"] * 2 + ["lg-2"] * 2 + ["lg-3"] * 2,
              "nine over four machines: three, two, two, two")
        check("one or the other" in str(exits(mesh.main, ["hosts", "--run", str(nine), "--loadgen-state", str(tmp / "lg3.json"), "--clients", "2", "--clients-in-all", "9"])),
              "--clients and --clients-in-all together are refused")


def test_bots():
    with tempfile.TemporaryDirectory() as tmp:
        run, grid = local_mesh(tmp)
        bots = Bots(play=0)
        mesh.CONTROL_PORT, kept = bots.port, mesh.CONTROL_PORT
        try:
            with quiet() as (out, _):
                mesh.main(["bots", "--run", str(run), "--count", "4", "--wave", "4", "--wave-seconds", "0", "--roam", "--check-seconds", "0"])
            check("altitude 210" in bots.lines and "altitude 210" in out.getvalue(), "flying bots are told the payload's height")
            adds = [line for line in bots.lines if line.startswith("add ")]
            equal((len(adds), adds[0].split()[4:7]), (4, ["wander", "4.0", "0"]), "four wander bots, clearance 0")
            bots.lines.clear()
            with quiet():
                mesh.main(["bots", "--run", str(run), "--count", "2", "--first", "5", "--wave-seconds", "0", "--check-seconds", "0", "--ground", "--activity", "blocks=3,fluids=1", "--activity-rate", "6",
                           "--activity-points", "redstone=2001,70,-900;2003,70,-900"])
            order = [line for line in bots.lines if not line.startswith("add ") and line not in ("list closed", "stats")]
            equal(order, ["grid 1808 -1056 192 2 1", "altitude off", "activity-points redstone 2001,70,-900;2003,70,-900", "activity-rate 6", "activity blocks=3,fluids=1"],
                  "ground bots: no altitude; then the places, the rate and the mix, after the adds")
            check(bots.lines.index("activity blocks=3,fluids=1") > max(i for i, line in enumerate(bots.lines) if line.startswith("add ")), "the activity is set once the bots are added")
            check("no --clearance" in str(exits(mesh.main, ["bots", "--run", str(run), "--count", "1", "--ground", "--clearance", "8"])), "--ground with a clearance is refused")
            bots.lines.clear()
            with quiet():
                mesh.main(["bots", "--run", str(run), "--count", "2", "--first", "9", "--wave-seconds", "0", "--check-seconds", "0", "--ground", "--roam", "--process-box"])
            adds = [line for line in bots.lines if line.startswith("add ")]
            equal(([line.split()[8] for line in adds], [line for line in bots.lines if line.startswith("bounds ")]), (["-", "-"], ["bounds 1832 -1032 2167 -889"]),
                  "--process-box: no box of a bot's own, the grid's box as the load client's bounds")
            check(bots.lines.index("bounds 1832 -1032 2167 -889") < bots.lines.index(adds[0]), "the bounds are set before the first bot is added")
            check("goes with --roam" in str(exits(mesh.main, ["bots", "--run", str(run), "--count", "1", "--process-box"])), "--process-box without --roam is refused")
            # Each bot by the cell it joined: the cell less the inset, or with --reach the cell and so many blocks over its
            # lines. The grid is x 1808..2191, z -1056..-865, two cells west and east of x 2000.
            bots.lines.clear()
            with quiet() as (out, _):
                mesh.main(["bots", "--run", str(run), "--count", "2", "--first", "13", "--wave-seconds", "0", "--check-seconds", "0", "--ground", "--inset", "8"])
            equal([line.split()[8] for line in bots.lines if line.startswith("add ")], ["1816,-1048,1991,-873", "2008,-1048,2183,-873"],
                  "without --roam a bot's box is its cell less the inset: it crosses no line")
            check("each in its own cell, walking" in out.getvalue(), f"and the join says so: {out.getvalue()}")
            bots.lines.clear()
            with quiet() as (out, _):
                mesh.main(["bots", "--run", str(run), "--count", "2", "--first", "15", "--wave-seconds", "0", "--check-seconds", "0", "--ground", "--inset", "8", "--reach", "48"])
            equal([line.split()[8] for line in bots.lines if line.startswith("add ")], ["1816,-1048,2047,-873", "1952,-1048,2183,-873"],
                  "--reach: the cell and 48 blocks over its one line, the inset kept from the grid's edge")
            check("each in its own cell and 48 blocks over its lines" in out.getvalue(), f"and the join says so: {out.getvalue()}")
            equal(mesh.home_box(grid, mesh.grid_servers(grid)[0], 8, 0), "1816,-1048,1999,-873", "--reach 0: up to the line and not over it")
            check("not with --roam" in str(exits(mesh.main, ["bots", "--run", str(run), "--count", "1", "--roam", "--reach", "48"])), "--reach with --roam is refused")
            check("not with --roam" in str(exits(mesh.main, ["bots", "--run", str(run), "--count", "1", "--reach", "-1"])), "a reach under 0 is refused")
            bots.lines.clear()
            started = time.time()
            with quiet() as (out, _):
                mesh.main(["bots", "--run", str(run), "--count", "4", "--first", "20", "--wave", "2", "--wave-seconds", "0", "--per-minute", "600", "--check-seconds", "0",
                           "--ground", "--hazards", "off"])
            check("waves of 2 on 1 generator(s) every 0.2 s: 600 joins a minute at most" in out.getvalue(), f"--per-minute sets the pause between waves: {out.getvalue()}")
            check(time.time() - started >= 0.4, "and the waves wait for it")
            check("hazards off" in bots.lines and bots.lines.index("hazards off") < next(i for i, line in enumerate(bots.lines) if line.startswith("add ")),
                  "--hazards off is told before the first bot is added")
            bots.turn_away = {"Load7", "Load8"}
            with quiet() as (_, err):
                mesh.main(["bots", "--run", str(run), "--count", "3", "--first", "7", "--wave-seconds", "0", "--check-seconds", "0"])
            check("2 of the 3 are closed already and will not be tried again (connection closed: 2): Load7, Load8" in err.getvalue(),
                  f"bots a server turned away at login are named: {err.getvalue()}")
            bots.turn_away = set()
            with quiet() as (_, err):
                mesh.main(["bots", "--run", str(run), "--count", "3", "--first", "7", "--wave-seconds", "0", "--check-seconds", "0"])
            check("closed already" not in err.getvalue(), "an earlier closing of the same name is not counted again")
            # A bot told the shared world is full stopped and is counted as told: said apart from the bots that failed.
            bots.turn_away, bots.told_full = {"Load31"}, {"Load32", "Load33"}
            bots.lines.clear()
            with quiet() as (_, err):
                mesh.main(["bots", "--run", str(run), "--count", "3", "--first", "31", "--wave-seconds", "0", "--check-seconds", "0", "--full-retry", "0"])
            check("2 of the 3 were told the shared world is full and stopped: Load32, Load33" in err.getvalue() and "counted as told" in err.getvalue()
                  and "1 of the 3 are closed already and will not be tried again (connection closed: 1): Load31" in err.getvalue(),
                  f"bots told the world is full are said apart from the ones a server turned away: {err.getvalue()}")
            check("full-retry off" in bots.lines and bots.lines.index("full-retry off") < next(i for i, line in enumerate(bots.lines) if line.startswith("add ")),
                  "--full-retry 0 tells the load clients a bot told full stops, before the first bot is added")
            bots.turn_away, bots.told_full = set(), set()
            bots.lines.clear()
            with quiet():
                mesh.main(["bots", "--run", str(run), "--count", "1", "--first", "40", "--wave-seconds", "0", "--check-seconds", "0", "--full-retry", "600"])
            check("full-retry 600" in bots.lines, "--full-retry 600: such a bot joins again ten minutes later")
            bots.lines.clear()
            with quiet():
                mesh.main(["bots", "--run", str(run), "--count", "1", "--first", "41", "--wave-seconds", "0", "--check-seconds", "0"])
            check(not any(line.startswith("full-retry") for line in bots.lines), "without the flag nothing is said: the load client's own rule stands")
            bots.play, bots.asked = 100, 0
            with quiet() as (out, _):
                mesh.main(["botctl", "--run", str(run), "--sum", "stats"])
            check("act_blocks_ok=10" in out.getvalue() and "act_skipped_no_item=1" in out.getvalue() and "play=100" in out.getvalue(), "botctl --sum stats adds the act_ keys up")
            check("no load client named nobody" in str(exits(mesh.main, ["botctl", "--run", str(run), "--only", "nobody", "stats"])), "botctl --only with a name that is not a client's is refused")
            bots.lines.clear()
            with quiet() as (out, _):
                mesh.main(["botctl", "--run", str(run), "--only", "local", "bounds", "1", "2", "3", "4"])
            check(bots.lines == ["bounds 1 2 3 4"] and "local" in out.getvalue(), "botctl --only sends the line to the named client")
            # Never twice: a join that finds bots in play adds nothing, unless told they are there to stay.
            bots.lines.clear()
            said = str(exits(mesh.main, ["bots", "--run", str(run), "--count", "2", "--first", "30", "--wave-seconds", "0", "--check-seconds", "0"]))
            check("hold 100 bot(s)" in said and "nothing added" in said and not any(line.startswith("add ") for line in bots.lines),
                  f"a join while 100 bots are in play adds nothing: {said[:120]}")
            said = str(exits(mesh.main, ["bots", "--run", str(run), "--count", "2", "--first", "30", "--wave-seconds", "0", "--check-seconds", "0", "--beside", "50"]))
            check("expects 50" in said and not any(line.startswith("add ") for line in bots.lines), "nor when it expects another number than there are")
            with quiet():
                mesh.main(["bots", "--run", str(run), "--count", "2", "--first", "30", "--wave-seconds", "0", "--check-seconds", "0", "--beside", "100"])
            equal(len([line for line in bots.lines if line.startswith("add ")]), 2, "a join in parts says how many are there to stay (--beside)")
            # A role with a rate of its own: its share of the load clients hold it alone.
            many = [{"id": f"c{k}"} for k in range(39)]
            equal(mesh.apart_clients(many, 0.2), ["c0", "c4", "c9", "c14", "c19", "c24", "c29", "c34"], "a fifth of 39 clients, spread over the list")
            lines = mesh.activity_by_client(many, "blocks=0.2,fluids=0.2,redstone=0.2,mobs=0.2,items=0.2", 12, 0.1, {"redstone": ["1,2,3"]}, ("fluids", 1.5))
            equal((lines["c4"], lines["c5"]),
                  (["activity-points redstone 1,2,3", "activity-rate 1.5", "activity-flow 0.1", "activity fluids=1"],
                   ["activity-points redstone 1,2,3", "activity-rate 12", "activity-flow 0.1", "activity blocks=0.25,redstone=0.25,mobs=0.25,items=0.25"]),
                  "the role's clients at its rate, the others share the other roles out at the general rate")
            check("two load clients" in str(exits(mesh.main, ["bots", "--run", str(run), "--count", "1", "--first", "40", "--wave-seconds", "0", "--check-seconds", "0", "--beside", "100",
                                                              "--activity", "blocks=0.5,fluids=0.5", "--activity-apart", "fluids=1"])), "a role apart on one load client is refused")
            # Two roles apart: each takes its share of the clients, no client twice; one kept apart with no rate of its own runs at the general rate.
            five = "blocks=0.2,fluids=0.2,redstone=0.2,mobs=0.2,items=0.2"
            sets = mesh.apart_sets(many, five, ["redstone", "fluids"])
            equal(sets["redstone"], mesh.apart_clients(many, 0.2), "the first role apart takes the clients one role alone would")
            check(len(sets["fluids"]) == 8 and not set(sets["redstone"]) & set(sets["fluids"]), f"the second takes as many of those left: {sets['fluids']}")
            lines = mesh.activity_by_client(many, five, 12, 0.1, None, {"redstone": None, "fluids": 6})
            rest = next(gen["id"] for gen in many if gen["id"] not in sets["redstone"] + sets["fluids"])
            equal((lines[sets["redstone"][0]], lines[sets["fluids"][0]], lines[rest]),
                  (["activity-rate 12", "activity-flow 0.1", "activity redstone=1"], ["activity-rate 6", "activity-flow 0.1", "activity fluids=1"],
                   ["activity-rate 12", "activity-flow 0.1", "activity blocks=0.3333,mobs=0.3333,items=0.3333"]),
                  "each role's clients hold it alone at its rate or the general one; the others share the rest out")
            equal(mesh.apart_of(["redstone", "fluids=6"]), {"redstone": None, "fluids": 6.0}, "--activity-apart, as often as given; a role alone is apart at the general rate")
            check("wanted role=rate" in str(exits(mesh.apart_of, ["swimming=2"])), "a role that is none is refused")
            said = str(exits(mesh.main, ["bots", "--run", str(run), "--count", "2", "--first", "100", "--wave-seconds", "0", "--check-seconds", "0", "--beside", "100"]))
            check("Load101 is not on the servers' whitelist (Load1 to Load100" in said, f"a name the payload did not whitelist is refused before anything is added: {said[:160]}")
            # --rise: the load client's own line, before the first bot is added.
            bots.lines.clear()
            with quiet():
                mesh.main(["bots", "--run", str(run), "--count", "2", "--first", "50", "--wave-seconds", "0", "--check-seconds", "0", "--beside", "100", "--ground", "--rise", "3"])
            check("rise 3" in bots.lines and bots.lines.index("rise 3") < next(i for i, line in enumerate(bots.lines) if line.startswith("add ")), f"--rise 3 is said before the adds: {bots.lines[:6]}")
            # --stage-box: the bots of a role kept apart are boxed on their own server's half of a laid stage and put there.
            (run / "stages").mkdir(exist_ok=True)
            (run / "stages" / "levers.json").write_text(json.dumps({"stage": "levers", "pairs": [
                {"west": "s0000", "east": "s0001", "turned": False, "lineX": 2000, "lineZ": None, "room": [1984, 86, -960, 2015, 106, -945]}]}))
            equal((mesh.stage_half({"west": "a", "east": "b", "turned": False, "lineX": 2000, "room": [1984, 60, -960, 2015, 80, -945]}, "a"),
                   mesh.stage_half({"west": "a", "east": "b", "turned": False, "lineX": 2000, "room": [1984, 60, -960, 2015, 80, -945]}, "b"),
                   mesh.stage_half({"west": "a", "east": "b", "turned": True, "lineZ": -952, "room": [1984, 60, -968, 1999, 80, -937]}, "a"),
                   mesh.stage_half({"west": "a", "east": "b", "turned": False, "lineX": 2000}, "a")),
                  ((1985, -959, 1999, -945), (2001, -959, 2015, -945), (1985, -967, 1999, -953), None),
                  "a side's half of a stage's room as a bot's box: a block inside its edges and off the line; none without a room in the record")
            real = mesh.generators
            mesh.generators = lambda run_, mesh_: [{"id": f"c{k}", "ssh": "127.0.0.1", "port": bots.port} for k in range(5)]
            try:
                bots.lines.clear()
                before = (run / "local" / "s0000" / "steps.txt").read_text()
                with quiet() as (out, _):
                    mesh.main(["bots", "--run", str(run), "--count", "10", "--first", "41", "--wave-seconds", "0", "--check-seconds", "0", "--beside", "500", "--ground", "--reach", "48",
                               "--inset", "8", "--activity", five, "--activity-apart", "redstone", "--stage-box", "redstone=levers", "--stage-box-wait", "0"])
                boxes = {line.split()[1]: line.split()[8] for line in bots.lines if line.startswith("add ")}
                equal((boxes["Load41"], boxes["Load46"], boxes["Load42"]), ("1985,-959,1999,-945", "2001,-959,2015,-945", "1952,-1048,2183,-873"),
                      "the redstone client's bots get their own server's half of the lever stage; the others their cell and its reach")
                equal(((run / "local" / "s0000" / "steps.txt").read_text()[len(before):], (run / "local" / "s0001" / "steps.txt").read_text().splitlines()[-1]),
                      ("tp Load41 1992 -952\n", "tp Load46 2008 -952"), "and each one's server puts it there")
                check("2 redstone bot(s) of 1 load client(s) boxed on their server's half of levers" in out.getvalue() and "redstone apart on 1 of 5 load client(s) at the general rate" in out.getvalue(),
                      f"the join says so: {out.getvalue()}")
                check("kept apart" in str(exits(mesh.main, ["bots", "--run", str(run), "--count", "1", "--first", "60", "--beside", "500", "--activity", five, "--stage-box", "redstone=levers"])),
                      "--stage-box for a role that is not kept apart is refused")
            finally:
                mesh.generators = real
            old = Bots(old=True, play=0)
            mesh.CONTROL_PORT = old.port
            equal(exits(mesh.main, ["bots", "--run", str(run), "--count", "1", "--wave-seconds", "0", "--check-seconds", "0", "--activity", "blocks=1"]), 1, "a load client without activities is an error, not silence")
            old.close()
        finally:
            mesh.CONTROL_PORT = kept
            bots.close()


def test_look():
    """A look's lines: how evenly the players stand, what each role did since the last look (one that did nothing
    while others acted is said), and the tier's API instances against the first look."""
    equal(mesh.api_instances("ck-api one v1 since x\napi-instance api-1 ReadyForClients v2.96.0 last written t\napi-instance api-3 Offline v2.94.0\n"),
          {"api-1": "ReadyForClients", "api-3": "Offline"}, "one line an API instance, among whatever else the versions command prints")
    bots = {"play": 2996, "total": 3000, "closed": 4, "rejoins": 2, "stuck_now": 0, "act_blocks_sent": 100, "act_blocks_ok": 90, "act_redstone_sent": 0, "act_redstone_ok": 0,
            "haz_avoided_drop": 5000, "haz_avoided_rise": 4000, "act_skipped_no_target": 7}
    first = {"t": "t0", "seconds": 0.0, "bots": bots, "players": {"s0000": 30, "s0001": 29, "s0002": 31, "s0003": 80}, "api": {"api-1": "ReadyForClients", "api-2": "ReadyForClients"},
             "fluids": {"edits sent to CK": 50}, "longTicks": 3}
    lines = mesh.look_lines(first, {})
    check(lines[0].startswith("players: 2,996 in play of 3,000 added, 4 closed"), f"in play: {lines[0]}")
    check("least 29 (s0001)" in lines[1] and "most 80 (s0003)" in lines[1] and "1 more than half again over or under the average: s0003 80" in lines[1], f"the spread, and the server far from it: {lines[1]}")
    check(any(line.startswith("redstone: 0 sent") and "NONE: no redstone bot has acted while others have" in line for line in lines), f"a role that has done nothing is said: {lines}")
    check(any(line == "API instances: 2 ready (api-1, api-2), 0 not" for line in lines), f"the API's instances at the first look: {lines}")
    check(any("edits sent to CK 300" in line for line in lines) and any(line == "ticks of 100 ms or more in the log read: 3" for line in lines), "what is stored a minute, and the long ticks")
    later = dict(first, t="t1", seconds=180.0, bots=dict(bots, act_blocks_sent=400, act_redstone_sent=0), api={"api-1": "ReadyForClients", "api-2": "ReadyForClients", "api-3": "ReadyForClients"})
    lines = mesh.look_lines(later, {"first": first, "last": first})
    check(any(line.startswith("blocks: 400 sent") and "300 sent in the 3.0 min since the last look" in line and "NONE" not in line for line in lines), f"what a role did since the last look: {lines}")
    check(any(line.startswith("redstone:") and "NONE: no redstone bot acted while others did" in line for line in lines), "and one that did nothing while others acted")
    check(any("CHANGED since the first look (t0): came: api-3" in line for line in lines), f"an API instance that came is said: {lines}")
    # Bots a server turned away with words (the load client of 2026-12-06): waiting in CK's sign-in line, in after it, told the world is full.
    told = dict(bots, connect_retries=3, line_told=640, line_waiting=120, line_in=500, line_waited_s=21000, line_waited_s_max=95, busy_told=2, full_told=7, full_stopped=7, full_waiting=0)
    lines = mesh.look_lines(dict(first, bots=told), {})
    equal(lines[1], "CK's sign-in line: 120 waiting now, told to wait 640 time(s); 500 got in after waiting, 42 s on average and 95 s at the longest; told the world is busy 2 time(s); "
                    "told the world is full 7 time(s) (7 stopped, 0 waiting to try again)", "a look says how many bots wait in the line, how long the wait was, and how many were told full")
    check("got in after waiting;" in mesh.told_line(dict(told, line_in=0)), "nobody in yet: no average of nothing")
    equal(mesh.told_line(bots), "", "a load client from before has no such counts, and the look has no such line")
    # Told in play that their game sent more than a server holds for a player it is moving on (the load client of 2026-12-07, the mod's PR 136).
    check(mesh.told_line(dict(told, told_too_much_waiting=3)).endswith("(7 stopped, 0 waiting to try again); told in play that their game sent more than a server holds for a "
                                                                       "player it is moving on 3 time(s) (each joins again)"),
          f"a look says how many bots were told their game sent too much while crossing: {mesh.told_line(dict(told, told_too_much_waiting=3))}")
    check("moving on" not in mesh.told_line(told), "a load client from before that has no such words in the line")
    # Told at a join that another game of theirs is there (the load client of 2026-12-07, the mod's PRs 141 and 144).
    check(mesh.told_line(dict(told, told_earlier_saving=2, told_still_joining=1)).endswith(
        "; told at a join that a game of theirs from before was still being saved 2 time(s), that another was still joining 1 time(s) (each joins again)"),
          f"a look says how many bots were told another game of theirs was there: {mesh.told_line(dict(told, told_earlier_saving=2, told_still_joining=1))}")
    check("still being saved" not in mesh.told_line(told), "a load client from before has no such words in the line")
    # What the bots were told in play of a record that is not saved (the load client of 2026-12-07).
    unsaved = dict(told, act_blocks_refused=14, act_items_refused=22, act_items_picked=9, told_too_big=1, told_too_much=11, told_take_refused=2, told_unsaved=12, told_saved_again=0, act_refused_told=18)
    lines = mesh.look_lines(dict(first, bots=unsaved), {})
    equal(lines[2], "a record that is not saved, as the bots were told: told their record is too big to save 1 time(s); told something was stopped because they carry too much 11, because "
                    "their things could not be saved just now 12; told a pick-up was left lying 2; told their things are saved again 0; actions the rule stopped 18 of 36 refused "
                    "(all 0 while the bots carry little and CK takes their saves)", "a look says what the bots were told of the rule, and how many refused actions it stopped")
    equal((mesh.unsaved_bots_line(told), len(mesh.look_lines(dict(first, bots=told), {}))), ("", len(lines) - 1), "a load client from before that has no such line")
    # A stop said in words the load client does not know (a new line of the mod's) is counted and said loudly.
    check(mesh.unsaved_bots_line(dict(unsaved, told_stop_unknown=0)).endswith("; told of a stop in words the load client does not know 0"), "no unknown stop: said as 0")
    check("; told they were still crossing, so nothing moved 31; told of a stop in words the load client does not know 0" in mesh.unsaved_bots_line(dict(unsaved, told_still_crossing=31, told_stop_unknown=0)),
          "a look says how many bots were stopped while still crossing (the mod's PR 135)")
    check("; told they were still crossing, so nothing moved 31; told the build box for load accounts refused it 1698; told of a stop in words the load client does not know 0"
          in mesh.unsaved_bots_line(dict(unsaved, told_still_crossing=31, told_outside_box=1698, told_stop_unknown=0)), "the bots' line: the build box's refusals")
    # Bots that leave and join again, and second windows (the load client of 2026-12-08).
    check(mesh.rejoin_line(dict(unsaved)) == "" and mesh.rejoin_line(dict(unsaved, rejoin_asked=0, second_asked=0)) == "", "no bot ever left: no line about it")
    left = dict(rejoin_asked=300, rejoin_standing=101, rejoin_after_crossing=99, rejoin_after_set_down=100, rejoin_in=298, rejoin_away=1, rejoin_failed=1, rejoin_told=4,
                rejoin_back_ms=900000, rejoin_back_ms_max=17000, rejoin_join_ms=300000, rejoin_join_ms_max=16000, rejoin_join_le_1s=100, rejoin_join_le_2s=190,
                rejoin_join_le_5s=6, rejoin_join_le_15s=1, rejoin_join_le_30s=1, rejoin_join_gt_30s=0, told_other_login=0, told_away_other=0)
    said = mesh.rejoin_line(left)
    check(said.startswith("left and joined again 300 time(s) (101 standing, 99 within a second of a crossing, 100 in the tick after setting something down); back in play 298, "
                          "away now 1, NEVER GOT BACK 1 "), "the rejoins: asked, by moment, back, away, and one that never got back said loudly")
    check("from the close to play 3.02 s on average and 17 s at the longest" in said and "the join itself 1.01 s on average, half of them within 2 s, 16 s at the longest" in said,
          "the rejoins: the times, and the median to the grain of the counts")
    check(said.endswith("disconnected with words the load client does not know 0") and "never got back 0" in mesh.rejoin_line(dict(left, rejoin_failed=0)),
          "the rejoins: no second window, no words about one")
    check("DISCONNECTED WITH WORDS THE LOAD CLIENT DOES NOT KNOW 2 time(s)" in mesh.rejoin_line(dict(left, told_away_other=2)), "a disconnect in unknown words is said loudly")
    carried = mesh.rejoin_line(dict(left, rejoin_given_up=31, carried_same=250, carried_under_way=40, carried_differs=0, carried_unread=8))
    check("; joins given up before the world 31; carried across a leave: the same 250, differing only by what was under way 40, differing otherwise 0, not compared 8; "
          "a game told" in carried, "the rejoins: joins given up, and what was carried across a leave")
    check("DIFFERING OTHERWISE 2 (each one's items and counts are in the load client's journal" in mesh.rejoin_line(dict(left, carried_same=1, carried_differs=2)),
          "a bot that carries otherwise after a leave is said loudly")
    two = mesh.rejoin_line(dict(left, second_asked=30, second_played=28, second_told_earlier_saving=1, second_told_still_joining=1, second_first_ended=28,
                                second_first_played_on=2, second_first_back=28, told_other_login=28))
    check("Second windows of an account whose game plays 30: in the world 28; turned away because a game from before was still being saved 1, because another was still joining 1, "
          "with other words 0; lost or given up 0; ended while in the world 0. The first game: ended 28, played on 2, back in play afterwards 28, never back 0; "
          "both games in the world at once 0; neither in the world 0" in two, "the second windows: what each was told")
    check("THE FIRST ENDED AND THE SECOND NEVER LET IN (NEITHER PLAYED) 2 time(s): a fault of the server's" in mesh.rejoin_line(dict(left, second_asked=2, second_neither_played=2)),
          "neither game in the world is said loudly")
    check("BOTH GAMES OF ONE ACCOUNT IN THE WORLD AT ONCE 1 time(s): a fault of the server's" in mesh.rejoin_line(dict(left, second_asked=1, second_played=1, second_both_played=1)),
          "two games of one account at once is said loudly")
    check("TOLD SOMETHING WAS STOPPED IN WORDS THE LOAD CLIENT DOES NOT KNOW 4 time(s): a new line of the mod's, teach the client" in mesh.unsaved_bots_line(dict(unsaved, told_stop_unknown=4)),
          "an unknown stop is not passed over: the look says to teach the client")
    gone = dict(later, api={"api-1": "ReadyForClients", "api-2": "Offline"})
    check(any("CHANGED since the first look (t0): went: api-2" in line for line in mesh.look_lines(gone, {"first": first, "last": later})), "and one that went")
    same = dict(later, seconds=360.0, api=first["api"])
    lines = mesh.look_lines(same, {"first": first, "last": later})
    check(any("the same as at the first look (t0)" in line for line in lines) and not any("NONE" in line for line in lines), f"nothing changed and nobody acted: no alarm: {lines}")


LONG = ("[12:00:07] [Server thread/INFO]: Crowded Kingdoms long tick: 1038 took 103.6 ms: game=93.3 parts[redstone-seam=4.4 block-mirror=2.8 blocks=1.5] in[mirror=0.8]"
        " phases[spawn=3.0 entity=6.3 track=1.2 random=2.8 sched=11.5] before[tasks=50.0] gc=2 gcMs=7 handover=1 chunks=8128 players=3")


def test_holdlog():
    """The reader of fetched logs: the long-tick line and its cause, the cache's hand-over line, players a handoff
    lost, a line that missed with what it is put down to, and the window's report."""
    ticks, missed = holdlog.long_ticks(LONG + "\n[12:00:09] [Server thread/INFO]: Crowded Kingdoms long tick: 564 took 141.2 ms: game=0.5 parts[cluster-link=136.2 avatars=2.8] "
                                       "in[entities=72.0 presence=63.4] gc=0 chunks=812 players=0\n"
                                       "[12:01:00] [Server thread/INFO]: Crowded Kingdoms long tick: 3 more in that minute were not written, the longest 412.3 ms\n"
                                       "[12:02:00] [Server thread/INFO]: Crowded Kingdoms long tick: 9 took 150.0 ms: game=20.0 parts[blocks=30.0] gc=1 gcMs=90 chunks=1 players=1\n")
    equal((len(ticks), ticks[0]["ms"], ticks[0]["game"], ticks[0]["parts"]["redstone-seam"], ticks[0]["phases"]["sched"], ticks[0]["before"], ticks[0]["gcMs"], ticks[0]["handover"],
           ticks[0]["players"]), (3, 103.6, 93.3, 4.4, 11.5, {"tasks": 50.0}, 7, 1, 3), "a long tick's line, read")
    equal(missed, [{"at": "12:01:00", "more": 3, "longest": 412.3}], "and the line that says how many of a minute were not written")
    equal([holdlog.long_cause(tick) for tick in ticks], [("game: sched", 93.3), ("cluster-link: entities", 136.2), ("collection", 90.0)],
          "its cause: the largest part, the game by its largest phase, the link by its largest kind; a collection that took a third of it")
    equal(len(holdlog.long_ticks(LONG, "12:00:08", "12:10:00")[0]), 0, "only the window's")
    slow = holdlog.handovers("[12:00:05] [Server thread/INFO]: Block cache: handing 40 records to the writer took 3.2 ms of the server thread (0.1 ms the new list, 3.1 ms the append); "
                             "1 collection(s) of 3 ms ended in that time\n[12:00:06] [Server thread/INFO]: Block cache: handing 2 records to the writer took 1.0 ms of the server thread "
                             "(0.9 ms the new list, 0.1 ms the append); no collection ended in that time\n")
    equal([(one["at"], one["records"], one["ms"], one["append"], one["collected"]) for one in slow], [("12:00:05", 40, 3.2, 3.1, True), ("12:00:06", 2, 1.0, 0.1, False)],
          "the cache's hand-overs of a millisecond or more")
    out = holdlog.kept_out("\n".join(["[12:00:01] [Server thread/WARN]: Crowded Kingdoms cluster: lost Load7 to another server: s0001 does not hold this player"]
                                      + ["[12:00:0%d] [Server thread/WARN]: Crowded Kingdoms cluster: could not save Load9's record: NO_SESSION No session for that player" % k for k in range(3)]
                                      + ["[12:00:05] [Server thread/WARN]: Crowded Kingdoms cluster: could not save Load8's record: NO_SESSION No session for that player"]
                                      + ["[12:00:1%d] [Server thread/INFO]: Load9 (/10.0.0.1:%d) lost connection: Timed out" % (k, 5000 + k) for k in range(3)]))
    equal(out, {"kicked": ["Load7"], "standing": {"Load9": 3}, "timedOut": {"Load9": 3}}, "a player told to join again, one left standing (its record not saved three times), its logins timing out")
    line = mesh.parse_meter(meter(tps=20.0, p95=55.0, players=85, feat=late(seamWaits=22, seamWaitUs=520000, seamWaitMaxUs=47600, kept={"keptWriteMaxUs": 10500, "packetUs": 2400000}), at="12:00:10"))
    why = holdlog.attribute(line, None, {}, ticks, slow)
    check(why[0] == "22 seam waits, 520 ms together, longest 47.6 ms" and why[1] == "kept write 10.5 ms", f"pieces shorter than a tick are named in a line that missed: {why}")
    check(why[2].startswith("2 tick(s) of 100 ms or more (longest 141 ms): ") and "cluster-link: entities" in why[2] and "game: sched" in why[2], f"the long ticks of its ten seconds, by cause: {why}")
    check(why[3] == "2 cache hand-over(s) of 1 ms or more (longest 3.2 ms)" and why[4] == "85 players (a server begins to miss at about 80)", f"the cache's hand-overs and the players: {why}")
    check(why[5].startswith("the mean tick's largest shares: packets 12.0 ms"), f"and what the mean tick was made of: {why[5]}")
    with tempfile.TemporaryDirectory() as tmp:
        fluid = " feat9[fluidSources=4 fluidConsequences=1 fluidFlows=113 fluidTicksSet=2 fluidOldFlows=0 fluidOrdered=0 fluidOrderGivenUp=0 fluidWaitingNow=0 fluidPeersOtherNow=0]"
        logs = {"s0000": "\n".join([meter(at="12:00:00", feat=late(), extra=fluid), LONG, meter(tps=20.0, p95=52.0, players=30, at="12:00:10", feat=late(), extra=fluid),
                                     "[12:00:12] [Server thread/WARN]: Crowded Kingdoms session for Load3 ended: app token expired"]),
                "s0001": "\n".join([meter(at="12:00:00", feat=late()), meter(at="12:00:10", feat=late())]),
                "out": "\n".join([meter(p95=70.0, players=0, at="12:00:00", feat=late()), meter(p95=70.0, players=0, at="12:00:10", feat=late())])}
        run, grid = local_mesh(tmp, logs=logs)
        folder = Path(tmp) / "logs"
        folder.mkdir()
        for sid, text in logs.items():
            (folder / f"{sid}.log").write_text(text + "\n")
        rows, under, over, stopped = holdlog.read_window(grid, folder, "12:00:00", "12:00:59")
        equal((rows["s0000"]["over"], rows["s0001"]["over"], rows["out"]["over"], len(over), over[0][1], rows["s0000"]["longTicks"], rows["s0000"]["longByCause"], rows["s0000"]["tokenExpired"]),
              (1, 0, 2, 1, "s0000", 1, {"game: sched": [1, 103.6]}, 1), "the window read: the game server's line that missed is listed, the default's are counted and not listed")
        check(any("1 tick(s) of 100 ms or more (longest 104 ms): game: sched" in words for words in over[0][6]), f"and put down to the long tick in it: {over[0][6]}")
        text = "\n".join(holdlog.report(grid, rows, under, over, stopped, "12:00:00", "12:00:59"))
        check("**Pace lines kept on 1 of 2 game servers**" in text and "missed on 1**: s0000 (0 under, 1 over)" in text, f"the pace lines: {text[:400]}")
        check("The default server `out` (no player; judged apart): 0 line(s) under 19.5 and 2 at p95 50 ms or over of 2" in text, "the default server apart")
        check("| game: sched | 1 | 104 | 1 |" in text, "the long ticks by cause")
        check("fluidConsequences 2, fluidFlows 226" in text and "fluidSources 8" in text and "Rows this stored for fluids: 10 (sources and what flows made); flowing blocks left out: 226, 22.6 for each row stored" in text,
              f"fluids stored as sources: {text[text.find('### Fluids'):][:400]}")
        check("`app token expired`: 1" in text, "tokens that ran out")
        check("what the sessions' sockets did not take: no `sendsDeferred` in the window's `fleet[...]`" in text, "a jar without the socket's counts says so")
        sends = lambda d, f, m: {**FLEET, "sendsDeferred": d, "sendsFailed": f, "messagesDropped": m}  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp2:
            logs2 = {"s0000": "\n".join([meter(at="12:00:00", fleet=sends(10, 0, 0)), meter(at="12:00:10", fleet=sends(52, 1, 3))]),
                     "s0001": "\n".join([meter(at="12:00:00", fleet=sends(0, 0, 0)), meter(at="12:00:10", fleet=sends(5, 0, 0))]),
                     "out": "\n".join([meter(players=0, at="12:00:00", fleet=sends(0, 0, 0)), meter(players=0, at="12:00:10", fleet=sends(0, 0, 0))])}
            _, grid2 = local_mesh(tmp2, logs=logs2)
            folder2 = Path(tmp2) / "logs"
            folder2.mkdir()
            for sid, body in logs2.items():
                (folder2 / f"{sid}.log").write_text(body + "\n")
            rows2, under2, over2, stopped2 = holdlog.read_window(grid2, folder2, "12:00:00", "12:00:59")
            text2 = "\n".join(holdlog.report(grid2, rows2, under2, over2, stopped2, "12:00:00", "12:00:59"))
            check("sendsDeferred 47, sendsFailed 1, messagesDropped 3; servers that failed a send: s0000; most deferred: s0000 42, s0001 5" in text2,
                  f"the socket's counts: what the window added over the servers, and who failed a send: {text2[text2.find('what the sessions'):][:300]}")
        check("what the stored-edits agent's watch file calls trouble: 0" in text and "orders that ran out (should be none) 0" in text, "the stored edits' own lines counted, and nothing called trouble")
        check("CK's mark: no `editMarked` in the window's `feat8[...]`" in text and "rows a read left alone after an edit: no `feat11` group in the window" in text
              and "a server's own reads (`blocks.editServerReads`): 0 of 3 servers say they read as themselves" in text and "hub calls" not in text and "`feat10`" not in text[:text.find("### The feature meter's groups")]
              and "turned away with a place in the line: 0 join(s) of 0 player(s)**; turned away busy" in text and "joins told the shared world is full: 0 of 0 player(s)**" in text,
              f"a jar from before the two switches: the report says what it lacks and prints no line for a group it has not: {text[text.find('### Block cache'):][:900]}")
        # The jar of 2026-12-06: the mark, a server's own reads, the rows left alone after an edit (feat11) against
        # the most a server may remember, edits sent again, the sign-in line, the hubs and the order of writes.
        # s0001 runs an older jar (a mesh may mix jars during a roll): its lines have none of it and are still read.
        with tempfile.TemporaryDirectory() as tmp3:
            head = "[11:59:00] [main/INFO]: Loading Minecraft 26.3 with Fabric Loader 0.19.5"
            mark = "[11:59:02] [Server thread/INFO]: Crowded Kingdoms server: reads of stored edits ask from CK's mark of how far the read before was complete (blocks.editCompleteThrough)"
            reads = "[11:59:03] [Server thread/INFO]: Crowded Kingdoms server: reads stored block edits as itself, with its org token, where Crowded Kingdoms takes that"
            started = "[11:59:04] [Server thread/INFO]: Stored block edits: this server reads its own ground as it starts, as itself: 9 areas"
            refused = ("[12:00:05] [crowdedkingdoms-edits/INFO]: Stored block edits: Crowded Kingdoms does not let this server read them as itself here (ORG_TOKEN_NOT_ALLOWED; an "
                       "Application API from v2.101.0 takes an org token that holds fleet:session)")

            def newer(at, kept=210, heard=3, calls=10, full=0, lined=1):
                extra = (f" hubs[calls={calls} told=0 unanswered=0 toldBy=- unansweredBy=- startFailed=0 startFailedBy=- full={full} fullBy={'player:' + str(full) if full else '-'}]"
                         " feat8[editLate=0 editLateMsNow=0 editMissed=0 editSentAgain=1 editNotHeld=0 editFailed=0 editReadsFor=0 editReadsNotMade=2 editMarked=5 editOwnRule=1"
                         " editBehindMark=0 editBehindMarkMsNow=0]"
                         " feat10[orderWrites=4 orderWaits=2 orderWaitMaxUs=4000 orderGives=3 orderTakenBack=0 orderHeld=3 orderHeldMaxUs=250000 orderWentOn=0]"
                         f" feat11[editReplacedLeft=1 editReplacedKeptNow={kept} editHeardNoted=4 editHeardLeft=2 editHeardKeptNow={heard}]")
                groups = late()
                groups[3] = {"moves": 9, "dropShared": 7, "dropKept": 1, "dropRefused": 0}
                return meter(at=at, feat=groups, extra=extra).replace("codes=-]", f"codes=- lined={lined} ticketed=0 early=0]")

            # Joining players CK's sign-in could not take at once: held at login; turned away with a place in the line
            # (Load7 three times: it came back sooner than told); turned away busy; told the world is full.
            def away(at, name, ahead, wait):
                return (f"[{at}] [crowdedkingdoms-cluster-login/WARN]: Crowded Kingdoms refused {name} at login: The service is busy. Please try again in a moment. "
                        f"(PLATFORM_BUSY; {ahead} ahead in Crowded Kingdoms' sign-in line, about {wait} s)")

            joins = ["[12:00:01] [crowdedkingdoms-cluster-login/WARN]: Crowded Kingdoms told Load5 to wait at login: The service is busy. Please try again in a moment. "
                     "(PLATFORM_BUSY; 12 ahead in Crowded Kingdoms' sign-in line, about 4 s); sending their sign-in again in 3800 ms",
                     away("12:00:02", "Load6", 600, 60), away("12:00:02", "Load7", 601, 60), away("12:00:04", "Load7", 580, 58), away("12:00:08", "Load7", 540, 54),
                     "[12:00:03] [crowdedkingdoms-cluster-login/WARN]: Crowded Kingdoms refused Load8 at login: The service is busy. Please try again in a moment. (PLATFORM_BUSY)",
                     "[12:00:05] [crowdedkingdoms-cluster-login/WARN]: Crowded Kingdoms refused Load9 at login: Not allowed. (FORBIDDEN)",
                     "[12:00:06] [Server thread/INFO]: Load10 (0992312c-c078-3fb3-907d-03a0edcf65ef) lost connection: The shared world is full right now. There is room when other players leave. Join again later.",
                     "[12:00:07] [Server thread/INFO]: Load10 (0992312c-c078-3fb3-907d-03a0edcf65ef) lost connection: The shared world is full right now. There is room when other players leave. Join again later.",
                     away("11:59:00", "Load4", 9, 20)]
            got = holdlog.turned_away("\n".join(joins), "12:00:00", "12:00:59")
            # Players a server disconnected for what their game left waiting while it moved them on (the mod's PR 136).
            relay = ["[12:00:09] [Netty Epoll Server IO #3/WARN]: Crowded Kingdoms cluster: while Load11 was switched to s0001, 5 packets of their game waited, 1025020 bytes as they "
                     "came, and the next was 205004 bytes: more than is held for one player (4000 packets, 1048576 bytes; 16777216 bytes for all players). They are disconnected, "
                     "and what waited is let go",
                     "[12:00:11] [Netty Epoll Server IO #1/WARN]: Crowded Kingdoms cluster: while Load12 was switched to s0001, 6 packets of their game waited, 1028110 bytes as they "
                     "came, and the next was 0 bytes: more than is held for all players, and theirs was the most (4000 packets, 1048576 bytes; 16777216 bytes for all players). "
                     "They are disconnected, and what waited is let go",
                     "[11:58:00] [Netty Epoll Server IO #1/WARN]: Crowded Kingdoms cluster: while Load13 was switched to s0001, 1 packets of their game waited, 10 bytes as they "
                     "came, and the next was 9000000 bytes: more than is held for one player (4000 packets, 1048576 bytes; 16777216 bytes for all players). They are disconnected, "
                     "and what waited is let go"]
            much = holdlog.too_much_waiting("\n".join(relay), "12:00:00", "12:00:59")
            equal((dict(much["one"]), dict(much["all"]), much["bytes"]), ({"Load11": 1}, {"Load12": 1}, [1025020, 1028110]),
                  "a server's own lines of players it disconnected for what their game left waiting while it moved them on; one outside the window is not counted")
            joins = joins + relay
            equal((dict(got["held"]), dict(got["lined"]), sorted(got["waits"]), got["ahead"], dict(got["busy"]), dict(got["full"])),
                  ({"Load5": 1}, {"Load6": 1, "Load7": 3}, [54, 58, 60, 60], 601, {"Load8": 1}, {"Load10": 2}),
                  "a server's own lines of joins it could not take at once: held, turned away with a place, busy, full; another refusal and a line outside the window are neither")
            logs3 = {"s0000": "\n".join([head, mark, reads, started, newer("12:00:00", calls=10), refused] + joins + [newer("12:00:10", calls=25, full=2, lined=4)]),
                     "s0001": "\n".join([meter(at="12:00:00", feat=late()), meter(at="12:00:10", feat=late())]),
                     "out": "\n".join([head, mark, reads, newer("12:00:00", kept=0, heard=0), newer("12:00:10", kept=0, heard=65536, lined=4)])}
            _, grid3 = local_mesh(tmp3, logs=logs3)
            folder3 = Path(tmp3) / "logs"
            folder3.mkdir()
            for sid, body in logs3.items():
                (folder3 / f"{sid}.log").write_text(body + "\n")
            rows3, under3, over3, stopped3 = holdlog.read_window(grid3, folder3, "12:00:00", "12:00:59")
            equal((rows3["s0001"]["lines"], "editHeardKeptNow" in rows3["s0001"]["now"], rows3["s0000"]["now"]["editReplacedKeptNow"], rows3["s0000"]["sum"]["editHeardNoted"],
                   rows3["s0000"]["switches"]["startAreas"], rows3["s0000"]["switchesInWindow"]["refusedCodes"]), (2, False, 210, 8, 9, {"ORG_TOKEN_NOT_ALLOWED": 1}),
                  "an older server's meter line without feat11 is read as before; a newer one's feat11, and what its log says of the switches")
            text3 = "\n".join(holdlog.report(grid3, rows3, under3, over3, stopped3, "12:00:00", "12:00:59"))
            part = text3[text3.find("### Block cache"):text3.find("### Players a handoff lost")]
            check("CK's mark (`blocks.editCompleteThrough`): 2 of 3 servers say they read from it; reads that asked from the mark 20, checks by the server's own rule 4, "
                  "**rows behind the mark (`editBehindMark`, must read 0): 0**" in part, f"CK's mark: {part}")
            check("a server's own reads (`blocks.editServerReads`): 2 of 3 servers say they read as themselves; 1 read their own ground as they started (9 areas); "
                  "**CK refused a server's read in the window: 1 time(s) on 1 server(s)** (ORG_TOKEN_NOT_ALLOWED 1: s0000), taken again 0; the switch on with no fleet session on 0; "
                  "reads made for another server (`editReadsFor`) 0, not made because it read its own (`editReadsNotMade`) 8. "
                  "Counted from the servers' log lines: this jar's meter does not count the pages a server asked as itself" in part, f"a server's own reads, from log lines: {part}")
            # The mod's PR 133: the meter counts a server's own reads. They are read from its keys where a server writes
            # them, and the line says so; s0001 is still on the older jar.
            keyed = lambda at, asked, refused_, fell, now_: newer(at).replace("feat11[", f"feat11[editAsServer={asked} editAsServerRefused={refused_} editAsServerFailed=1 editFellBack={fell} editAsServerNow={now_} ")  # noqa: E731
            logs4 = {"s0000": "\n".join([head, mark, reads, started, keyed("12:00:00", 9, 0, 0, 1), keyed("12:00:10", 4, 1, 6, 0)]),
                     "s0001": logs3["s0001"], "out": "\n".join([head, mark, reads, keyed("12:00:00", 2, 0, 0, 1), keyed("12:00:10", 2, 0, 0, 1)])}
            with tempfile.TemporaryDirectory() as tmp4:
                _, grid4 = local_mesh(tmp4, logs=logs4)
                folder4 = Path(tmp4) / "logs"
                folder4.mkdir()
                for sid, body in logs4.items():
                    (folder4 / f"{sid}.log").write_text(body + "\n")
                rows4, under4, over4, stopped4 = holdlog.read_window(grid4, folder4, "12:00:00", "12:00:59")
                text4 = "\n".join(holdlog.report(grid4, rows4, under4, over4, stopped4, "12:00:00", "12:00:59"))
                check("**From the meter (`feat11`, on 2 of 3 servers): pages asked as itself 17, refused by CK 1, failed 4, reads that fell back to a player's token (`editFellBack`) 6; "
                      "reading their own ground with no player at the window's end (`editAsServerNow`) 1 server(s)**; the servers without these keys are counted from their log lines above" in text4,
                      f"a server's own reads, from the meter's keys where the jar has them: {text4[text4.find('- a server'):][:900]}")
                check("s0000: CK refused its read as itself 1 time(s)" in text4, "and a refusal counted by the meter is trouble, with no log line of it")
            check("rows a read left alone after an edit (`feat11`, on 2 of 3 servers): after an own edit 4, after a heard one 8; heard edits noted 16; "
                  "**own edits remembered: most on one server 210 of 65,536 (0.3%, s0000), at the window's end 210 in all; heard edits remembered: most on one server 65,536 of "
                  "65,536 (100.0%, out), at the window's end 65,539 in all**" in part, f"feat11, with the most a server may remember beside what it remembers: {part}")
            check("edits CK held none of when they were looked up: sent again 4, still not held after three tries (`editNotHeld`) 0" in part, "edits sent again")
            check("out: as many heard edits remembered as it may hold (65,536)" in part and "s0000: CK refused its read as itself 1 time(s)" in part
                  and "what the stored-edits agent's watch file calls trouble: 2" in part, f"a server that is full, and one CK refused, are trouble: {part}")
            check("lined 6, ticketed 0, early 0" in text3, "the sign-in line's counts, since the window began")
            check("joins CK's sign-in line held: at login, their sign-in asked again, 1 of 1 player(s); **turned away with a place in the line: 4 join(s) of 2 player(s)**, "
                  "told to wait 60 s at the median and 60 s at the longest, 601 ahead at the most; one player at the most 3 time(s) (Load7), 1 player(s) more than twice "
                  "(a player who waits as told is turned away once or twice); turned away busy with no place 1 of 1 player(s)" in text3,
                  f"the joins the sign-in line held, in the report: {text3[text3.find('- joins CK'):][:500]}")
            check("**joins told the shared world is full: 2 of 1 player(s)**, one player at the most 2 time(s) (Load10)" in text3, "and the joins told the world is full")
            check("**players disconnected for what their game left waiting while a server moved them on: 2 time(s), 2 player(s)** (past their own bound 1, past the bound for "
                  "all players and theirs the most 1; 1,028,110 bytes had waited at the most" in text3, f"and the players the relay disconnected for what waited\n{text3[-1500:]}")
            check("hub calls (startFailed: a hub that could not start; full: the app's compute ceiling, where a player is told the world is full; both should read 0): "
                  "calls 15, told 0, unanswered 0, startFailed 0, full 2; servers with a start that failed or the ceiling met: s0000" in text3, f"the hubs' calls: {text3[text3.find('- hub calls'):][:300]}")
            check("stacks players threw (`feat4`): shared 28, kept on their own server's ground because the region was full (`dropKept`) 4, refused 0" in text3, "thrown stacks, and those a full region left where they fell")
            check("things given to the world 12, answered for by CK 12, taken back 0, **records that went on with a give unanswered (`orderWentOn`, should read 0): 0**; "
                  "longest hold 250 ms (" in text3, f"the order of the world's writes: {text3[text3.find('(`feat10`)') - 60:][:300]}")
        seam = holdlog.seam_lines("\n".join([
            "[11:59:00] [Server thread/INFO]: Crowded Kingdoms server: warmed up for the first player from another server in 140 ms (a ghost and a copy made and taken away)",
            "[12:00:01] [Server thread/WARN]: Crowded Kingdoms redstone seam: s0001's tick 900 was late: tick 901 went on without it after 200 ms; it is not waited for until it has kept up for 80 ticks",
            "[12:00:02] [Server thread/INFO]: Crowded Kingdoms redstone seam: head room: cutTicks=10 lastCutMs=3.5 aheadMs=91.0 movedMs=12.0 skipped=0",
            "[12:00:12] [Server thread/INFO]: Crowded Kingdoms redstone seam: head room: cutTicks=14 lastCutMs=2.0 aheadMs=95.5 movedMs=13.0 skipped=1",
            "[12:00:12] [Server thread/INFO]: Crowded Kingdoms redstone seam: s0001 tick=901 sent=1 applied=1 slips=0 held=1 askedAgain=3",
            "[12:00:13] [Server thread/WARN]: Crowded Kingdoms redstone seam: this server's copy of s0001's column 3 4 differed from it; copying it again"]), "12:00:00", "12:00:59")
        equal(seam, {"letGos": [("12:00:01", "s0001", 200.0)], "headRoom": {"cut": 4, "lastCutMs": 2.0, "aheadMs": 95.5, "movedMs": 13.0, "skipped": 1}, "askedAgain": 3, "differed": 1,
                     "warmedMs": 140, "warmFailed": False}, "the seam's own lines: a let-go, the head room's cuts, columns asked again, copies that differed, the warm-up")
        check("let-gos the logs tell" in text and "head room: no `head room: cutTicks=` line" in text and "warmed up at start (a ghost and a copy made and taken away): 0 of 3 servers" in text,
              f"and the report's seam part: {text[text.find('### Seam'):][:500]}")
        (folder / "s0001.log").unlink()
        (folder / "s0001.log.gz").write_bytes(__import__("gzip").compress((logs["s0001"] + "\n").encode()))
        equal(holdlog.read_window(grid, folder, "12:00:00", "12:00:59")[0]["s0001"]["lines"], 2, "a log kept packed is read too")
        # The rings' rounds, counted by the mod's own script from the `Redstone watch` lines.
        script = Path(tmp) / "seam-rounds.py"
        script.write_text("import sys\nfor path in sys.argv[1:]:\n    if path.startswith('--'):\n        break\n"
                          "    print(f'{path}: ring.a-b.a: 10 rounds, 9 of them 56 ticks (90.0%), longest 57, others: {{57: 1}}')\n    print(f'{path}: ring.a-b.b: seen 1 time(s), no round')\n")
        (folder / "s0000.log").write_text(logs["s0000"] + "\n[12:00:01] [Server thread/INFO]: Redstone watch ring.a-b.a tick=1 crossings=0 state=x\n")
        rounds, lines = holdlog.rounds_report(script, folder, grid, "12:00:00", "12:00:59")
        equal((rounds, len(lines)), ([{"watch": "ring.a-b.a", "rounds": 10, "exact": 9, "longest": 57, "others": "{57: 1}"}, {"watch": "ring.a-b.b", "rounds": 0, "exact": 0, "longest": 0, "others": "no round"}], 2),
              "only servers with watch lines are counted, and the script's lines are read")
        text = "\n".join(holdlog.report(grid, rows, under, over, stopped, "12:00:00", "12:00:59", rounds))
        check("2 watched block(s), 1 with a round; 9 of 10 rounds the usual length (90.0%)" in text and "watched and no round in the window: ring.a-b.b" in text, f"the rounds in the report: {text[text.find('### Seam'):][:600]}")


def test_boxes():
    with tempfile.TemporaryDirectory() as tmp:
        run, grid = local_mesh(tmp, cols=3, rows=3, origin_x=-37, origin_z=157)
        boxes = mesh.home_boxes(grid, 96, 24)
        equal((boxes["s0101"], boxes["s0000"], boxes["s0001"], boxes["s0202"]),
              ((-496, 2608, -113, 2991), (-568, 2536, -305, 2799), (-496, 2536, -113, 2799), (-304, 2800, -41, 3063)),
              "a cell grown 96 blocks over each of its lines and kept 24 inside the grid's edge: the centre on four sides, an edge on three, a corner on two")
        clients = [Bots() for _ in range(9)]
        try:
            # A load client a grid server, as on machines: generators.txt names them in the grid's order.
            grid["local"] = False
            (run / "mesh.json").write_text(json.dumps(grid))
            (run / "generators.txt").write_text("".join(f"lg-c{k} 127.0.0.1 127.0.0.1:{bot.port}\n" for k, bot in enumerate(clients)))
            with quiet() as (out, _):
                mesh.main(["boxes", "--run", str(run), "--near", "96"])
            equal((clients[4].lines, clients[0].lines, clients[8].lines), (["bounds -496 2608 -113 2991"], ["bounds -568 2536 -305 2799"], ["bounds -304 2800 -41 3063"]),
                  "--near: client k is told the box of the k-th grid server")
            check("lg-c4            s0101 bounds -496 2608 -113 2991: ok" in out.getvalue() and "boxes: 9 of 9 load client(s) took the box of their own server, 96 blocks over its lines" in out.getvalue(),
                  f"and each is printed: {out.getvalue()}")
            with quiet() as (out, _):
                mesh.main(["boxes", "--run", str(run)])
            equal({bot.lines[-1] for bot in clients}, {"bounds -568 2536 -41 3063"}, "without --near: the whole grid for every client")
            (run / "generators.txt").write_text(f"lg-c0 127.0.0.1 127.0.0.1:{clients[0].port}\n")
            check("one a server" in str(exits(mesh.main, ["boxes", "--run", str(run), "--near", "96"])), "--near with fewer clients than servers is refused")
        finally:
            for bot in clients:
                bot.close()


def test_watch():
    with tempfile.TemporaryDirectory() as tmp:
        logs = {"out": meter(players=0, fleet=dict(FLEET, carried=0)),
                "s0000": "\n".join([meter(tps=19.0, p95=70, feat=feat(seamWaits=1000)), meter(tps=19.9, p95=20, fleet=FLEET, feat=feat(seamWaits=5))]),
                "s0001": OLD}
        run, grid = local_mesh(tmp, logs=logs)
        (run / "run.json").write_text(json.dumps({"label": "a label"}))
        bots = Bots()
        mesh.CONTROL_PORT, kept = bots.port, mesh.CONTROL_PORT
        try:
            out_file = Path(tmp) / "deep" / "watch.jsonl"
            versions = Path(tmp) / "versions.sh"
            versions.write_text("#!/bin/sh\necho 'ck-api host-1 v2.94.0 since Sun 2026-11-29 16:49:10 UTC state active load 0.42'\n")
            versions.chmod(0o755)
            with quiet() as (out, _):
                mesh.main(["watch", "--run", str(run), "--all", "--out", str(out_file), "--with-bots", "--every", "0.05", "--samples", "2", "--versions-cmd", str(versions)])
            text = out.getvalue()
            check("id         tps    avg    p95     max plyrs links  heap  load late  parts" in text, "the columns are the ones there were")
            check("-- 3 of 3 servers reporting; players 61;" in text, "the sums line")
            check("-- fleet sessions since the servers started: carried=30 carries=200" in text, "the fleet line")
            check("-- features, in the last 1 meter line(s) a server, sum(server with the most): mirBytes=3000(s0000:3000)" in text and "seamWaits=5(s0000:5)" in text,
                  f"the features line: the first reading counts a log's last line only\n{text}")
            check("-- bots: total=100" in text and "act_blocks_ok=" in text, "the bots line")
            check("bots turned away with words" not in text, "a load client from before 2026-12-06 has no counts of bots turned away, and watch has no line for them")
            bots.extra = " connect_retries=3 line_told=12 line_waiting=4 line_in=8 line_waited_s=400 line_waited_s_max=75 busy_told=0 full_told=2 full_stopped=2 full_waiting=0"
            with quiet() as (told, _):
                mesh.main(["watch", "--run", str(run), "--all", "--with-bots"])
            check("-- bots turned away with words: CK's sign-in line: 4 waiting now, told to wait 12 time(s); 8 got in after waiting, 50 s on average and 75 s at the longest; "
                  "told the world is busy 0 time(s); told the world is full 2 time(s) (2 stopped, 0 waiting to try again)" in told.getvalue(),
                  f"watch --with-bots: the bots the sign-in line holds and the ones told the world is full: {told.getvalue()[-600:]}")
            bots.extra = ""
            lines = [json.loads(line) for line in out_file.read_text().splitlines()]
            equal(len(lines), 2, "--out: one object a sample")
            one = lines[0]
            equal((one["label"], len(one["servers"]), one["bots"]["play"], one["bots"]["generators"]), ("a label", 3, 100, 1), "a sample: label, servers, bots")
            equal(one["servers"][1]["groups"]["fleet"]["carryMsP99"], 20, "a sample has every server's groups")
            equal(one["summary"]["fleet"]["carries"]["sum"], 200, "and the sums")
            equal((one["versions"]["lines"], one["versions"]["changed"], "versions" in lines[1]),
                  (["ck-api host-1 v2.94.0 since Sun 2026-11-29 16:49:10"], False, False), "the platform's versions, in the sample they were read with")
            check(time.strptime(one["t"], "%Y-%m-%dT%H:%M:%SZ"), "and the time")
            with quiet() as (out, _):
                mesh.main(["watch", "--run", str(run), "--json"])
            rows = json.loads(out.getvalue())
            equal((rows[1]["id"], rows[1]["tps"], rows[1]["groups"]["feat2"]["seamWaits"], rows[1]["interval"]["lines"], rows[2]["signin"], rows[2]["groups"]),
                  ("s0000", 19.9, 5, 1, "", {"parts": {"relay": 3.1, "presence": 1.2}}), "--json: the rows there were, groups, and the interval")
            # A sampler reads on from where it stopped: every meter line since, not only the last.
            sampler = mesh.Sampler(run, grid)
            first = sampler.sample()
            log = run / "local" / "s0000" / "server.log"
            with open(log, "a") as file:
                file.write("\n".join([meter(tps=18.5, p95=64, fleet=dict(FLEET, carries=130), feat=feat(seamWaits=7, seamWaitMaxUs=900)),
                                      meter(tps=20.0, p95=11, fleet=dict(FLEET, carries=150), feat=feat(seamWaits=3, seamWaitMaxUs=100))]) + "\n")
            second = sampler.sample()
            row = second["servers"][1]
            equal((first["servers"][1]["interval"]["lines"], row["interval"]["lines"], row["tps"], row["groups"]["fleet"]["carries"]), (1, 2, 20.0, 150), "two lines came; the columns are the last one's")
            equal((row["interval"]["tpsMin"], row["interval"]["p95Max"], row["interval"]["groups"]["feat2"]["seamWaits"], row["interval"]["groups"]["feat2"]["seamWaitMaxUs"]),
                  (18.5, 64.0, 10, 900), "the dip between the readings is seen, the counts of both lines are added up")
            equal((second["summary"]["tpsMin"], second["summary"]["tpsMinAnyLine"], second["summary"]["feat"]["seamWaits"]["sum"]), (19.8, 18.5, 10), "and the sums say so")
            third = sampler.sample()
            equal((third["servers"][1]["tps"], third["servers"][1]["interval"]["lines"], third["summary"].get("feat", {}).get("seamWaits", {}).get("sum", 0)), (20.0, 0, 0),
                  "no new line: the last one stands, and nothing is counted twice")
            sampler.heard["s0000"] -= mesh.SILENT_AFTER + 1
            equal(sampler.sample()["servers"][1]["tps"], None, "a server with no meter line for too long is not reporting")
            log.write_text(meter(tps=20.0, p95=9) + "\n")
            equal(sampler.sample()["servers"][1]["tps"], 20.0, "a log that started again (a fresh server) is read from its end")
        finally:
            mesh.CONTROL_PORT = kept
            bots.close()


def test_watch_places():
    """A 3 x 3: the centre apart from the edges and the corners, a slow line with what it is put down to, the reads."""
    with tempfile.TemporaryDirectory() as tmp:
        slot = "[10:00:00] [Server thread/INFO]: Crowded Kingdoms server: saves the world {0} s into every 300 s of the clock, apart from the cluster's other servers\n"
        logs = {"out": meter(players=0)}
        for index, sid in enumerate(f"s{row:02d}{col:02d}" for row in range(3) for col in range(3)):
            logs[sid] = slot.format(30 * index) + meter(tps=20.0, p95=10 + index, players=40, fleet=dict(FLEET, here=40, uncarried=0, idle=0, up=1, left=3), feat=late())
        run, grid = local_mesh(tmp, cols=3, rows=3, logs=logs)
        sampler = mesh.Sampler(run, grid)
        first = sampler.sample()
        equal((sampler.slots["s0101"], sampler.slots["s0000"], sampler.slots["out"]), ((120, 300), (0, 300), None), "each server's save slot, from the line it wrote as it started")
        equal([row["place"] for row in first["servers"]][:6], ["default", "corner", "edge", "corner", "edge", "centre"], "every row has its place")
        equal(first["summary"]["places"]["centre"], {"servers": ["s0101"], "players": 40, "tpsMin": 20.0, "tpsMinServer": "s0101", "avgMean": 7.0, "p95Worst": 14, "p95WorstServer": "s0101",
                                                     "busyMean": 9.1}, "the centre by itself: its pace, its mean tick and its thread's work")
        equal((first["summary"]["places"]["edge"]["servers"], first["summary"]["places"]["corner"]["p95WorstServer"]), (["s0001", "s0100", "s0102", "s0201"], "s0202"), "the edges and the corners")
        equal((first["summary"]["fleet"]["here"]["now"], first["summary"]["fleet"]["uncarried"]["now"], first["summary"]["fleet"]["left"]["sum"]), (360, 0, 27),
              "here and uncarried are players now, added up; left is a count")
        check("slow" not in first["summary"] and "editReads" not in first["summary"], "nothing slow, and a first reading counts no log lines")
        with open(run / "local" / "s0101" / "server.log", "a") as file:
            # 14:02:00 is 120 s into its five minutes (the centre's own save); s0100 saves 90 s into them, at 14:01:30.
            file.write("\n".join([meter(tps=19.3, p95=30, players=41, at="14:01:20", feat=late(cache={"cacheOnMaxUs": 163000})),
                                  meter(tps=19.4, p95=28, players=41, at="14:01:40", feat=late(seam={"seamLetGos": 1})),
                                  meter(tps=19.2, p95=33, players=41, at="14:02:08", feat=late()),
                                  "[14:02:13] [Server thread/INFO]: Crowded Kingdoms: Loaded 6000 block edits in area a-3,21 (since the last read): 40 new to this server, 31 put in, "
                                  "5 waiting for their chunks, 4 sent to the servers that run them",
                                  meter(tps=20.0, p95=12, players=41, at="14:02:22", fleet=dict(FLEET, here=41, uncarried=1, idle=0, up=1, left=3), feat=late())]) + "\n")
        second = sampler.sample()
        slow = second["summary"]["slow"]
        equal([(one["server"], one["at"], one["causes"]) for one in slow],
              [("s0101", "14:01:20", ["cache write"]), ("s0101", "14:01:40", ["neighbour's save", "let-go"]), ("s0101", "14:02:08", ["save"])],
              "each line under 19.5 with what it is put down to: a cache write; a let-go as s0100 saved; the centre's own save")
        equal(second["summary"]["editReads"], {"new": 40, "putIn": 31, "reads": 1, "rows": 6000, "sent": 4, "waiting": 5, "whole": 0}, "the reads the logs name since the reading before")
        with quiet() as (out, _):
            mesh.print_watch(second, type("A", (), {"every": 0, "all": True, "worst": 12})())
        text = out.getvalue()
        check("-- by place: centre (s0101): tps min 20.0, tick mean 6.0, busy " in text and ", p95 worst 12.0, players 41 | edge (4): tps min 20.0 (s0001), tick mean 7.0, p95 worst 17.0, players 160 | corner (4)" in text,
              f"the centre's own line, then the edges and the corners:\n{text}")
        check("-- under 19.5: s0101 14:01:20 19.3 tps, p95 30.0, longest 60.0 ms: cache write 163 ms" in text and ": s0100 saves; 1 let-go(s)" in text and ": own save" in text,
              f"the slow lines, each with its cause:\n{text}")
        check("-- stored-edit reads the logs name since the reading before: 1 (0 whole), 6,000 rows, 40 new, 31 put in, 5 waiting, 4 sent on" in text, "the reads")
        check("-- fleet sessions since the servers started: carried=270 carries=900" in text and "here=361" in text and "uncarried=1" in text, f"the fleet line has the gauges:\n{text}")
        with open(run / "local" / "s0000" / "server.log", "a") as file:
            file.write("[14:03:00] [Server thread/ERROR]: Encountered an unexpected exception\njava.lang.StackOverflowError\n")
        third = sampler.sample()
        equal(third["summary"]["ended"], {"s0000": {"crashed": 1, "stopping": 0, "started": 0}}, "a server that ended by itself is seen in the reading it happened in")
        with quiet() as (out, _):
            mesh.print_watch(third, type("A", (), {"every": 0, "all": True, "worst": 12})())
        check("-- s0000: crash lines 1" in out.getvalue(), "and said")


def test_down():
    with tempfile.TemporaryDirectory() as tmp:
        run, grid = local_mesh(tmp)
        # Two "servers": one goes when told, one takes no notice of being told.
        polite = subprocess.Popen(["sleep", "60"])
        deaf = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
        time.sleep(0.5)
        (run / "local" / "s0000" / "pid").write_text(str(polite.pid))
        (run / "local" / "s0001" / "pid").write_text(str(deaf.pid))
        (run / "local" / "out" / "pid").write_text("not a pid")
        try:
            threading.Thread(target=polite.wait, daemon=True).start()
            threading.Thread(target=deaf.wait, daemon=True).start()
            check("still running: s0000" in str(exits(mesh.main, ["up", "--run", str(run)])), "up does not start a server beside one that is running")
            with quiet() as (out, _):
                code = exits(mesh.main, ["down", "--run", str(run), "--wait", "2"])
            equal(code, 1, "a server that did not stop is an error")
            check(not (run / "local" / "s0000" / "pid").exists() and not mesh.pid_alive(polite.pid), "the one that stopped: gone, its pid file with it")
            check((run / "local" / "s0001" / "pid").exists() and mesh.pid_alive(deaf.pid), "the one still running keeps its pid file")
            check(not (run / "local" / "out" / "pid").exists(), "a pid file that names nothing is cleared")
            equal(exits(mesh.main, ["down", "--run", str(run), "--wait", "1", "--kill"]), None, "--kill ends it")
            check(not (run / "local" / "s0001" / "pid").exists() and not mesh.pid_alive(deaf.pid), "and then its pid file goes")
        finally:
            for process in (polite, deaf):
                if process.poll() is None:
                    process.kill()


# A stage in the shape of the mod's tools/mesh-stages: what it says of itself first, then its steps, written for the
# line at x = 2000 and the box every stage there uses (z -224 to -209).
STAGE_WEST = """# stage: levers
# box: 1984,60,-224 2015,80,-209
# points: 1996,70,-222;2003,70,-220
# A lever west of the line, dust over it to a lamp; a lever east of it the other way.
console forceload add 1984 -224 2015 -209
?seam
console fill 1984 69 -224 1999 69 -209 minecraft:smooth_stone
console fill 1984 70 -224 1999 80 -209 minecraft:air
wait 2
console fill 1997 70 -222 1999 70 -222 minecraft:redstone_wire
console setblock 1996 70 -222 minecraft:lever[face=floor,facing=east,powered=false]
console setblock 1996 70 -220 minecraft:redstone_lamp
console summon minecraft:cow 1996.5 70 -218.5 {Tags:["ckstage_levers"]}
console kill @e[type=minecraft:item,x=2000,y=70,z=-216,distance=..24]
?near minecraft:cow 1998 -216 1
?state 2003 70 -222 minecraft:redstone_lamp
note done
"""
STAGE_EAST = """# stage: levers
# box: 1984,60,-224 2015,80,-209
# points: 1996,70,-222;2003,70,-220
console forceload add 1984 -224 2015 -209
console fill 2000 69 -224 2015 69 -209 minecraft:smooth_stone
console fill 2000 70 -222 2002 70 -222 minecraft:redstone_wire
console setblock 2003 70 -222 minecraft:redstone_lamp
console setblock 2003 70 -220 minecraft:lever[face=floor,facing=east,powered=false]
note done
"""
STAGE_REMOVE_WEST = """# stage: levers (removal)
# box: 1984,60,-224 2015,80,-209
console fill 1984 70 -224 1999 80 -209 minecraft:air
console kill @e[type=minecraft:item,x=2000,y=70,z=-216,distance=..24]
console forceload remove 1984 -224 2015 -209
note done
"""
# A stage that says nothing of itself: its room and its levers are read from its steps.
PLAIN_WEST = """console forceload add 1984 -112 2015 -97
console fill 1984 69 -112 1999 69 -97 minecraft:smooth_stone
console setblock 1996 70 -100 minecraft:lever[face=floor,facing=east,powered=false]
console fill 1997 70 -100 1999 70 -100 minecraft:redstone_wire
console setblock 1990 70 -104 minecraft:stone_button[face=floor]
"""
PLAIN_EAST = """console fill 2000 70 -100 2004 70 -100 minecraft:redstone_wire
console setblock 2005 70 -100 minecraft:redstone_lamp
console setblock 2002 70 -106 minecraft:water
"""


def test_remote_stop():
    """A remote server is stopped by the console's `stop` first, and by systemd only after a wait."""
    text = mesh.remote_stop(45)
    check(text.index("console stop") < text.index("seq 1 45") < text.index("sudo systemctl stop mc-mesh"), "the console's stop, the wait, then systemd's stop")
    check(f">> {mesh.REMOTE_DIR}/steps.txt" in text, "the stop goes through the step file the server reads")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        run = tmp / "run"
        (tmp / "hosts.txt").write_text("a 192.0.2.1 100.64.0.1\nb 192.0.2.2 100.64.0.2\n")
        with quiet():
            mesh.main(["plan", "--run", str(run), "--cols", "1", "--rows", "1", "--hosts", str(tmp / "hosts.txt")])
        sent, kept = [], mesh.ssh

        def far(server, command, timeout=120, input=None):
            sent.append((server["id"], command, timeout))
            return ("still running after 30 s of the console's stop; ended by systemd\n" if server["id"] == "out" else "") + "stopped\n"

        mesh.ssh = far
        try:
            with quiet() as (out, _):
                mesh.main(["down", "--run", str(run), "--wait", "30"])
        finally:
            mesh.ssh = kept
        equal(sorted(name for name, _, _ in sent), ["out", "s0000"], "down reaches every server")
        check(all("console stop" in command and command.rstrip().endswith("echo stopped") and timeout >= 90 for _, command, timeout in sent),
              "each is sent the console's stop and waited for")
        check("down: 2 of 2 stopped" in out.getvalue() and "out: still running after 30 s" in out.getvalue(), "and a server that had to be ended by systemd is named")


def test_stage():
    equal(scenario.shift("console fill 1984 69 -112 1999 69 -97 minecraft:stone", 192, 32, []), "console fill 2176 69 -80 2191 69 -65 minecraft:stone", "x y z twice")
    equal(scenario.shift("tp Tester1 1992.5 -199", -384, 16, []), "tp Tester1 1608.5 -183", "x z with a fraction")
    equal(scenario.shift("console kill @e[type=minecraft:item,x=2000,y=70,z=-104,distance=..20]", 192, 16, []), "console kill @e[type=minecraft:item,x=2192,y=70,z=-88,distance=..20]", "x= and z= in a selector")
    equal(scenario.shift('console summon minecraft:cow 1996.5 70 -218.5 {Tags:["ckstage_mobpen"],PersistenceRequired:1b}', 192, -448, []),
          'console summon minecraft:cow 2188.5 70 -666.5 {Tags:["ckstage_mobpen"],PersistenceRequired:1b}', "a summon with fractions and a tag after it")
    equal(scenario.shift("?near minecraft:cow 1998 -216 1", 192, -448, []), "?near minecraft:cow 2190 -664 1", "x z after a word")
    equal(scenario.shift("console forceload remove 1984 -224 2015 -209", 192, -448, []), "console forceload remove 2176 -672 2207 -657", "x z twice")
    equal(scenario.shift_z("console setblock 1996 70 -184 minecraft:lever", 100, []), "console setblock 1996 70 -84 minecraft:lever", "shift_z moves only z")
    # A stage closed in a box: each side walls its own half of the stage's room, roofs it and clears it once more.
    room = [1984, 60, -224, 2015, 80, -209]
    equal(mesh.box_steps(room, "west", "minecraft:glass"),
          ["console fill 1984 70 -224 1999 73 -224 minecraft:glass", "console fill 1984 70 -209 1999 73 -209 minecraft:glass", "console fill 1984 70 -224 1984 73 -209 minecraft:glass",
           "console fill 1984 73 -224 1999 73 -209 minecraft:glass", "console fill 1985 70 -223 1999 72 -210 minecraft:air"], "west's half: two long walls, the far end, the roof, the air inside")
    equal(mesh.box_steps(room, "east", "minecraft:glass")[2:],
          ["console fill 2015 70 -224 2015 73 -209 minecraft:glass", "console fill 2000 73 -224 2015 73 -209 minecraft:glass", "console fill 2000 70 -223 2014 72 -210 minecraft:air"],
          "east's half ends at the room's far side and is open at the line")
    half = ["console forceload add 1984 -224 2015 -209", "?seam", "console fill 1984 60 -224 1999 68 -209 minecraft:stone", "console fill 1984 70 -224 1999 80 -209 minecraft:air",
            "wait 2", "console setblock 1997 69 -216 minecraft:redstone_lamp"]
    built = mesh.boxed(half, room, "west", "minecraft:glass")
    equal((built[:4], built[4:9], built[9:]), (half[:4], mesh.box_steps(room, "west", "minecraft:glass"), half[4:]),
          "the box goes up once the floor is laid and the room cleared, before anything of the stage is set")
    equal(scenario.shift(built[6], 704, -80, [], True), "console fill -304 70 2688 -289 73 2688 minecraft:glass", "and is moved and turned like the stage's own steps")
    unknown = []
    scenario.shift("frobnicate 2000 70 5", 16, 16, unknown)
    equal(unknown, ["frobnicate 2000 70 5"], "a step it cannot read is left and listed")
    with tempfile.TemporaryDirectory() as tmp:
        # Four columns and three rows: lines at x 2000, 2192 and 2384; rows of z -1056, -864 and -672.
        run, grid = local_mesh(tmp, cols=4, rows=3)
        stages = Path(tmp) / "stages"
        stages.mkdir()
        for name, text in (("levers.west", STAGE_WEST), ("levers.east", STAGE_EAST), ("levers.remove.west", STAGE_REMOVE_WEST),
                           ("levers.remove.east", STAGE_REMOVE_WEST.replace("1984 70 -224 1999", "2000 70 -224 2015")),
                           ("clock.west", STAGE_WEST.replace("stage: levers", "stage: clock").replace("# points: 1996,70,-222;2003,70,-220", "# points:")),
                           ("clock.east", STAGE_EAST.replace("# points: 1996,70,-222;2003,70,-220", "# points:")),
                           ("plain.west", PLAIN_WEST), ("plain.east", PLAIN_EAST)):
            (stages / name).write_text(text)
        equal(mesh.stage_header(stages / "levers.west"), {"box": [1984, 60, -224, 2015, 80, -209], "points": ["1996,70,-222", "2003,70,-220"]}, "what a stage says of itself")
        equal(mesh.stage_header(stages / "clock.west")["points"], [], "a stage with nothing to use says so")
        equal(mesh.stage_header(stages / "plain.west"), {"box": None, "points": None}, "and one that says nothing")
        pairs = mesh.line_pairs(grid)
        equal((len(pairs), pairs[0][0]["id"], pairs[0][1]["id"]), (9, "s0000", "s0001"), "every west|east pair")
        equal(len({pair[0]["row"] for pair in mesh.spread_pairs(grid, 3)}), 3, "three pairs are in three rows")
        equal(len({s["id"] for pair in mesh.spread_pairs(grid, 6) for s in pair}), 12, "six pairs share no server")
        equal(len(mesh.spread_pairs(grid, 50)), 9, "no more pairs than there are")
        with quiet() as (out, _):
            mesh.main(["stage", "--run", str(run), "--stages", str(stages), "--list"])
        check(out.getvalue().strip().endswith("clock, levers, plain"), f"--list names the stages, not their removals: {out.getvalue()}")
        base = ["stage", "--run", str(run), "--stages", str(stages)]
        with quiet() as (out, _):
            mesh.main(base + ["--stage", "levers", "--west", "s0101", "--east", "s0102", "--no-wait"])
        text = out.getvalue()
        # s0101|s0102: the line is at chunk 137, x 2192 (+192); the row is z -864..-673, its middle -768; the box's middle is -216: -544, to z -768..-753.
        west = (run / "local" / "s0101" / "steps.txt").read_text().splitlines()
        east = (run / "local" / "s0102" / "steps.txt").read_text().splitlines()
        check("s0101|s0102: line at x 2192 (moved +192 x, -544 z)" in text, f"where the stage goes: {text[:200]}")
        equal(west[0], "console forceload add 2176 -768 2207 -753", "the forceload, moved")
        equal(west[6], "console setblock 2188 70 -766 minecraft:lever[face=floor,facing=east,powered=false]", "the lever, moved")
        equal(west[8], 'console summon minecraft:cow 2188.5 70 -762.5 {Tags:["ckstage_levers"]}', "the summon, moved")
        equal(west[9], "console kill @e[type=minecraft:item,x=2192,y=70,z=-760,distance=..24]", "the selector, moved")
        check(not any(line == "note done" for line in west) and west[-1].startswith("note staged levers s"), "the stage's own last note is left out; one note says it is laid")
        equal(east[4], "console setblock 2195 70 -764 minecraft:lever[face=floor,facing=east,powered=false]", "east's half")
        check("s0101|s0102: activity-points redstone 2188,70,-766;2195,70,-764" in text, "the stage's own points, moved, as activity-points takes them")
        record = json.loads((run / "stages" / "levers.json").read_text())
        equal((record["points"], record["pairs"][0]["lineX"], record["pairs"][0]["dz"], record["pairs"][0]["z"]),
              ({"redstone": ["2188,70,-766", "2195,70,-764"]}, 2192, -544, [-768, -753]), "the record")
        equal(mesh.points_of(["mobs=1,2,3"], [str(run / "stages" / "levers.json")], guards=False), {"redstone": ["2188,70,-766", "2195,70,-764"], "mobs": ["1,2,3"]},
              "the record's places, for bots and the ladder")
        equal(record["pairs"][0]["guard"], ["2180,70,-764", "2180,70,-756", "2188,70,-764", "2188,70,-756", "2196,70,-764", "2196,70,-756", "2204,70,-764", "2204,70,-756"],
              "and guard points over its floor, eight blocks apart, at the height it is built at")
        equal(mesh.points_of([], [str(run / "stages" / "levers.json")])["blocks"], record["pairs"][0]["guard"], "which go to the load client under a role that clicks nothing")
        kept = mesh.LINE_ROOM
        mesh.LINE_ROOM = 60
        with quiet() as (_, err):
            crowded = mesh.points_of([], [str(run / "stages" / "levers.json")])
        mesh.LINE_ROOM = kept
        check(len(crowded["blocks"]) == 4 and len(crowded["fluids"]) == 4 and "redstone" in crowded and len(crowded["redstone"]) == 2,
              f"more guard points than one control line takes go on under the next role: {crowded}")
        equal(mesh.guard_points([1984, 60, -224, 2015, 80, -209]), ["1988,70,-220", "1988,70,-212", "1996,70,-220", "1996,70,-212", "2004,70,-220", "2004,70,-212", "2012,70,-220", "2012,70,-212"],
              "the mod's stage box: eight guard points")
        # A second and a third stage on the same pair go beside the first, a chunk apart, never on top of it.
        with quiet() as (out, _):
            mesh.main(base + ["--stage", "clock", "--west", "s0101", "--east", "s0102", "--no-wait"])
        check("(moved +192 x, -528 z)" in out.getvalue() and ": activity-points " not in out.getvalue() and "8 guard points" in out.getvalue(),
              f"the next stage on the pair: one chunk on; it has no points to click, and its floor is guarded: {out.getvalue()[:300]}")
        with quiet() as (out, _):
            mesh.main(base + ["--stage", "clock", "--west", "s0201", "--east", "s0202", "--no-wait", "--box", "glass"])
        boxed_west = (run / "local" / "s0201" / "steps.txt").read_text().splitlines()
        entry = [e for e in json.loads((run / "stages" / "clock.json").read_text())["pairs"] if e["west"] == "s0201"][0]
        check(sum("minecraft:glass" in line for line in boxed_west) == 4 and entry.get("box") == "glass" and len(entry.get("room") or []) == 6,
              f"--box: four fills of glass on each side, and the record says the stage is boxed: {entry.get('box')} {entry.get('room')}")
        with quiet() as (out, _):
            mesh.main(base + ["--stage", "plain", "--west", "s0101", "--east", "s0102", "--no-wait", "--points", "fluids=^minecraft:(water|lava)$"])
        text = out.getvalue()
        check("(moved +192 x, -672 z)" in text, f"a stage that says nothing of itself is placed by the places its steps name: {text[:160]}")
        check("activity-points redstone 2188,70,-772;2182,70,-776" in text and "activity-points fluids 2194,70,-778" in text, "its levers and buttons from its steps; another role by --points")
        zs = sorted(json.loads(path.read_text())["pairs"][0]["z"] for path in (run / "stages").glob("*.json"))
        check(all(a[1] < b[0] for a, b in zip(zs, zs[1:])), f"no two stages of the pair overlap: {zs}")
        with quiet() as (out, _):
            mesh.main(base + ["--stage", "levers", "--pairs", "3", "--no-wait"])
        equal(len(json.loads((run / "stages" / "levers.json").read_text())["pairs"]), 4, "the record keeps every pair")
        before = len((run / "local" / "s0101" / "steps.txt").read_text().splitlines())
        with quiet() as (out, _):
            mesh.main(base + ["--stage", "levers", "--west", "s0101", "--east", "s0102", "--remove", "--no-wait"])
        removal = (run / "local" / "s0101" / "steps.txt").read_text().splitlines()[before:]
        equal(removal[:3], ["console fill 2176 70 -768 2191 80 -753 minecraft:air", "console kill @e[type=minecraft:item,x=2192,y=70,z=-760,distance=..24]",
                            "console forceload remove 2176 -768 2207 -753"], "--remove: the stage's own removal steps, at the place it was laid")
        check(removal[-1].startswith("note unstaged levers "), "and a note that says it is gone")
        equal(len(json.loads((run / "stages" / "levers.json").read_text())["pairs"]), 3, "a removed pair leaves the record")
        before = len((run / "local" / "s0101" / "steps.txt").read_text().splitlines())
        with quiet() as (out, _):
            mesh.main(base + ["--stage", "plain", "--west", "s0101", "--east", "s0102", "--remove", "--no-wait"])
        removal = (run / "local" / "s0101" / "steps.txt").read_text().splitlines()[before:]
        equal(removal[:-1], ["console forceload add 2176 -784 2207 -769", "console setblock 2182 70 -776 minecraft:air", "console fill 2189 70 -772 2191 70 -772 minecraft:air",
                             "console setblock 2188 70 -772 minecraft:air", "wait 3", "console forceload remove 2176 -784 2207 -769"],
              "a stage with no removal of its own: what is not floor is set to air, last built first, and the floor stays")
        check("not neighbours" in str(exits(mesh.main, base + ["--stage", "levers", "--west", "s0101", "--east", "s0103", "--dry-run"])), "two servers that share no line are refused")
        # A line that runs east-west: the stage turned, x and z changed places, its west side on the server to the north.
        equal(scenario.shift("console setblock 1995 70 -214 minecraft:repeater[facing=east,delay=4]", 704, -184, [], True),
              "console setblock -398 70 2699 minecraft:repeater[facing=south,delay=4]", "turned: the place, and the way the block faces")
        equal(scenario.shift("console setblock 1994 70 -215 minecraft:redstone_wall_torch[facing=north,lit=true]", 704, -184, [], True),
              "console setblock -399 70 2698 minecraft:redstone_wall_torch[facing=west,lit=true]", "north becomes west")
        equal(scenario.shift("console forceload add 1984 -224 2015 -209", 704, -184, [], True), "console forceload add -408 2688 -393 2719", "x z twice, turned")
        equal(scenario.shift("console kill @e[type=minecraft:item,x=2000,y=70,z=-216,distance=..24]", 704, -184, [], True),
              "console kill @e[type=minecraft:item,z=2704,y=70,x=-400,distance=..24]", "a selector's x and z trade names")
        equal(scenario.turn_words("minecraft:oak_log[axis=x] minecraft:redstone_wire[east=side,north=up] @e[dx=3,dz=1]"),
              "minecraft:oak_log[axis=z] minecraft:redstone_wire[south=side,west=up] @e[dz=3,dx=1]", "an axis, a wire's sides and a selector's box")
        listed = []
        scenario.shift("console setblock 1996 70 -214 minecraft:rail[shape=north_south]", 0, 0, listed, True)
        equal(len(listed), 1, "a block state this does not know how to turn is listed")
        before = len((run / "local" / "s0001" / "steps.txt").read_text().splitlines())
        with quiet() as (out, _):
            mesh.main(base + ["--stage", "levers", "--north", "s0001", "--south", "s0101", "--no-wait"])
        text = out.getvalue()
        # s0001|s0101: the line is at chunk -54, z -864 (-2864 from 2000); the column is x 2000..2191, its middle 2096; the box's middle is -216: +2304 in whole chunks, to x 2080..2095.
        north = (run / "local" / "s0001" / "steps.txt").read_text().splitlines()[before:]
        check("s0001|s0101: line at z -864, s0001 to the north (turned: moved -2864 across, +2304 along)" in text, f"a turned pair: {text[:200]}")
        equal(north[0], "console forceload add 2080 -880 2095 -849", "the forceload, moved and turned")
        equal(north[6], "console setblock 2082 70 -868 minecraft:lever[face=floor,facing=south,powered=false]", "the lever, four blocks north of the line, facing it")
        check("s0001|s0101: activity-points redstone 2082,70,-868;2084,70,-861" in text, f"the stage's own points, turned: {text}")
        entry = next(entry for entry in json.loads((run / "stages" / "levers.json").read_text())["pairs"] if entry["west"] == "s0001" and entry["east"] == "s0101")
        equal((entry["turned"], entry["lineZ"], entry["lineX"], entry["x"], entry["z"], entry["guard"][0], len(entry["guard"])), (True, -864, None, [2080, 2095], None, "2084,70,-876", 8),
              "the record: turned, the line's z, where along it, and guard points over its floor")
        check("to the north" in str(exits(mesh.main, base + ["--stage", "levers", "--north", "s0001", "--south", "s0201", "--dry-run"])), "two servers that share no east-west line are refused")
        # Every line of one server: the middle of this grid's second row has four.
        with quiet() as (out, _):
            mesh.main(base + ["--stage", "clock", "--around", "s0101", "--no-wait"])
        text = out.getvalue()
        laid = {(entry["west"], entry["east"]): entry for entry in json.loads((run / "stages" / "clock.json").read_text())["pairs"]}
        equal(sorted((pair, entry["turned"]) for pair, entry in laid.items() if "s0101" in pair),
              [(("s0001", "s0101"), True), (("s0100", "s0101"), False), (("s0101", "s0102"), False), (("s0101", "s0201"), True)], "--around: the stage on all four lines, two of them turned")
        check(laid[("s0001", "s0101")]["x"] != entry["x"], f"and beside the stage that pair already has, not on it: {laid[('s0001', 's0101')]['x']} and {entry['x']}")
        check("is not one" in str(exits(mesh.main, base + ["--stage", "clock", "--around", "out", "--dry-run"])), "--around the default server is refused")
        # With servers that play their step files, the stage is seen laid; a step that fails makes it an error.
        servers = [ScriptServer(run / "local" / name) for name in ("s0201", "s0202")]
        try:
            equal(exits(mesh.main, base + ["--stage", "clock", "--west", "s0201", "--east", "s0202", "--seconds", "10"]), None, "laid, and seen laid")
            (stages / "bad.west").write_text("boom 2000 70 -100\n")
            (stages / "bad.east").write_text("console setblock 2001 70 -100 minecraft:stone\n")
            equal(exits(mesh.main, base + ["--stage", "bad", "--west", "s0201", "--east", "s0202", "--seconds", "10"]), 1, "a stage step that failed is an error")
            # --check: the stage's own waits asked again; a ring that runs meets them, one that stands still does not.
            ring = "# stage: ring\n# box: 1984,60,-224 2015,80,-209\n# points:\nconsole setblock 1997 69 -216 minecraft:redstone_lamp\n"
            (stages / "ring.west").write_text(ring + "?state 1997 69 -216 minecraft:redstone_lamp[lit=true]\n?state 1997 69 -216 minecraft:redstone_lamp[lit=false]\nnote done\n")
            (stages / "ring.east").write_text(ring.replace("1997 69", "2000 69") + "?state 2000 69 -214 minecraft:redstone_lamp[lit=true]\nnote done\n")
            equal(exits(mesh.main, base + ["--stage", "ring", "--west", "s0201", "--east", "s0202", "--seconds", "10"]), None, "a ring laid")
            before = len(servers[0].played)
            with quiet() as (out, _):
                code = None
                try:
                    mesh.main(base + ["--stage", "ring", "--check", "--seconds", "10", "--check-seconds", "20"])
                except SystemExit as e:
                    code = e.code
            asked = servers[0].played[before:]
            equal((code, asked[0], asked[-2], [line.split()[0] for line in asked[1:-2]]), (None, "waitlimit 20", "waitlimit 120", ["?state", "?state"]),
                  "--check with no pair named: every pair of the record, only the stage's waits, each given --check-seconds")
            check("s0201|s0202 ring: runs" in out.getvalue() and "stage: ring runs on 1 of 1 pair(s)" in out.getvalue(), f"a ring that runs: {out.getvalue()}")
            equal(len(json.loads((run / "stages" / "ring.json").read_text())["pairs"]), 1, "a check leaves the record as it was")
            servers[1].miss = ("?never", "?state")
            with quiet() as (out, _):
                try:
                    mesh.main(base + ["--stage", "ring", "--west", "s0201", "--east", "s0202", "--check", "--seconds", "10"])
                except SystemExit as e:
                    code = e.code
            equal(code, 1, "a ring that stands still is an error")
            check("s0201|s0202 ring: STANDS STILL" in out.getvalue() and "not met after" in out.getvalue(), f"and is named: {out.getvalue()}")
            # A server on two pairs (the centre of a 3 x 3 is on four) plays both pairs' waits one after the other: a
            # wait of one pair that runs out is that pair's, not the other's.
            servers[1].miss = ("?never",)
            servers.append(ScriptServer(run / "local" / "s0200"))
            equal(exits(mesh.main, base + ["--stage", "ring", "--west", "s0200", "--east", "s0201", "--seconds", "10"]), None, "the ring on a second pair of the same server")
            its = next(entry for entry in json.loads((run / "stages" / "ring.json").read_text())["pairs"] if entry["west"] == "s0201")
            servers[0].miss = ("?never", f"?state {1997 + its['dx']} 69 {-216 + its['dz']} minecraft:redstone_lamp[lit=false]")
            with quiet() as (out, _):
                try:
                    mesh.main(base + ["--stage", "ring", "--check", "--seconds", "10"])
                except SystemExit as e:
                    code = e.code
            check("s0200|s0201 ring: runs" in out.getvalue() and "s0201|s0202 ring: STANDS STILL" in out.getvalue() and "runs on 1 of 2 pair(s)" in out.getvalue(),
                  f"a wait that ran out on a server of two pairs is counted for its own pair only: {out.getvalue()}")
            servers[0].miss = ("?never",)
            check("laid on none" in str(exits(mesh.main, base + ["--stage", "bad", "--check"])) or "no `?state` step" in str(exits(mesh.main, base + ["--stage", "bad", "--check"])),
                  "a stage with nothing to ask is refused")
            # --ground: the stage at the height the ground has where it is laid. Each of the pair's servers is asked for
            # nine columns of its own half; the middle answer of all is where a player stands, and the stage's air begins.
            equal(scenario.shift("console fill 1984 69 -224 1999 69 -209 minecraft:smooth_stone", 192, 32, [], False, 26), "console fill 2176 95 -192 2191 95 -177 minecraft:smooth_stone",
                  "a y shift moves every y of an x y z")
            equal(scenario.shift("console forceload add 1984 -224 2015 -209", 192, 32, [], False, 26), "console forceload add 2176 -192 2207 -177", "and leaves an x z alone")
            spots = mesh.ground_spots([2176, 60, -768, 2207, 80, -753], "west", 2192, False)
            equal((len(spots), spots[0], spots[-1], mesh.ground_spots([2176, 60, -768, 2207, 80, -753], "east", 2192, False)[0]), (9, (2178, -766), (2189, -755), (2194, -766)),
                  "nine columns over one side's half of the room")
            asked = mesh.ground_steps(spots[:2], "g1")
            equal((asked[0], asked[1], asked[2], asked[-3], asked[-1]),
                  ("console forceload add 2178 -766 2178 -761", "wait 3",
                   'console execute positioned 2178.5 0 -766.5 positioned over motion_blocking_no_leaves run summon minecraft:marker ~ ~ ~ {Tags:["g1"]}',
                   "console execute as @e[type=minecraft:marker,tag=g1] run data get entity @s Pos", "note ground g1"), "the steps that ask: a marker on top of each column, their places printed")
            said = ("[12:00:00] [Server thread/INFO]: Server script: console execute as @e[type=minecraft:marker,tag=g0] run data get entity @s Pos\n"
                    "[12:00:00] [Server thread/INFO]: System chat: Marker has the following entity data: [1.5d, 64.0d, 2.5d]\n"
                    "[12:00:01] [Server thread/INFO]: Server script: console execute as @e[type=minecraft:marker,tag=g1] run data get entity @s Pos\n"
                    "[12:00:01] [Server thread/INFO]: System chat: Marker has the following entity data: [2178.5d, 131.0d, -766.5d]\n"
                    "[12:00:01] [Server thread/INFO]: System chat: Marker has the following entity data: [2178.5d, 127.0d, -761.5d]\n"
                    "[12:00:01] [Server thread/INFO]: Server script: console kill @e[type=minecraft:marker,tag=g1]\n"
                    "[12:00:02] [Server thread/INFO]: System chat: Marker has the following entity data: [9.5d, 9.0d, 9.5d]\n")
            equal((mesh.ground_heights(said, "g1"), mesh.ground_heights(said, "g9")), ([131.0, 127.0], []), "the answers to that question only, up to the next step")
            servers.append(ScriptServer(run / "local" / "s0203"))
            servers[1].ground, servers[3].ground = 92.0, 96.0
            before = {name: len((run / "local" / name / "steps.txt").read_text().splitlines()) for name in ("s0202", "s0203")}
            code = None
            with quiet() as (out, _):
                try:
                    mesh.main(base + ["--stage", "ring", "--west", "s0202", "--east", "s0203", "--ground", "--watch", "--seconds", "20"])
                except SystemExit as e:
                    code = e.code
            text = out.getvalue()
            west = (run / "local" / "s0202" / "steps.txt").read_text().splitlines()[before["s0202"]:]
            east = (run / "local" / "s0203" / "steps.txt").read_text().splitlines()[before["s0203"]:]
            entry = next(entry for entry in json.loads((run / "stages" / "ring.json").read_text())["pairs"] if entry["west"] == "s0202")
            dz = entry["dz"]
            check(code is None and "at the ground's height: +26 y, its floor at y 95 (a player stands at 92 to 96 there, 18 columns asked)" in text, f"the ground asked and said: {code} {text}")
            check(f"console setblock 2381 95 {-216 + dz} minecraft:redstone_lamp" in west and f"?state 2381 95 {-216 + dz} minecraft:redstone_lamp[lit=true]" in west,
                  f"the stage's steps 26 blocks up: {west[-8:]}")
            equal((west[-2], east[-2], west[-1].split()[:3]), (f"watch ring.s0202-s0203.s0202 2381 95 {-216 + dz} 0", f"watch ring.s0202-s0203.s0203 2384 95 {-214 + dz} 0", ["note", "staged", "ring"]),
                  "--watch: each side's lamp told to the server that owns it, after its own steps, by a name that says the ring and the side")
            equal((entry["dy"], entry["ground"], entry["room"][1], entry["room"][4], entry["guard"][0].split(",")[1], [w["server"] for w in entry["watch"]]),
                  (26, {"level": 96, "least": 92, "most": 96, "asked": 18}, 86, 106, "96", ["s0202", "s0203"]), "the record: how far up, the ground, the room and what is watched")
            check("2 block(s) of 1 pair(s) are watched" in text, f"and the count is said: {text}")
            equal((mesh.open_sky_step([2176, 86, -768, 2207, 106, -753], "west", 2192, False, 131), mesh.open_sky_step([2176, 86, -768, 2207, 106, -753], "east", 2192, False, 131),
                   mesh.open_sky_step([2176, 86, -768, 2207, 106, -753], "west", 2192, False, 106), mesh.open_sky_step([2080, 86, -880, 2095, 106, -849], "east", -864, True, 120)),
                  ("console fill 2176 107 -768 2191 131 -753 minecraft:air", "console fill 2192 107 -768 2207 131 -753 minecraft:air", None, "console fill 2080 107 -864 2095 120 -849 minecraft:air"),
                  "ground higher than the stage's room is cleared from over each side's half; nothing when none is higher")
            check(not any("minecraft:air" in line and " 107 " in line for line in west), "here the ground was no higher than the room, and nothing more is filled")
            at = len(servers[1].played)
            with quiet() as (out, _):
                mesh.main(base + ["--stage", "ring", "--west", "s0202", "--east", "s0203", "--check", "--seconds", "20"])
            check(f"?state 2381 95 {-216 + dz} minecraft:redstone_lamp[lit=true]" in servers[1].played[at:], "a check asks the stage where its record says it stands")
            check("--ground is for laying" in str(exits(mesh.main, base + ["--stage", "ring", "--check", "--ground"])), "--ground with --check is refused")
            # --watch-only: nothing laid; every pair of the record is told again what to watch (a server that started again forgot).
            at = len(servers[0].played)
            code = None
            with quiet() as (out, _):
                try:
                    mesh.main(base + ["--stage", "ring", "--watch-only", "--seconds", "20"])
                except SystemExit as e:
                    code = e.code
            told = [line for line in servers[0].played[at:] if line.startswith("watch ")]
            record = json.loads((run / "stages" / "ring.json").read_text())
            check(code is None and "block(s) of 3 pair(s) of ring are watched" in out.getvalue() and sorted(line.split()[1] for line in told) == ["ring.s0200-s0201.s0201", "ring.s0201-s0202.s0201"],
                  f"--watch-only: {code} {out.getvalue()} {told}")
            check(all(entry.get("watch") for entry in record["pairs"]) and all("room" in entry or entry["west"] != "s0202" for entry in record["pairs"]) and len(record["pairs"]) == 3,
                  "and the record gains what is watched and keeps the rest")
            servers[1].ground = None
            check("has no height" in str(exits(mesh.main, base + ["--stage", "clock", "--west", "s0202", "--east", "s0203", "--ground", "--seconds", "20"])),
                  "a server whose console does not answer is said, and nothing is laid")
        finally:
            for server in servers:
                server.close()


# ----- scenario.py -----

def scenario_files(tmp, west, east, name="t"):
    tests = Path(tmp) / "tests"
    tests.mkdir(exist_ok=True)
    (tests / f"{name}.west").write_text(west)
    (tests / f"{name}.east").write_text(east)
    return tests


def play(run, tests, *more, name="t"):
    with quiet() as (out, _):
        code = scenario.main(["--run", str(run), "--tests", str(tests), "--scenario", name, "--west", "s0000", "--east", "s0001", "--no-home", "--timeout", "20", *more])
    return code, json.loads(out.getvalue().strip().splitlines()[-1])


def test_scenario_units():
    equal(scenario.classify("[x] Server script: ?arrived Tester1 not met after 60 s"), ("miss", "[x] Server script: ?arrived Tester1 not met after 60 s"), "a wait that ran out")
    equal(scenario.classify("[x] Server script: tp Tester1 0 0 failed")[0], "failed", "a step that failed")
    equal(scenario.classify("[x] Server script: unknown step frobnicate 1")[0], "failed", "a step the server does not know")
    equal(scenario.classify("[x] Server script: console forceload add 1 2 3 4: its chunks not loaded after 60 s")[0], "failed", "a forceload that did not load")
    equal(scenario.classify("[x] Server script: console say failed to see"), None, "a step that only speaks of failing")
    check(scenario.logged_in("Tester1").search("[12:00:01] [Server thread/INFO]: Tester1[/127.0.0.1:62480] logged in with entity id 4865 at (2.5, 94.0, -4.5)"), "the game's login line")
    check(not scenario.logged_in("Tester1").search("[12:00:01] [Server thread/INFO]: Tester11[/127.0.0.1:62480] logged in with entity id 1 at (0, 0, 0)"), "another player's login is not this one's")
    steps = {"west": ["console forceload add 1 2 3 4", "note client 25599", "?on Tester1", "tp Tester1 2012 0", "note done"], "east": ["?arrived Tester1", "note done"]}
    now, held, waiting = scenario.hold_from_client(steps, "Tester1")
    equal((now, held, waiting), ({"west": steps["west"][:2], "east": []}, {"west": steps["west"][2:], "east": steps["east"]}, {"Tester1"}), "held from the first note client on, on both sides")
    equal(scenario.hold_from_client({"west": ["note client 25600 Sd2 vanilla"], "east": ["a"]}, "Tester1")[2], {"Sd2"}, "the client's player, when the note names one")
    equal(scenario.hold_from_client({"west": ["a"], "east": ["b"]}, "Tester1")[1], {"west": [], "east": []}, "nothing is held without a client")
    seen = {
        "west": ["?on Tester1", "?on Tester2", "?arrived Tester2"],
        "east": ["?on Tester2", "tp Tester2 2200 -30"],
    }
    equal(scenario.start_side(seen, "Tester2"), "east", "a walker who is arrived on only west starts on east")
    back = {
        "west": ["?on Tester2", "tp Tester2 1800 -30"],
        "east": ["?on Tester1", "?on Tester2", "?arrived Tester2"],
    }
    equal(scenario.start_side(back, "Tester2"), "west", "a walker who is arrived on only east starts on west")
    equal(scenario.start_side({"west": ["?on Tester1"], "east": ["note done"]}, "Tester1"), "west", "a player who is on only one side starts there")
    equal(scenario.seat_line(["tp Tester2 2100 -30"], "Tester2", "east", False), "relocate Tester2 2100 80 -30", "a walker logs in at the far stand on their side")
    equal(scenario.seat_line(["tp Tester2 2012 -30"], "Tester2", "east", False), "relocate Tester2 2100 80 -30", "a stand inside the platform is not the login spot")
    equal(scenario.seat_line(["tp Tester2 1990 -30"], "Tester2", "east", False), "relocate Tester2 2100 80 -30", "a teleport onto the other side is not where they start")
    equal(scenario.seat_line(["tp Tester1 1992 -30", "tp Tester1 0 0"], "Tester1", "west", True), "relocate Tester1 1990 80 -30", "the cleanup teleport to 0 0 is not the login spot")
    equal(scenario.seat_line(["?on Tester1"], "Tester1", "west", True), "relocate Tester1 1990 80 -30", "a west viewer stands near the line")
    equal(scenario.seat_line(["?on Tester1"], "Tester1", "east", True), "relocate Tester1 2016 80 -30", "an east viewer stands where the far west stand is an avatar")
    # --pair holds both sides from the note until that client has logged in, including a side that never names them.
    west_rest = ["seenmark", "note client 25599", "?sees SeamWest SeamEast avatar"]
    check(not scenario.pair_step_blocked("waitlimit 90", west_rest, ["SeamWest"], set(), None, set(), "SeamWest"), "setup before the note still goes out")
    check(not scenario.pair_step_blocked("note client 25599", ["?on SeamWest"], ["SeamWest"], set(), None, set(), "SeamWest"), "the note itself starts the client")
    check(scenario.pair_step_blocked("?sees SeamWest SeamEast avatar", [], ["SeamWest"], set(), "SeamWest", {"SeamWest"}, "SeamWest"), "steps after the note wait for the login")
    check(scenario.pair_step_blocked("client SeamEast 25565", ["tp SeamEast 2200 -30"], ["SeamWest"], set(), "SeamWest", {"SeamWest"}, "SeamWest"), "the other side waits even though it never names the viewer")
    check(not scenario.pair_step_blocked("tp SeamEast 2200 -30", [], ["SeamWest"], {"SeamWest"}, None, {"SeamWest"}, "SeamWest"), "once that client has logged in the other side is free")
    check(scenario.pair_step_blocked("note await line", ["tp SeamEast 2012 -30"], ["SeamWest"], {"SeamWest"}, None, {"SeamWest"}, "SeamWest"), "the line teleport stays unsent until the viewer marks the far phase")
    check(not scenario.pair_step_blocked("note await line", ["tp SeamEast 2012 -30"], ["SeamWest"], {"SeamWest"}, None, {"SeamWest"}, "SeamWest", {"line"}), "once that phase is logged the await is free")
    check(not scenario.pair_step_blocked("tp SeamEast 2100 -30", ["wait 20", "note await line"], ["SeamWest"], {"SeamWest"}, None, {"SeamWest"}, "SeamWest"), "the far stand is sent before the await")
    check(scenario.pair_step_blocked("note await line", [], ["SeamWest"], set(), "SeamWest", {"SeamWest"}, "SeamWest", {"line"}), "a login that is still open holds the await too")
    equal(scenario.await_phase("note await line"), "line", "the phase an await names")
    equal(scenario.await_phase("note phase line"), None, "a phase note is the viewer's mark, not an await")


def _seen_pair():
    """seen's two sides, plus coordinates a nudge would have moved, as the files name them."""
    return {
        "west": [
            "waitlimit 90", "seenmark", "note client 25599", "?on Tester1",
            "?sees Tester1 Tester2 avatar", "?!sees Tester1 Tester2 mirror",
            "seenmark", "note phase line", "?sees 1", "?sees Tester1 Tester2 mirror",
            "?!sees Tester1 Tester2 avatar", "?sameid Tester1 Tester2", "?ghosted Tester1 Tester2",
            "seenmark", "note phase cross", "?on Tester2", "?arrived Tester2",
            "?sees Tester1 Tester2 real", "?!sees Tester1 Tester2 mirror",
            "?adopted Tester1 Tester2", "?!doubled 1", "?!putback Tester1 1", "?!snapped Tester1 1",
            "console fill 2008 70 -30 2011 80 -30 minecraft:air",
            "console setblock 2009 80 -30 minecraft:stone",
            "?state 2010 64 -30 minecraft:stone",
            "note done",
        ],
        "east": [
            "waitlimit 90", "?on Tester2", "tp Tester2 2100 -30", "wait 20", "note await line",
            "tp Tester2 2012 -30", "wait 20", "note await cross", "tp Tester2 1990 -30",
            "?gone Tester2", "note done",
        ],
    }


def _return_pair():
    """seen-return swaps the sides: west walks, east watches, and its note client says 25600."""
    return {
        "west": [
            "waitlimit 90", "?on Tester2", "tp Tester2 1900 -30", "wait 20", "note await line",
            "tp Tester2 1988 -30", "wait 20", "note await cross", "tp Tester2 2012 -30",
            "?gone Tester2",
            "console setblock 2009 80 -30 minecraft:stone",
            "note done",
        ],
        "east": [
            "waitlimit 90", "seenmark", "note client 25600", "?on Tester1",
            "?sees Tester1 Tester2 avatar", "seenmark", "note phase line",
            "?ghosted Tester1 Tester2", "seenmark", "note phase cross",
            "?on Tester2", "?arrived Tester2", "note done",
        ],
    }


def _prepare(steps, names, ports=None):
    """What a pair run does to the step files: --names first, then the headless walker."""
    prepared = scenario.apply_names(steps, names)
    scenario.insert_headless_walkers(prepared, ports or {"west": 25565, "east": 25565}, scenario.lead_player(names))
    return prepared


def test_headless_walker_insertion():
    """A walker with no window is started by `client <rewritten name> <port>` before ?on.

    Removing that insertion fails this test. Tester1=A,Tester2=B used to insert nobody,
    because the old scan only matched Tester or Seam. The viewer's note client port stays,
    and a coordinate in the old nudge band stays.
    """
    ports = {"west": 25565, "east": 25565}
    seen = _prepare(_seen_pair(), "Tester1=SeamWest1126,Tester2=SeamEast1126", ports)
    equal(seen["east"][:2], ["relocate SeamEast1126 2100 80 -30", "client SeamEast1126 25565"],
          "seen's walker is the rewritten east name, on the port that host accepts, ahead of ?on")
    check(seen["east"].index("client SeamEast1126 25565") < seen["east"].index("?on SeamEast1126"),
          "the headless client is played before ?on")
    check(not any(line.startswith("client ") for line in seen["west"]),
          "the viewer, who has note client, does not also get a headless client")
    check("note client 25599" in seen["west"] and "note client 25565" not in seen["west"],
          "note client 25599 is not rewritten to the listen port")
    check("console setblock 2009 80 -30 minecraft:stone" in seen["west"]
          and "console fill 2008 70 -30 2011 80 -30 minecraft:air" in seen["west"]
          and "?state 2010 64 -30 minecraft:stone" in seen["west"]
          and "tp SeamEast1126 2012 -30" in seen["east"],
          "coordinates in the old nudge band are not moved")
    # The case that used to insert nobody: neither name matches Tester or Seam.
    plain = _prepare(_seen_pair(), "Tester1=A,Tester2=B", ports)
    equal(plain["east"][1], "client B 25565", "Tester2=B still starts a headless client for B")
    check(plain["east"].index("client B 25565") < plain["east"].index("?on B"), "B's client is ahead of ?on B")
    check(not any(line.startswith("client ") for line in plain["west"]), "A, the viewer, gets no headless client")
    check("note client 25599" in plain["west"], "A's note client port is still 25599")
    walker = _prepare(_seen_pair(), "Tester1=ViewerA,Tester2=WalkerB", ports)
    equal(walker["east"][1], "client WalkerB 25565", "WalkerB, which matches neither Tester nor Seam, is still started")
    back = _prepare(_return_pair(), "Tester1=SeamEast1126,Tester2=SeamWest1126", ports)
    equal(back["west"][:2], ["relocate SeamWest1126 1900 80 -30", "client SeamWest1126 25565"],
          "seen-return's walker is the rewritten west name")
    check(not any(line.startswith("client ") for line in back["east"]), "the east viewer gets no second client")
    check("note client 25600" in back["east"] and "note client 25565" not in back["east"],
          "note client 25600 is not rewritten")
    check("console setblock 2009 80 -30 minecraft:stone" in back["west"], "seen-return does not nudge 2009")
    source = Path(scenario.__file__).read_text()
    check(source.index("steps = apply_names(steps, args.names)") < source.index('insert_headless_walkers(steps, {side:'),
          "the runner rewrites --names before it chooses who gets a headless client")
    check("nudge_cross_x" not in source, "the coordinate nudge stays removed")


def test_isolate():
    with tempfile.TemporaryDirectory() as tmp:
        run, grid = local_mesh(tmp)
        reach = scenario.Reach(run, grid)
        west, east = grid["servers"][1], grid["servers"][2]
        # An earlier run left steps the server has not read yet, and no newline at the end.
        (run / "local" / "s0000" / "steps.txt").write_text("console worldborder set 100\n?arrived Tester1\ntp Tester1 2012 0")
        servers = [ScriptServer(run / "local" / "s0000", from_top=True, delay=0.5), ScriptServer(run / "local" / "s0001")]
        try:
            equal(scenario.isolate_steps(reach, [west, east], seconds=5), None, "both are cleared")
            equal((run / "local" / "s0000" / "steps.txt").read_text(), "\n" * 4, "the file is as many empty lines as it had: the count the server remembers")
            equal((servers[0].count, servers[0].played), (4, []), "which is the server's count, and it played none of the earlier run's steps")
            check("Server script: aborted, 3 steps dropped" in (run / "local" / "s0000" / "server.log").read_text(), "they were dropped by the abort")
            equal((run / "local" / "s0001" / "steps.txt").read_text(), "\n\n", "an empty file too")
            reach.append(west, "console say after\n")
            time.sleep(0.3)
            equal(servers[0].played, ["console say after"], "what is added afterwards is read")
            # A server that starts again reads the file from the top: only empty lines, and what came after.
            again = ScriptServer(run / "local" / "s0000", from_top=True)
            time.sleep(0.3)
            equal(again.played, ["console say after"], "a restart replays nothing of the earlier run")
            again.close()
        finally:
            for server in servers:
                server.close()
        check("did not answer `abort`" in scenario.isolate_steps(reach, [west], seconds=1), "a server that does not read its step file is said so")


def test_remote_commands():
    """The commands a remote mesh is sent over Tailscale SSH, run here by bash instead of there. On Linux only: they
    are written for the servers' Ubuntu (stat -c, wc, yes, head, tail, grep)."""
    if not sys.platform.startswith("linux"):
        print("     (the far side's commands are not run off Linux)")
        return
    with tempfile.TemporaryDirectory() as tmp:
        def here(server, command, timeout=60, input=None, binary=False):
            result = subprocess.run(["bash", "-c", command], capture_output=True, timeout=timeout, input=input.encode() if isinstance(input, str) else input)
            if result.returncode != 0:
                raise RuntimeError(f"{server['id']}: {result.stderr.decode(errors='replace')[-300:]}")
            return result.stdout if binary else result.stdout.decode(errors="replace")

        kept = scenario.REMOTE_DIR, scenario.ssh
        scenario.REMOTE_DIR, scenario.ssh = tmp, here
        try:
            server = {"id": "far", "ssh": "not-used"}
            Path(tmp, "steps.txt").write_text("console say old one\n?arrived Tester1")
            Path(tmp, "server.log").write_bytes(b"[12:00:00] an earlier line\n\xff\xfe not utf-8\n")
            reach = scenario.Reach(tmp, {"local": False})
            size = reach.log_size(server)
            equal(size, Path(tmp, "server.log").stat().st_size, "the log's size")
            played = ScriptServer(tmp, from_top=True, delay=0.5)
            try:
                equal(scenario.isolate_steps(reach, [server], seconds=10), None, "cleared over the far side's commands")
                equal(Path(tmp, "steps.txt").read_text(), "\n" * 3, "as many empty lines as it had")
                equal(played.played, [], "and nothing of the earlier run played")
                reach.append(server, "console say now\nnote done\n")
                equal(reach.step_lines(server), 5, "lines counted there")
                check("note done" in (scenario.follow(reach, server, size, "note done|not met after", 10) or ""), "a line found past an offset")
                data = reach.log_from(server, size)
                check(isinstance(data, bytes) and b"Server script: console say now" in data and b"an earlier line" not in data, "the log from an offset, as bytes")
                equal(reach.log_from(server, 0, 10), b"[12:00:00]", "and no more of it than asked")
                Path(tmp, "steps.txt").write_text("a\nb\n")
                equal(reach.blank_steps(server, 3), False, "a file that changed is not blanked")
                equal(Path(tmp, "steps.txt").read_text(), "a\nb\n", "and is left as it was")
            finally:
                played.close()
        finally:
            scenario.REMOTE_DIR, scenario.ssh = kept
    # `watch`'s reading of a remote server's log: from where the reading before ended, to the size it had then.
    with tempfile.TemporaryDirectory() as tmp:
        def here(server, command, timeout=120, input=None):
            result = subprocess.run(["bash", "-c", command], capture_output=True, encoding="utf-8", errors="replace", timeout=timeout, input=input)
            if result.returncode != 0:
                raise RuntimeError(f"{server['id']}: {result.stderr[-300:]}")
            return result.stdout

        kept = mesh.REMOTE_DIR, mesh.ssh
        mesh.REMOTE_DIR, mesh.ssh = tmp, here
        try:
            log = Path(tmp, "server.log")
            said = "[10:49:07] [Server thread/INFO]: Crowded Kingdoms server: saves the world 185 s into every 300 s of the clock, apart from the cluster's other servers"
            log.write_bytes(b"\xff not utf-8\n" + ("\n".join([said] + ["filler"] * 9000 + [meter(tps=19.0, feat=feat(seamWaits=1000)), meter(tps=20.0, players=7, feat=feat(seamWaits=5))]) + "\n").encode())
            sampler = mesh.Sampler(tmp, {"local": False, "servers": [{"id": "far", "ssh": "not-used"}]})
            row = sampler.rows()[0]
            equal((row["tps"], row["players"], row["interval"]["lines"], row["interval"]["groups"]["feat2"]["seamWaits"], sampler.at["far"]),
                  (20.0, 7, 1, 5, log.stat().st_size), "the first reading: the log's end, its last line counted, and where it ended kept")
            check(re.fullmatch(r"\d+\.\d+", row["load"]), f"the machine's load: {row['load']!r}")
            equal(sampler.slots["far"], (185, 300), "the second it saves in, from the line it wrote as it started, far above the end that was read")
            with open(log, "a") as file:
                file.write("\n".join([meter(tps=18.0, p95=70, feat=feat(seamWaits=7)), "Can't keep up! Is the server overloaded?", meter(tps=20.0, feat=feat(seamWaits=3))]) + "\n")
            row = sampler.rows()[0]
            equal((row["interval"]["lines"], row["interval"]["tpsMin"], row["interval"]["groups"]["feat2"]["seamWaits"], row["behind"]), (2, 18.0, 10, 1),
                  "the next reading: only what was written since, every line of it")
            equal(sampler.rows()[0]["interval"]["lines"], 0, "nothing new, nothing read twice")
            log.write_text(meter(tps=20.0, players=1) + "\n")
            row = sampler.rows()[0]
            equal((row["players"], row["interval"]["lines"]), (1, 1), "a log shorter than where the last reading ended has started again")
            log.unlink()
            equal(sampler.rows()[0]["interval"]["lines"], 0, "a log that is not there reads as nothing, not as an error")
        finally:
            mesh.REMOTE_DIR, mesh.ssh = kept


def scripted_pair(tmp, west_steps="", delay=0.0):
    """A local mesh of two servers that play their step files; west's file may hold what an earlier run left."""
    run, grid = local_mesh(tmp)
    (run / "local" / "s0000" / "steps.txt").write_text(west_steps)
    servers = [ScriptServer(run / "local" / "s0000", from_top=True, delay=delay), ScriptServer(run / "local" / "s0001")]
    return run, servers


def test_scenario_runs():
    plain = ("console say west\nnote done\n", "console say east\nnote done\n")
    # An earlier run left a wait the server has not read yet. Cleared first, it cannot fire in this run.
    with tempfile.TemporaryDirectory() as tmp:
        run, servers = scripted_pair(tmp, "?never an old wait\n", delay=0.6)
        try:
            code, record = play(run, scenario_files(tmp, *plain))
            equal((code, record["result"], record["isolated"]), (0, "pass", True), f"an earlier run's unread wait does not fire: {record}")
            equal((servers[0].played[:1], [line for line in servers[1].played if not line.startswith("note")]), (["console say west"], ["console say east"]), "only this run's steps played")
        finally:
            for server in servers:
                server.close()
    # Left as it is (--no-isolate), the same wait is this run's miss: what the flaw was.
    with tempfile.TemporaryDirectory() as tmp:
        run, servers = scripted_pair(tmp, "?never an old wait\n", delay=0.6)
        try:
            code, record = play(run, scenario_files(tmp, *plain), "--no-isolate")
            equal((code, record["result"], record["isolated"]), (1, "fail", False), "without isolation it does")
            check("?never an old wait not met after" in record["misses"][0], "and the miss is the old wait")
        finally:
            for server in servers:
                server.close()
    with tempfile.TemporaryDirectory() as tmp:
        run, servers = scripted_pair(tmp)
        try:
            tests = scenario_files(tmp, "boom the step\nconsole say west\nnote done\n", "bogus step\nnote done\n")
            code, record = play(run, tests)
            equal((code, record["result"], record["stepsThatFailed"], record["strict"]), (0, "pass", 2, False), "without --strict a failed step is a note, as before")
            code, record = play(run, tests, "--strict")
            equal((code, record["result"], record["stepsThatFailed"]), (1, "fail", 2), "with --strict it is a fail and exit 1")
            check(any("boom the step failed" in line for line in record["failedSteps"]) and any("unknown step bogus" in line for line in record["failedSteps"]), "and the result names the steps")
            equal(json.loads((run / "scenarios" / "t" / "result.json").read_text())["result"], "fail", "result.json says the same")

            code, record = play(run, scenario_files(tmp, "?never met\nnote done\n", "note done\n"))
            equal((code, record["result"]), (1, "fail"), "a wait that ran out is a fail either way")

            # A scenario that starts a game client: the steps after the note wait for the player's login.
            client = Path(tmp) / "client.sh"
            client.write_text("#!/bin/sh\nsleep 1.5\necho \"[12:00:02] [Server thread/INFO]: $1[/127.0.0.1:5] logged in with entity id 7 at (0.0, 70.0, 0.0)\" >> \"$CK_TEST_LOG\"\nsleep 30\n")
            client.chmod(0o755)
            os.environ["CK_TEST_LOG"] = str(run / "local" / "s0000" / "server.log")
            tests = scenario_files(tmp, "console say before\nnote client 25599\nconsole say after-login\nnote done\n", "console say east-after-login\nnote done\n")
            mark = len((run / "local" / "s0000" / "server.log").read_text())
            code, record = play(run, tests, "--client-script", str(client), "--strict")
            equal((code, record["result"], record["heldFor"]), (0, "pass", ["Tester1"]), f"held and released: {record}")
            log = (run / "local" / "s0000" / "server.log").read_text()[mark:]
            check(log.index("note client 25599") < log.index("logged in with entity id") < log.index("console say after-login"), "west's later steps were sent after the login")
            check("console say east-after-login" in (run / "local" / "s0001" / "server.log").read_text(), "and east's, which has no client of its own")
            mark = len((run / "local" / "s0001" / "server.log").read_text())
            code, record = play(run, tests, "--client-script", "/usr/bin/true", "--client-seconds", "2")
            equal((code, record["result"]), (1, "fail"), "a client that never logs in is a fail")
            check("did not log in within 2 s" in record["misses"][0], "and says so")
            check("east-after-login" not in (run / "local" / "s0001" / "server.log").read_text()[mark:], "and the held steps were never sent")
            code, record = play(run, tests)
            equal((code, record["result"]), (2, "refused"), "a scenario with a client and no --client-script is refused, as before")
        finally:
            for server in servers:
                server.close()


def write_steps(tmp, steps, name):
    """Scenario files named the way scenario.py reads them: <name>.<side>."""
    tests = Path(tmp) / "tests"
    tests.mkdir(exist_ok=True)
    for side, lines in steps.items():
        (tests / f"{name}.{side}").write_text("\n".join(lines) + "\n")
    return tests


def play_main(argv):
    """scenario.main, and the one JSON line it prints. stderr is kept for the failure."""
    with quiet() as (out, err):
        code = scenario.main(argv)
    text = out.getvalue().strip().splitlines()
    if not text:
        raise AssertionError(f"scenario.py printed nothing (exit {code}): {err.getvalue()[-800:]}")
    return code, json.loads(text[-1])


def login_client(path):
    """A stand-in for the game client: it writes the login line the runner holds for, and opens no window."""
    path.write_text("#!/bin/sh\nsleep 1.5\n"
                    "echo \"[12:00:02] [Server thread/INFO]: $1[/127.0.0.1:5] logged in with entity id 7 at (0.0, 70.0, 0.0)\" >> \"$CK_TEST_LOG\"\n"
                    "sleep 30\n")
    path.chmod(0o755)
    return path


def test_pair_crossing_plays():
    """The 1-pair scenario, through --pair, with the server logs faked. Not a live Minecraft crossing.

    Tester1=A,Tester2=B still inserts client B on the port the host accepts. The note client port stays
    25599. ?ghosted is still played, and a coordinate in the old nudge band is not moved.
    A clear that cannot reach the pair stops the run. --no-isolate leaves an earlier run's steps in place.
    """
    seen = _seen_pair()
    check("?ghosted Tester1 Tester2" in seen["west"], "the pair scenario still checks ?ghosted")
    check("note await line" in seen["east"] and "wait 20" in seen["east"] and "note await cross" in seen["east"],
          "the pair scenario still waits at the line and at the cross")
    check("console setblock 2009 80 -30 minecraft:stone" in seen["west"], "the pair scenario still names 2009")
    equal(exits(scenario.main, ["--run", "unused", "--tests", "unused", "--scenario", "t", "--west", "a", "--east", "b",
                                "--south", "c", "--north", "d"]), 2, "four servers without --crossing are refused")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        west, east = tmp / "west", tmp / "east"
        log_path, steps_path = "/opt/mc-pair-self-test/logs/latest.log", "/opt/mc-pair-self-test/steps.txt"
        remote_dir = "/opt/mc-pair-self-test"
        (tmp / "pair.json").write_text(json.dumps({
            "dir": remote_dir, "log": log_path, "steps": steps_path,
            "servers": [
                {"id": "west-1", "ssh": "west-1", "host": "127.0.0.1", "port": 25565},
                {"id": "east-1", "ssh": "east-1", "host": "127.0.0.1", "port": 25565},
            ],
        }))
        folders = {"west-1": west, "east-1": east}
        servers = [ScriptServer(west, delay=0.05), ScriptServer(east, delay=0.05)]

        def local_ssh(server, command, timeout=60, input=None, binary=False):
            folder = folders[server["id"]]
            command = command.replace(log_path, str(folder / "server.log")).replace(steps_path, str(folder / "steps.txt"))
            # isolate_steps blanks with `cd <dir>` and the step file's own name, so the full steps path
            # is not in that command. Map the pair directory after the full paths, or the clear fails closed.
            command = command.replace(remote_dir, str(folder))
            if command.startswith("stat "):
                path = Path(command.split()[-1])
                size = path.stat().st_size if path.exists() else 0
                text = f"{size}\n"
                return text.encode() if binary else text
            result = subprocess.run(["bash", "-c", command], capture_output=True, timeout=timeout,
                                    input=input.encode() if isinstance(input, str) else input)
            if result.returncode != 0:
                said = (result.stderr.strip()[-300:] or result.stdout.strip()[-300:]).decode(errors="replace")
                raise RuntimeError(f"{server['id']}: {said}")
            return result.stdout if binary else result.stdout.decode(errors="replace")

        kept = scenario.PAIR, scenario.REMOTE_DIR, scenario.REMOTE_LOG, scenario.REMOTE_STEPS, scenario.ssh
        previous = os.environ.get("CK_TEST_LOG")
        os.environ["CK_TEST_LOG"] = str(west / "server.log")
        scenario.ssh = local_ssh
        try:
            code, record = play_main([
                "--pair", str(tmp / "pair.json"), "--tests", str(write_steps(tmp, seen, "seen")), "--scenario", "seen",
                "--west", "west-1", "--east", "east-1", "--names", "Tester1=A,Tester2=B", "--no-home",
                "--client-script", str(login_client(tmp / "client.sh")), "--timeout", "60", "--out", str(tmp / "out"),
            ])
            equal((code, record["result"], record["layout"]), (0, "pass", "1-pair"), f"1-pair crossing: {record}")
            equal(sorted(record["phases"]), ["cross", "line"], "the pair opened the line phase and the cross phase")
            played_w, played_e = servers[0].played, servers[1].played
            check(played_e.index("relocate B 2100 80 -30") < played_e.index("client B 25565") < played_e.index("?on B"),
                  "B, who matches neither Tester nor Seam, was inserted on the host port ahead of ?on")
            check(not any(line.startswith("client ") for line in played_w), "A, the viewer, gets no headless client")
            check("note client 25599" in played_w and not any(line.startswith("note client 25565") for line in played_w),
                  "note client 25599 was not rewritten to the listen port")
            check("?ghosted A B" in played_w, "the pair played ?ghosted")
            check("console setblock 2009 80 -30 minecraft:stone" in played_w and "tp B 2012 -30" in played_e and "tp B 1990 -30" in played_e,
                  "coordinates in the old nudge band were played as written")
            check("note await line" not in played_e and "note await cross" not in played_e,
                  "the awaits stay with the runner; the server is not sent them")
        finally:
            scenario.PAIR, scenario.REMOTE_DIR, scenario.REMOTE_LOG, scenario.REMOTE_STEPS, scenario.ssh = kept
            if previous is None:
                os.environ.pop("CK_TEST_LOG", None)
            else:
                os.environ["CK_TEST_LOG"] = previous
            for server in servers:
                server.close()

    # An SSH error while clearing is a failed clear: the run stops, and the scenario is not played.
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "pair.json").write_text(json.dumps({
            "dir": "/opt/mc-pair-self-test", "log": "/opt/mc-pair-self-test/logs/latest.log",
            "steps": "/opt/mc-pair-self-test/steps.txt",
            "servers": [
                {"id": "west-1", "ssh": "west-1", "host": "127.0.0.1", "port": 25565},
                {"id": "east-1", "ssh": "east-1", "host": "127.0.0.1", "port": 25565},
            ],
        }))
        plain = {"west": ["console say west", "note done"], "east": ["console say east", "note done"]}

        def broken_ssh(server, command, timeout=60, input=None, binary=False):
            raise RuntimeError("connection closed")

        kept_ssh = scenario.ssh
        scenario.ssh = broken_ssh
        try:
            code, record = play_main([
                "--pair", str(tmp / "pair.json"), "--tests", str(write_steps(tmp, plain, "plain")), "--scenario", "plain",
                "--west", "west-1", "--east", "east-1", "--no-home", "--timeout", "15", "--out", str(tmp / "out"),
            ])
            equal((code, record["result"]), (2, "not run"), f"a failed clear stops the pair: {record}")
            check("connection closed" in record["why"], "and the clear's error is the reason")
        finally:
            scenario.ssh = kept_ssh

    # --no-isolate turns the pair clear off, so a step an earlier run left is this run's miss.
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        west, east = tmp / "west", tmp / "east"
        log_path, steps_path = "/opt/mc-pair-self-test/logs/latest.log", "/opt/mc-pair-self-test/steps.txt"
        remote_dir = "/opt/mc-pair-self-test"
        (tmp / "pair.json").write_text(json.dumps({
            "dir": remote_dir, "log": log_path, "steps": steps_path,
            "servers": [
                {"id": "west-1", "ssh": "west-1", "host": "127.0.0.1", "port": 25565},
                {"id": "east-1", "ssh": "east-1", "host": "127.0.0.1", "port": 25565},
            ],
        }))
        for folder in (west, east):
            folder.mkdir()
            (folder / "steps.txt").write_text("?never an old wait\n")
            (folder / "server.log").touch()
        folders = {"west-1": west, "east-1": east}
        servers = [ScriptServer(folder, from_top=True, delay=0.6) for folder in (west, east)]

        def local_ssh(server, command, timeout=60, input=None, binary=False):
            folder = folders[server["id"]]
            command = command.replace(log_path, str(folder / "server.log")).replace(steps_path, str(folder / "steps.txt"))
            command = command.replace(remote_dir, str(folder))
            if command.startswith("stat "):
                path = Path(command.split()[-1])
                size = path.stat().st_size if path.exists() else 0
                text = f"{size}\n"
                return text.encode() if binary else text
            result = subprocess.run(["bash", "-c", command], capture_output=True, timeout=timeout,
                                    input=input.encode() if isinstance(input, str) else input)
            if result.returncode != 0:
                said = (result.stderr.strip()[-300:] or result.stdout.strip()[-300:]).decode(errors="replace")
                raise RuntimeError(f"{server['id']}: {said}")
            return result.stdout if binary else result.stdout.decode(errors="replace")

        kept_ssh = scenario.ssh
        scenario.ssh = local_ssh
        try:
            code, record = play_main([
                "--pair", str(tmp / "pair.json"), "--tests", str(write_steps(tmp, plain, "left")), "--scenario", "left",
                "--west", "west-1", "--east", "east-1", "--no-home", "--no-isolate", "--timeout", "20",
                "--out", str(tmp / "out"),
            ])
            equal((code, record["result"], record["isolated"]), (1, "fail", False), f"without isolation the old wait fires: {record}")
            check(any("?never an old wait" in miss for miss in record["misses"]), "and the miss is the old wait")
            check("?never an old wait" in (west / "steps.txt").read_text(), "the pair's step file was not cleared")
        finally:
            scenario.ssh = kept_ssh
            for server in servers:
                server.close()


def test_two_server_crossing():
    """A two-server mesh --run --crossing. The same checks as the pair, and not the --pair path.

    Fake logs only: this does not start Minecraft.
    """
    raw = scenario.two_server_crossing_steps()
    check("?ghosted Tester1 Tester2" in raw["west"], "the two-server scenario checks ?ghosted")
    check("note await line" in raw["east"] and "wait 20" in raw["east"], "the two-server scenario still waits")
    check("note client 25599" in raw["west"], "the viewer's note client port is the side token")
    with tempfile.TemporaryDirectory() as tmp:
        run, grid = local_mesh(tmp)
        by_id = {server["id"]: server for server in grid["servers"]}
        west_port, east_port = by_id["s0000"]["port"], by_id["s0001"]["port"]
        prepared = scenario.apply_names({side: list(lines) for side, lines in raw.items()}, "Tester1=ViewerA,Tester2=WalkerB")
        scenario.insert_headless_walkers(prepared, {"west": west_port, "east": east_port}, "ViewerA")
        equal(prepared["east"][:2], [f"relocate WalkerB 2100 80 -30", f"client WalkerB {east_port}"],
              "the two-server walker is inserted on the east host's port, ahead of its steps")
        check(prepared["east"].index(f"client WalkerB {east_port}") < prepared["east"].index("?on WalkerB"),
              "that client is ahead of ?on")
        check(not any(line.startswith("client ") for line in prepared["west"]), "the viewer is not given a headless client")
        check("note client 25599" in prepared["west"], "the note client port is not rewritten")
        check("?ghosted ViewerA WalkerB" in prepared["west"], "renaming does not drop ?ghosted")
        check("console setblock 2009 80 -30 minecraft:stone" in prepared["west"], "2009 is not nudged")
        servers = [ScriptServer(run / "local" / "s0000", delay=0.05), ScriptServer(run / "local" / "s0001", delay=0.05)]
        previous = os.environ.get("CK_TEST_LOG")
        os.environ["CK_TEST_LOG"] = str(run / "local" / "s0000" / "server.log")
        try:
            code, record = play_main([
                "--run", str(run), "--tests", str(write_steps(tmp, raw, "crossing-two")), "--scenario", "crossing-two",
                "--west", "s0000", "--east", "s0001", "--crossing", "--names", "Tester1=ViewerA,Tester2=WalkerB",
                "--no-home", "--client-script", str(login_client(Path(tmp) / "client.sh")), "--timeout", "40",
            ])
            equal((code, record["result"], record["layout"]), (0, "pass", "2-server"), f"2-server crossing: {record}")
            equal(record["servers"], {"west": "s0000", "east": "s0001"}, "the two servers are the mesh pair, not a --pair json")
            equal(sorted(record["phases"]), ["cross", "line"], "the two-server run opened both phases")
            played_w, played_e = servers[0].played, servers[1].played
            check(played_e.index(f"relocate WalkerB 2100 80 -30") < played_e.index(f"client WalkerB {east_port}") < played_e.index("?on WalkerB"),
                  "the runner inserted WalkerB on the east port")
            check(not any(line.startswith("client ") for line in played_w), "ViewerA was not started headless")
            check("note client 25599" in played_w and not any(line.startswith("note client ") and "25599" not in line for line in played_w),
                  "note client 25599 was left as written")
            check("?ghosted ViewerA WalkerB" in played_w, "the two-server run played ?ghosted")
            check("console setblock 2009 80 -30 minecraft:stone" in played_w and "tp WalkerB 2012 -30" in played_e,
                  "the two-server run did not nudge the old band")
            check("note await line" not in played_e, "the line await was held, not deleted")
        finally:
            if previous is None:
                os.environ.pop("CK_TEST_LOG", None)
            else:
                os.environ["CK_TEST_LOG"] = previous
            for server in servers:
                server.close()


def test_four_server_loop():
    """One headless walker loops west, east, south, north and back to west. Fake logs only.

    On a 2x2 those are s0000, s0001, s0101 and s0100. north is the southwest cell s0100: the walker
    crosses it on the way back to the start. No live four-server cluster is involved.
    """
    raw = scenario.four_server_loop_steps()
    equal(scenario.FOUR_SERVER_LOOP, (("west", "s0000"), ("east", "s0001"), ("south", "s0101"), ("north", "s0100")),
          "west s0000, east s0001, south s0101, north s0100 (the southwest cell)")
    equal(scenario.loop_crossings(raw), ["east", "south", "north", "west"],
          "the route crosses every server and the last mark is the return to west")
    for side, lines in raw.items():
        check(any(line.startswith("?ghosted ") for line in lines), f"{side} keeps a ?ghosted check")
    check("wait 20" in raw["west"] and "note await leave-west" in raw["west"] and "note await leave-north" in raw["west"],
          "the start still waits, including for the return")
    check("note await leave-west" in raw["east"] and "note await leave-east" in raw["south"] and "note await leave-south" in raw["north"],
          "each next server waits until the one before it has closed its phase")
    check(not any(line.startswith("note client") for lines in raw.values() for line in lines),
          "the loop's walker has no window of their own")
    equal(scenario.start_side(raw, "Tester2"), "west", "the walker starts on west, the first server of the loop")
    with tempfile.TemporaryDirectory() as tmp:
        run, grid = local_mesh(tmp, cols=2, rows=2)
        by_id = {server["id"]: server for server in grid["servers"]}
        ports = {side: by_id[server]["port"] for side, server in scenario.FOUR_SERVER_LOOP}
        prepared = scenario.apply_names({side: list(lines) for side, lines in raw.items()}, "Tester2=WalkerB")
        scenario.insert_headless_walkers(prepared, ports, scenario.lead_player("Tester2=WalkerB"))
        equal(prepared["west"][:2], [f"relocate WalkerB 1900 80 -30", f"client WalkerB {ports['west']}"],
              "the loop inserts one headless walker on west, on that host's port")
        check(prepared["west"].index(f"client WalkerB {ports['west']}") < prepared["west"].index("?on WalkerB"),
              "the client step is ahead of ?on")
        check(not any(line.startswith("client ") for side, lines in prepared.items() if side != "west" for line in lines),
              "the other three servers do not get a client")
        check(not any(line.startswith("note client") for lines in prepared.values() for line in lines),
              "insertion does not add a window")
        equal(scenario.loop_crossings(prepared), ["east", "south", "north", "west"],
              "insertion does not drop a crossing")
        ids = [server for _, server in scenario.FOUR_SERVER_LOOP]
        servers = {server: ScriptServer(run / "local" / server, delay=0.05) for server in ids}
        try:
            code, record = play_main([
                "--run", str(run), "--tests", str(write_steps(tmp, raw, "crossing-four")), "--scenario", "crossing-four",
                "--west", "s0000", "--east", "s0001", "--south", "s0101", "--north", "s0100", "--crossing",
                "--names", "Tester2=WalkerB", "--no-home", "--timeout", "40",
            ])
            equal((code, record["result"], record["layout"]), (0, "pass", "4-server-loop"), f"4-server loop: {record}")
            equal(record["servers"], {"west": "s0000", "east": "s0001", "south": "s0101", "north": "s0100"},
                  "the four cells are the ones the loop names")
            equal(sorted(record["phases"]), ["home", "leave-east", "leave-north", "leave-south", "leave-west"],
                  "every side closed its phase, and west closed the return")
            played = {side: servers[server].played for side, server in scenario.FOUR_SERVER_LOOP}
            equal(scenario.loop_crossings(played), ["east", "south", "north", "west"],
                  "the played steps crossed every server and returned west")
            check(played["west"].index(f"client WalkerB {ports['west']}") < played["west"].index("?on WalkerB"),
                  "the runner inserted the walker")
            check(played["west"].index("?gone WalkerB") < played["west"].index("?arrived WalkerB") < played["west"].index("note cross west"),
                  "west sees the walker leave and then come back")
            check(not any(line.startswith("note client") for lines in played.values() for line in lines),
                  "the loop opened no window")
            check(sum(1 for lines in played.values() for line in lines if line.startswith("client ")) == 1,
                  "one headless client, on the start")
            for side, lines in played.items():
                check(any(line.startswith("?ghosted ") for line in lines), f"{side} played ?ghosted")
                check(not any(line.startswith("note await ") for line in lines), f"{side} was not sent an await")
        finally:
            for server in servers.values():
                server.close()


# ----- managed_players.py -----

class Api:
    """Answers like the API's GraphQL for the three documents managed_players.py sends."""

    def __init__(self, players, bulk=True, busy=0, held=()):
        self.players, self.bulk, self.busy, self.held = dict(players), bulk, busy, set(held)
        self.calls, self.batches, self.tokens = [], [], set()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                outer.tokens.add(self.headers.get("authorization"))
                reply = json.dumps(outer.answer(body["query"], body["variables"])).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, query, variables):
        if "managedPlayers(" in query:
            ids = sorted(self.players)
            at = int(variables["a"] or 0)
            page = ids[at:at + 200]
            return {"data": {"managedPlayers": {"players": [{"externalId": i, "createdAt": self.players[i]} for i in page],
                                                "nextCursor": str(at + 200) if at + 200 < len(ids) else None}}}
        if "deleteManagedPlayers(" in query:
            self.calls.append("bulk")
            if not self.bulk:
                return {"errors": [{"message": 'Cannot query field "deleteManagedPlayers" on type "Mutation". Did you mean "deleteManagedPlayer"?',
                                    "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]}
            if self.busy:
                self.busy -= 1
                return {"errors": [{"message": "The service is busy. Please try again in a moment.", "extensions": {"code": "PLATFORM_BUSY", "retryAfterMs": 1250}}]}
            ids = variables["i"]["externalIds"]
            self.batches.append(len(ids))
            if not 1 <= len(ids) <= 100:
                return {"errors": [{"message": "1 to 100 ids", "extensions": {"code": "BAD_USER_INPUT"}}]}
            out = []
            for i in dict.fromkeys(ids):
                outcome = "LEGAL_HOLD" if i in self.held else "DELETED" if self.players.pop(i, None) else "NOT_FOUND"
                out.append({"externalId": i, "outcome": outcome})
            return {"data": {"deleteManagedPlayers": {"deleted": sum(o["outcome"] == "DELETED" for o in out), "notFound": sum(o["outcome"] == "NOT_FOUND" for o in out),
                                                      "held": sum(o["outcome"] == "LEGAL_HOLD" for o in out), "players": out}}}
        if "deleteManagedPlayer(" in query:
            self.calls.append("single")
            return {"data": {"deleteManagedPlayer": self.players.pop(variables["e"], None) is not None}}
        return {"errors": [{"message": "unknown document"}]}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_managed_players():
    made = {f"load-{i:04d}": "2026-11-29T12:00:00.000Z" for i in range(230)}
    kept = {f"keep-{i}": "2026-11-20T00:00:00.000Z" for i in range(5)}
    with tempfile.TemporaryDirectory() as tmp:
        api = Api({**made, **kept}, busy=2, held={"load-0007"})
        env = Path(tmp) / "mesh.env"
        env.write_text(f"CROWDY_API_ORIGIN={api.origin}\nCROWDY_ORG_TOKEN=not-a-real-token\n")
        window = ["--secrets-env", str(env), "--org", "84056495811584", "--since", "2026-11-29T00:00:00Z", "--until", "2026-11-29T23:00:00Z", "--allow-loopback-origin"]
        try:
            with quiet() as (out, _):
                equal(managed_players.main(["count", *window]), 0, "count")
            check("230 of the organization's 235 managed players" in out.getvalue(), "count keeps the window's players")
            check(out.getvalue().startswith("on loopback (127.0.0.1), organization 84056495811584: 230 of"), f"and says first which tier and which organization: {out.getvalue()}")
            with quiet() as (out, _):
                equal(managed_players.main(["delete", *window]), 2, "delete without --tier and --yes deletes nothing")
            check("nothing was deleted. To delete these 230 player(s) of organization 84056495811584 on loopback, pass --tier loopback and --yes" in out.getvalue(), f"and says what it would take: {out.getvalue()}")
            with quiet() as (out, _):
                equal(managed_players.main(["delete", *window, "--yes"]), 2, "delete with --yes and no --tier deletes nothing")
            check("pass --tier loopback\n" in out.getvalue(), f"the tier must be said: {out.getvalue()}")
            with quiet() as (out, _):
                equal(managed_players.main(["delete", *window, "--tier", "loopback"]), 2, "delete with --tier and no --yes deletes nothing")
            check("pass --yes\n" in out.getvalue(), "and so must --yes")
            with quiet() as (_, err):
                equal(managed_players.main(["delete", *window, "--tier", "dev", "--yes"]), 3, "a --tier that is not the file's tier is refused")
            check("--tier dev was asked, and" in err.getvalue() and "which is loopback. Nothing was read or deleted" in err.getvalue(), f"before anything is read: {err.getvalue()}")
            equal((len(api.players), api.calls), (235, []), "nothing was deleted by any of them")
            waits = []
            ids = sorted(made)
            said = []
            state = managed_players.delete_bulk(api.origin, "not-a-real-token", "84056495811584", ids + ids[:1], batch=100, rate=0, sleep=waits.append, say=said.append, loopback=True)
            equal(said[0], "deleting 231 managed player(s) of organization 84056495811584 on loopback (127.0.0.1)", "a delete's first line: how many, whose, and on which tier")
            equal(waits, [1.25, 1.25], "PLATFORM_BUSY: the wait the API named, twice, and the same call again")
            equal(api.batches, [100, 100, 31], "100 ids a call")
            equal((state["DELETED"], state["NOT_FOUND"], state["LEGAL_HOLD"], state["failed"], state["calls"], state["waits"]), (229, 1, 1, 0, 3, 2),
                  "each id's answer is counted: deleted, already gone (sent twice), held")
            equal(sorted(api.players), sorted(list(kept) + ["load-0007"]), "the window's players are gone but the held one; the others are untouched")
            equal(api.tokens, {"Bearer not-a-real-token"}, "the org token is the bearer")
            with quiet() as (out, _):
                equal(managed_players.main(["delete", *window, "--tier", "loopback", "--yes", "--rate", "0"]), 0, "delete --tier --yes through main")
            check("held 1" in out.getvalue() and "legal hold" in out.getvalue(), "a held player is said")
            check("\ndeleting 1 managed player(s) of organization 84056495811584 on loopback (127.0.0.1)\n" in out.getvalue(), f"after the count, and before the first call, the tier, the organization and the number: {out.getvalue()}")
            check("not-a-real-token" not in out.getvalue(), "the token is not printed")
        finally:
            api.close()
        # An API from before the bulk mutation: one player a call, as before.
        api = Api(made, bulk=False)
        env.write_text(f"CROWDY_API_ORIGIN={api.origin}\nCROWDY_ORG_TOKEN=not-a-real-token\n")
        try:
            with quiet() as (out, _):
                equal(managed_players.main(["delete", *window, "--tier", "loopback", "--yes", "--single-rate", "5000"]), 0, "the fallback")
            check("has no deleteManagedPlayers" in out.getvalue() and "deleted 230" in out.getvalue(), "falls back to one a call when the field is missing")
            equal((api.calls.count("bulk"), api.calls.count("single"), len(api.players)), (1, 230, 0), "one bulk try, then one call a player")
        finally:
            api.close()
        # An error that is not "busy" and not "no such field" is a failure, not a reason to fall back.
        api = Api(made)
        api.answer = lambda query, variables: {"errors": [{"message": "Forbidden", "extensions": {"code": "FORBIDDEN"}}]}
        try:
            state = managed_players.delete_bulk(api.origin, "t", "1", ["a", "b"], say=lambda text: None, loopback=True)
            equal((state["failed"], state["DELETED"]), (2, 0), "a refused call fails its ids")
        finally:
            api.close()
    equal(managed_players.wait_named({"retryAfterMs": 90000}), 30.0, "a wait is at most 30 s")
    equal(managed_players.wait_named({}), 1.5, "and 1.5 s when none is named")


class Recorder:
    """Stands in for managed_players' opener: no request leaves this process. It keeps each request's address and
    whether it carried a bearer, and answers every one with `reply`."""

    def __init__(self, reply):
        self.reply, self.asked = reply, []

    def open(self, request, timeout=None):
        self.asked.append((request.full_url, request.get_header("Authorization") is not None))
        return io.BytesIO(json.dumps(self.reply).encode())


def test_managed_players_guard():
    """managed_players.py counts and deletes on dev only: the secrets file's origin is placed by the payload's own
    rule before any call, and every request is checked again where it is made. No test here sends anything to a
    tier: dev's origin is tried against a stand-in opener, and what answers for a server is on this machine."""
    values = {"CROWDY_APP_ID": "STANDIN-APP-41c7", "CROWDY_ORG_TOKEN": "STANDIN-TOKEN-9d2e", "CROWDY_ID_PEPPER": "STANDIN-PEPPER-63fa", "CROWDY_CLUSTER_SECRET": "STANDIN-SECRET-b80c"}
    token = values["CROWDY_ORG_TOKEN"]
    seen = []
    kept_opener = managed_players.OPENER

    def secrets(folder, origin, name="mesh.env", after=""):
        path = Path(folder) / name
        path.write_text((f"CROWDY_API_ORIGIN={origin}\n" if origin is not None else "") + "".join(f"{key}={value}\n" for key, value in values.items()) + after)
        path.chmod(0o600)
        return path

    def run(*argv):
        with quiet() as (out, err):
            code = managed_players.main(list(argv))
        seen.extend([str(code), out.getvalue(), err.getvalue()])
        return code, out.getvalue(), err.getvalue()

    def refused(function, *args, **more):
        try:
            seen.append(repr(function(*args, **more)))
        except mesh.Refused as e:
            seen.append(str(e))
            return str(e)
        return ""

    with tempfile.TemporaryDirectory() as tmp:
        window = ["--org", "84056495811584", "--since", "2026-11-29T00:00:00Z", "--until", "2026-11-29T23:00:00Z"]
        equal(managed_players.secrets(secrets(tmp, "https://ck.dev.crowdedkingdoms.com")), {"CROWDY_API_ORIGIN": "https://ck.dev.crowdedkingdoms.com", "CROWDY_ORG_TOKEN": token},
              "of a secrets file the tool keeps the origin and the org token, and no other value")
        check(managed_players.placed is not mesh.place_origin and managed_players.mesh is mesh, "the rule is the payload's own, shared")
        recorder = Recorder({"data": {"managedPlayers": {"players": [{"externalId": "load-1", "createdAt": "2026-11-29T12:00:00.000Z"}], "nextCursor": None}}})
        managed_players.OPENER = recorder
        try:
            # Another tier's file: refused before anything is asked, whatever is passed.
            for origin, words in (("https://ck.test.crowdedkingdoms.com", "the Application API of test"), ("https://ck.prod.crowdedkingdoms.com", "the Application API of prod"),
                                  ("https://ck.crowdedkingdoms.com", "the Application API of prod"), ("https://api.example.net", "cannot place on a tier"), (None, "has no CROWDY_API_ORIGIN"),
                                  ("https://someone:STANDIN-PASSWORD-77@ck.dev.crowdedkingdoms.com", "is not an address of the form https://host"), ("http://127.0.0.1:9", "this machine's own address")):
                for command, more in (("count", []), ("delete", ["--tier", "dev", "--yes"]), ("delete", ["--tier", "prod", "--yes", "--allow-loopback-origin"] if origin != "http://127.0.0.1:9" else ["--yes"])):
                    code, out, err = run(command, "--secrets-env", str(secrets(tmp, origin)), *window, *more)
                    check(code == 3 and err.startswith("managed_players: REFUSED: ") and words in err and out == "", f"{command} {more} with {origin} is refused: {code} {err}")
            code, out, err = run("count", "--secrets-env", str(secrets(tmp, "https://ck.dev.crowdedkingdoms.com", after="STANDIN-MALFORMED-55 no equals sign\n")), *window)
            check(code == 3 and "line 6 is not KEY=value" in err and "STANDIN" not in err, f"a malformed line refuses it, by its number: {err}")
            equal(recorder.asked, [], "and none of them asked anything of anybody")
            # dev's file: taken. The stand-in opener answers; the request would have gone to dev's API, with the bearer.
            code, out, err = run("count", "--secrets-env", str(secrets(tmp, "https://ck.dev.crowdedkingdoms.com")), *window)
            check(code == 0 and out.startswith("on dev (ck.dev.crowdedkingdoms.com), organization 84056495811584: 1 of the organization's 1 managed players"), f"dev's file counts, and says the tier first: {code} {out} {err}")
            equal(recorder.asked, [("https://ck.dev.crowdedkingdoms.com/graphql", True)], "one request, to dev's API")
            code, out, err = run("delete", "--secrets-env", str(secrets(tmp, "https://ck.dev.crowdedkingdoms.com")), *window, "--yes")
            check(code == 2 and "To delete these 1 player(s) of organization 84056495811584 on dev, pass --tier dev" in out, f"a delete on dev needs the tier said: {out}")
            code, out, err = run("delete", "--secrets-env", str(secrets(tmp, "https://ck.dev.crowdedkingdoms.com")), *window, "--tier", "test", "--yes")
            check(code == 3 and "--tier test was asked" in err and "which is dev. Nothing was read or deleted" in err, f"and the right one: {err}")
            # The functions a runner calls by themselves are held to the same rule, where the request is made.
            before = list(recorder.asked)
            for origin in ("https://ck.test.crowdedkingdoms.com", "https://ck.prod.crowdedkingdoms.com", "https://ck.crowdedkingdoms.com", "https://api.example.net", "http://127.0.0.1:9", "", None):
                for function, args in ((managed_players.post, (origin, token, managed_players.LIST, {})), (managed_players.made_in, (origin, token, "1", None, None)),
                                       (managed_players.delete_bulk, (origin, token, "1", ["a"])), (managed_players.delete_single, (origin, token, "1", ["a"]))):
                    words = refused(function, *args)
                    check(words != "" and token not in words, f"{function.__name__} with {origin!r} is refused before a request is made: {words}")
                for function, args in ((managed_players.delete_bulk, (origin, token, "1", ["a"])), (managed_players.post, (origin, token, managed_players.LIST, {}))):
                    if origin and "127.0.0.1" not in origin:
                        check(refused(function, *args, loopback=True) != "", f"and with loopback allowed, {function.__name__} with {origin!r} still is")
            equal(recorder.asked, before, "none of them made a request")
            said = []
            state = managed_players.delete_bulk("https://ck.dev.crowdedkingdoms.com", token, "84056495811584", ["load-1"], rate=0, say=said.append)
            seen.extend(said + [repr(state)])
            check(said[0] == "deleting 1 managed player(s) of organization 84056495811584 on dev (ck.dev.crowdedkingdoms.com)" and recorder.asked[-1] == ("https://ck.dev.crowdedkingdoms.com/graphql", True),
                  f"a runner's own call with dev's origin goes on as it did (the recorded procedure of 2026-12-06), and says its first line: {said}")
            # Explicit --tier test works ONLY with test's origin, and prod is refused even when passed explicitly.
            code, out, err = run("count", "--secrets-env", str(secrets(tmp, "https://ck.test.crowdedkingdoms.com")), *window, "--tier", "test")
            check(code == 0 and out.startswith("on test (ck.test.crowdedkingdoms.com), organization 84056495811584: 1 of"), f"--tier test counts on test: {code} {out} {err}")
            code, out, err = run("count", "--secrets-env", str(secrets(tmp, "https://ck.prod.crowdedkingdoms.com")), *window, "--tier", "prod")
            check(code == 3 and "REFUSED:" in err, f"prod is always refused even with --tier prod: {code} {err}")
            check(refused(mesh.place_origin, "https://ck.prod.crowdedkingdoms.com", "prod.env", target_tier="prod") != "",
                  "place_origin permanently refuses target_tier='prod'")
            check(mesh.place_origin("https://ck.test.crowdedkingdoms.com", "test.env", target_tier="test") == {"host": "ck.test.crowdedkingdoms.com", "tier": "test"},
                  "place_origin accepts test origin when target_tier='test'")
        finally:
            managed_players.OPENER = kept_opener

        # A redirect is not followed: the bearer goes to the origin that was placed and nowhere else.
        elsewhere = Api({})
        outer = {"code": 302}

        class Redirects(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                self.send_response(outer["code"])
                self.send_header("location", elsewhere.origin + "/graphql")
                self.send_header("content-length", "0")
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirects)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for code in (301, 302, 303, 307, 308):
                outer["code"] = code
                reply = managed_players.post(f"http://127.0.0.1:{server.server_address[1]}", token, managed_players.LIST, {"o": "1", "a": None}, loopback=True)
                seen.append(repr(reply))
                equal(reply, {"errors": [{"message": f"HTTP {code}"}]}, f"a {code} from the API is an error, not a place to go")
            equal((elsewhere.tokens, elsewhere.calls), (set(), []), "and the address it named was sent nothing: no request, no bearer")
        finally:
            server.shutdown()
            elsewhere.close()
        # A token a request cannot carry: the error names its kind and not the header.
        api = Api({})
        try:
            reply = managed_players.post(api.origin, "STANDIN-TOKEN-\u4e2d\u6587-9d2e", managed_players.LIST, {"o": "1", "a": None}, loopback=True)
            seen.append(repr(reply))
            check(reply == {"errors": [{"message": "the request could not be made (UnicodeEncodeError)"}]} and api.tokens == set(), f"a token that is not a header's text: {reply}")
            # The whole of it once on this machine's stand-in API, with the stand-in file: what is printed holds no value of it.
            api.players = {f"load-{i}": "2026-11-29T12:00:00.000Z" for i in range(3)}
            local = [*window, "--allow-loopback-origin"]
            for more in ([], ["--yes"], ["--tier", "loopback", "--yes", "--rate", "0"]):
                run("delete", "--secrets-env", str(secrets(tmp, api.origin)), *local, *more)
            equal((api.players, api.tokens), ({}, {"Bearer " + token}), "the three were deleted, and the token went as the bearer to the API it was for")
            api.answer = lambda query, variables: {"errors": [{"message": "Forbidden", "extensions": {"code": "FORBIDDEN"}}]}
            try:
                run("count", "--secrets-env", str(secrets(tmp, api.origin)), *local)
            except RuntimeError as e:
                seen.append(str(e))
            (Path(tmp) / "no-token.env").write_text(f"CROWDY_API_ORIGIN={api.origin}\nCROWDY_ID_PEPPER=STANDIN-PEPPER-63fa\n")
            code, out, err = run("count", "--secrets-env", str(Path(tmp) / "no-token.env"), *local)
            check(code == 3 and err.strip().endswith("has no CROWDY_ORG_TOKEN"), f"a file with no token: {err}")
        finally:
            api.close()
        # What the tool leaves behind: nothing. It writes no file.
        equal(sorted(path.name for path in Path(tmp).iterdir()), ["mesh.env", "no-token.env"], "it wrote no file of its own")
    everything = "\n".join(seen)
    for key, value in values.items():
        check(value not in everything, f"{key}'s value was printed, raised or returned")
    check("STANDIN" not in everything and len(seen) > 100, f"nothing of the stand-in file but its origin's host is in any of {len(seen)} outputs")

    # The harness's own writer of players' records (seam-pose.mjs) refuses production before it reads its token.
    pose = (HERE.parent.parent / "seam-pose.mjs").read_text()
    hosts = re.search(r"const PRODUCTION_HOSTS = \[([^\]]*)\]", pose)
    equal(sorted(re.findall(r'"([^"]+)"', hosts.group(1))) if hosts else None, sorted(host for host, tier in mesh.TIER_HOSTS.items() if tier == "prod"),
          "seam-pose.mjs's production hosts are the table's")
    body = pose[pose.index("export async function writeSeamPose"):]
    check(0 < body.index("refuseProduction(origin);") < body.index('mustEnv("CROWDY_ORG_TOKEN")') < body.index("await gql("), "and it refuses before the token is read or a call is made")


# ----- ladder.py -----

def reading(t, rows, bots, context=None):
    servers = [mesh.server_row({"id": name}, text, context=(context or {}).get(name)) for name, text in rows.items()]
    return {"t": t, "servers": servers, "summary": mesh.summarize(servers), "bots": bots}


def test_ladder_rows():
    def bots(n, play=1000, rejoins=0):
        return {"total": 1000, "closed": 0, "play": play, "crossings": 100 * n, "rejoins": rejoins, "deaths": 0, "tick_ms_max": 4, "generators": 2,
                "act_blocks_sent": 60 * n, "act_blocks_ok": 50 * n, "act_blocks_refused": 10 * n, "act_skipped_no_item": n}

    def fleet(n, **more):
        return {**FLEET, "carries": 100 * n, "carryOk": 100 * n, "carryFailed": 0, "carryMsP99": 20 + n, **more}

    def three(n, tps, p95, group, dip=None, **feats):
        """What a server wrote between two readings: three meter lines, the middle one slower when asked."""
        return "\n".join(meter(tps=dip if dip and i == 1 else tps, p95=p95, players=500, fleet=group, feat=feat(**feats)) for i in range(3))

    good = [reading(f"2026-11-29T12:0{n}:00Z",
                    {"a": three(n, 20.0, 20 + n, fleet(n), dip=18.0 if n == 3 else None, seamWaits=10, seamWaitMaxUs=100 * n, entitiesNow=120),
                     "b": three(n, 19.6, 30, fleet(n, carried=40), seamWaits=40, seamWaitMaxUs=50, entitiesNow=130)}, bots(n)) for n in range(1, 5)]
    row = ladder.summarize_step({"name": "blocks", "what": "blocks"}, good)
    equal(row["pass"], {"tps": True, "p95": True, "disconnected": True, "all": True, "why": []}, "a step that holds passes")
    equal((row["lowestTps"], row["lowestTpsServer"], row["p95MedianLow"], row["p95MedianHigh"], row["p95Worst"], row["samplesOverP95"]), (19.6, "b", 30, 30, 30, 0), "ticks, at the readings")
    equal((row["meterLines"], row["lowestTpsAnyLine"], row["p95WorstAnyLine"]), (18, 18.0, 30.0), "and in every meter line between them: a dip no reading landed on")
    equal((row["tickMsMean"], row.get("busyMs")), (13.25, None), "the mean tick of the step (a 11, 11.5 and 12 ms; b 15); no busy without feat5")
    outside = [reading(f"2026-11-29T13:0{n}:00Z",
                       {"a": "\n".join(meter(p95=20, feat=FEAT + [{"moves": 1}, {"packetUs": 600000, "taskUs": 20000}]) for _ in range(3)),
                        "b": "\n".join(meter(p95=30, feat=FEAT + [{"moves": 1}, {"packetUs": 1000000, "taskUs": 0}]) for _ in range(3))}, bots(n)) for n in range(1, 4)]
    busy = ladder.summarize_step({"name": "ground"}, outside)
    equal((busy["tickMsMean"], busy["busyMs"], busy["packetMs"]), (12.5, {"mean": 16.55, "worst": 20.0, "worstServer": "b"}, 4.0),
          "busy: a 10 + 3 + 0.1, b 15 + 5 + 0; the servers' mean and the worst")
    equal((row["playersInPlay"], row["crossings"], row["rejoins"], row["bots"], row["disconnectedMostPct"]), ({"least": 1000, "most": 1000}, 300, 0, 1000, 0.0), "the bots")
    equal(row["actions"], {"blocks": {"sent": 180, "ok": 150, "refused": 30}, "_other": {"act_skipped_no_item": 3}}, "the actions the step added")
    equal(row["fleet"]["carries"], {"sum": 600, "worst": 300, "worstServer": "a"}, "a count since the server started: what the step added, over servers")
    equal(row["fleet"]["carried"], {"now": 70, "most": 70}, "carried is what is carried now, and the most it was at a reading")
    equal(row["fleet"]["carryMsP99"], {"median": 24, "worst": 24, "worstServer": "b"}, "a percentile: the median at the end, the worst of any reading")
    equal(row["feat"]["seamWaits"], {"sum": 450, "worst": 360, "worstServer": "b"}, "a feature's count: the meter lines after the first reading, added up")
    equal(row["feat"]["seamWaitUs"]["sum"], 800 * 3 * 3 * 2, "a time the same")
    equal(row["feat"]["seamWaitMaxUs"], {"median": 400, "worst": 400, "worstServer": "a"}, "a longest: each server's longest of any line of the step (a 400, b 50)")
    equal(row["feat"]["entitiesNow"], {"now": 250, "most": 250}, "what is there now: the last reading")
    check("feat2" not in row and "boxPass" in row["feat"], "the three feature groups are one list")
    equal(row["signin"]["sent"]["sum"], 0, "sign-ins the step added")
    # A server that started again counts from 0: its count is not subtracted from the one before.
    restarted = good[:2] + [reading("2026-11-29T12:03:00Z", {"a": meter(fleet=fleet(3)), "b": meter(fleet=fleet(1, carries=7))}, bots(3))]
    equal(ladder.summarize_step({"name": "x"}, restarted)["fleet"]["carries"]["sum"], 200 + 7, "a restart is not a negative number")
    slow = good + [reading("2026-11-29T12:05:00Z", {"a": meter(tps=19.4, p95=50.0, players=500), "b": meter(tps=20.0, p95=12, players=480)}, bots(5, play=985, rejoins=15))]
    row = ladder.summarize_step({"name": "all"}, slow)
    equal((row["pass"]["tps"], row["pass"]["p95"], row["pass"]["disconnected"], row["pass"]["all"]), (False, False, False, False), "each line fails by its own number")
    equal((row["samplesUnderTps"], row["samplesOverP95"], row["disconnectedMostPct"], row["rejoins"]), (1, 1, 1.5, 15), "and is counted: 50.0 ms is not under 50; 1.5% is not under 1%")
    silent = good + [reading("2026-11-29T12:05:00Z", {"a": meter(), "b": ""}, bots(5))]
    check("gave no meter line" in " ".join(ladder.summarize_step({"name": "x"}, silent)["pass"]["why"]), "a server that says nothing is not a pass")
    no_bots = [dict(one, bots=None) for one in good]
    equal(ladder.summarize_step({"name": "x"}, no_bots)["pass"]["disconnected"], False, "no bot readings, no pass")
    equal(ladder.summarize_step({"name": "x"}, [])["pass"]["all"], False, "no readings, no pass")
    failed = ladder.with_scenario(ladder.summarize_step({"name": "fluids"}, good), {"scenario": "blocks", "result": "fail", "failedSteps": ["west: tp failed"]})
    equal((failed["pass"]["all"], failed["pass"]["scenario"]), (False, False), "a scenario that failed fails the step")
    rolled = ladder.summarize_step({"name": "redstone"}, good)
    rolled.update(rolled=True, versions={"same": False})
    rolled["pass"]["all"] = False
    first = ladder.summarize_step({"name": "blocks"}, good)
    first["versions"] = {"same": True}
    text = ladder.markdown({"name": "n", "run": {"label": "l", "sessionMode": "fleet", "modJar": {"sha256": "abc"}}, "lines": ladder.LINES, "mesh": {"cols": 2, "rows": 2, "servers": 5},
                            "versions": None, "steps": [first, failed, rolled, {"step": "mobs", "samples": 0}]})
    check("| blocks | 12:01:00 to 12:04:00 (2026-11-29) | 1,000 | 300 | 0 | 19.6 (b), 18.0 | 30.0 to 30.0 ms, 30.0 (b) |  | 0 of 4 | 0 |" in text, f"the table's row:\n{text}")
    check(f"| 20.0 (a), 20.0 | 30.0 to 30.0 ms, 30.0 (b) | {busy['busyMs']['mean']:.1f} ms, 20.0 (b) |" in ladder.markdown({"name": "n", "run": {}, "lines": ladder.LINES, "mesh": {}, "versions": None, "steps": [busy]}),
          "the busy cell of a jar that has feat5")
    check("carried 70 now; carries 600 (most on a)" in text and "blocks 150 ok, 30 refused of 180" in text, "its fleet and actions cells")
    check("entitiesNow 250 now; mirBytes 54,000 (most on a); mirrorUs 27 ms (most on a); seamWaitUs 14 ms (most on a)" in text and "seamWaitMaxUs 400 (worst 400 on a)" in text, "its features cell: what moved, times in ms, a longest")
    check("| mobs | | | | | | | | | | | | | not run |" in text and "sessions: fleet; mod jar sha256 `abc`" in text, "a step not run yet, and what was measured")
    check("| **rolled: run again** |" in text and "**changed during redstone**" in text, "a step the platform was rolled under is marked, and the page says which")
    check("- blocks: between the readings, in the 18 meter lines read, a server was as low as 18.0 TPS" in text, "a dip between the readings is said under the table")


def test_ladder_places():
    """A 3 x 3's row: every server's own numbers, the centre apart, the slow lines by cause, and what fails a step
    that the three old lines do not see."""
    def bots(n, stuck=0):
        return {"total": 360, "closed": 0, "play": 360, "crossings": 100 * n, "rejoins": 0, "deaths": 0, "tick_ms_max": 4, "generators": 9, "stuck_now": stuck,
                "stuck_total": 2 * n, "connect_retries": 0, "haz_avoided_lava": 30 * n, "haz_retreats": n}

    place = {"c": {"place": "centre", "slot": (120, 300), "near": {"e": (90, 300)}}, "e": {"place": "edge", "slot": (90, 300)}, "k": {"place": "corner"}}

    def fleet(n, uncarried=0):
        return dict(FLEET, carries=100 * n, here=40, uncarried=uncarried, idle=0, up=1, left=n)

    def lines(n, slow=None):
        """Three meter lines a server between two readings; `slow` makes the middle one a line under the pace."""
        out = [meter(tps=20.0, p95=20, players=40, fleet=fleet(n), feat=late(), at=f"14:0{n}:50") for _ in range(3)]
        if slow:
            out[1] = meter(players=40, fleet=fleet(n), **slow)
            # Two players arriving as the reading is taken: here and not carried yet.
            out[2] = meter(tps=20.0, p95=20, players=40, fleet=fleet(n, uncarried=2 if n == 2 else 0), feat=late(), at=f"14:0{n}:50")
        return "\n".join(out)

    samples = [reading(f"2026-11-30T14:0{n}:55Z",
                       {"c": lines(n, {"tps": 19.3, "p95": 30, "at": "14:02:08", "feat": late()} if n == 2 else
                                   {"tps": 19.4, "p95": 31, "at": "14:03:40", "feat": late(cache={"cacheOnMaxUs": 163000}, seam={"seamLetGos": 1})} if n == 3 else None),
                        "e": lines(n) + "\n" + seam_line("c", 1, slips=10 + n) + "\n" + seam_line("k", 0 if n == 3 else 1, need=640 if n == 3 else 80) + ("\n[14:03:01] [Server thread/INFO]: Loaded 311000 block edits in area a-2,21 (whole): 120 new to this server, 100 put in, 0 waiting for their chunks, "
                                         "20 sent to the servers that run them" if n == 3 else ""),
                        "k": lines(n)}, bots(n), place) for n in range(1, 5)]
    row = ladder.summarize_step({"name": "soak"}, samples)
    equal(row["pass"]["all"], True, "judged on the readings, as before: a dip between them does not fail the step")
    equal((row["servers"]["c"]["place"], row["servers"]["c"]["lines"], row["servers"]["c"]["tickMs"], row["servers"]["c"]["busyMs"], row["servers"]["c"]["lowestTps"],
           row["servers"]["c"]["linesUnder"], row["servers"]["c"]["causes"]),
          ("centre", 9, 11.17, 13.27, 19.3, 2, {"save": 1, "cache write": 1, "let-go": 1}), "the centre's own row: its tick, its thread's work, its lowest line, and what its slow lines are put down to")
    equal((row["servers"]["e"]["linesUnder"], row["servers"]["k"]["place"], row["servers"]["k"]["playersMost"]), (0, "corner", 40), "the others'")
    equal((row["servers"]["c"]["playersMean"], row["places"]["centre"]["playersMean"]), (40.0, 40.0), "the players each server held, on average over the readings: is the load the same?")
    equal((row["places"]["centre"]["servers"], row["places"]["centre"]["lowestTps"], row["places"]["centre"]["linesUnder"], row["places"]["edge"]["tickMs"], row["places"]["edge"]["busyMs"]),
          (["c"], 19.3, 2, 10.0, 12.1), "the places apart: the centre against an edge")
    equal((row["linesUnderTps"], row["slow"]["causes"], [(one["server"], one["at"]) for one in row["slow"]["list"]]),
          (2, {"save": 1, "cache write": 1, "let-go": 1}, [("c", "14:02:08"), ("c", "14:03:40")]), "every line under the pace, with its server and its time")
    equal(row["editReads"], {"reads": 1, "whole": 1, "rows": 311000, "new": 120, "putIn": 100, "waiting": 0, "sent": 20}, "the stored-edit reads the logs name in the hold")
    equal((row["fleet"]["uncarried"], row["fleet"]["here"]), ({"now": 0, "most": 2}, {"now": 120, "most": 120}), "a gauge: what it is at the end, and the most it was at any reading")
    equal(row["fleet"]["left"]["sum"], 9, "left is a count: what the step added")
    equal((row["seam"]["pairs"]["e>c"], row["seam"]["pairs"]["e>k"]), ({"samples": 3, "inStepPct": 100.0, "needMost": 80, "slips": 2}, {"samples": 3, "inStepPct": 66.7, "needMost": 640, "slips": 0}),
          "the seam pair by pair: the share of its samples in step, the most a neighbour was asked to keep up for, the slips the step added")
    equal((row["seam"]["leastPair"], row["seam"]["leastPct"], row["seam"]["medianPct"], row["seam"]["centre"]), ("e>k", 66.7, 100.0, {"e>c": 100.0}), "the pair least in step, and the centre's own")
    equal((row["stuckMost"], row["botCounters"]), (0, {"connect_retries": 0, "haz_avoided_lava": 90, "haz_retreats": 3, "stuck_total": 6}), "the load client's own counters: what the step added")
    judged = ladder.summarize_step({"name": "soak"}, samples, {"judge": "lines"})
    equal((judged["pass"]["all"], judged["pass"]["tps"]), (False, False), "--judge lines: a meter line under the pace fails the step")
    check("2 meter line(s) under 19.5 TPS between the readings (lowest 19.3)" in judged["pass"]["why"][0], f"and says how many: {judged['pass']['why']}")
    ended = samples[:3] + [reading("2026-11-30T14:04:55Z", {"c": lines(4), "e": lines(4), "k": "[14:04:10] [Server thread/ERROR]: Encountered an unexpected exception\n"
                                                           "[14:04:40] [Server thread/INFO]: Done (9.1s)! For help\n" + lines(4)}, bots(4), place)]
    stopped = ladder.summarize_step({"name": "items"}, ended)
    equal((stopped["pass"]["all"], stopped["pass"]["servers"], stopped["ended"]), (False, False, {"k": {"crashed": 1, "stopping": 0, "started": 1}}), "a server that ended and started in the hold fails it")
    check("k crash lines 1, started 1: a server stopped or started during the hold" in stopped["pass"]["why"][-1], f"and is named: {stopped['pass']['why']}")
    held = [dict(one, bots=bots(n + 1, stuck=3 if n == 2 else 0)) for n, one in enumerate(samples)]
    equal(ladder.summarize_step({"name": "x"}, held)["pass"]["all"], True, "stuck bots are counted, and not judged unless asked")
    stuck = ladder.summarize_step({"name": "x"}, held, {"maxStuck": 0})
    equal((stuck["stuckMost"], stuck["pass"]["all"], stuck["pass"]["stuck"]), (3, False, False), "--max-stuck 0: a reading with bots held where they stood fails the step")
    text = ladder.markdown({"name": "n", "run": {}, "lines": dict(ladder.LINES, judge="lines"), "mesh": {"cols": 3, "rows": 3, "servers": 10}, "versions": None, "steps": [judged, stopped]})
    check("## By place, and the lines under the pace" in text and "| Step | Centre: players a server, tick / busy, lowest line, lines under | Edges: players a server, tick / busy, lowest line, lines under | Corners: players a server, tick / busy, lowest line, lines under |" in text,
          f"the second table's head:\n{text}")
    check("| soak | 40, 11.2 / 13.3 ms, 19.3, 2 | 40, 10.0 / 12.1 ms, 20.0, 0 | 40, 10.0 / 12.1 ms, 20.0, 0 | 2: " in text and "save 1" in text and "cache write 1" in text and "let-go 1" in text,
          f"a step's places and its slow lines by cause:\n{text}")
    check("| 100%, 67% (e>k); the centre's 100 to 100% | 1 (1 whole), 311,000 rows, 120 new | 120 (120), 0 (2), 0 (0) |" in text, f"its seam, its reads and the fleet session's gauges:\n{text}")
    args = type("A", (), {"fly_y": None, "share": 0.2, "rate": 12.0, "flow": None, "hazards": "on"})()
    equal(ladder.step_lines({"name": "a", "altitude": "off", "roles": []}, args, {}, {})[0], ["altitude off", "hazards on", "activity off"], "--hazards: every step says the walk")
    equal(ladder.step_lines({"name": "a", "altitude": "off", "roles": [], "hazards": "off"}, args, {}, {})[0], ["altitude off", "hazards off", "activity off"],
          "a step's own `hazards` wins: the walk of the rungs before, for a step compared with one of them")
    args.hazards = None
    equal(ladder.step_lines({"name": "a", "altitude": "off", "roles": []}, args, {}, {})[0], ["altitude off", "activity off"], "neither: the walk is left as it is")
    equal((ladder.step_lines({"name": "a", "altitude": "off", "roles": [], "rise": 3}, args, {}, {})[0], ladder.step_lines({"name": "a", "altitude": "off", "roles": [], "rise": 0}, args, {}, {})[0]),
          (["altitude off", "rise 3", "activity off"], ["altitude off", "rise off", "activity off"]), "a step's `rise`: how far up a bot goes in a step, or any height")


def test_ladder_lock():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "ladder.lock"
        first = ladder.Lock(path, "a")
        equal(first.acquire(), None, "the first ladder takes the lock")
        other = ladder.Lock(path, "b").acquire()
        equal((other["pid"], other["ladder"]), (os.getpid(), "a"), "a second is told who holds it")
        first.release()
        check(not path.exists(), "released")
        # Left by a process of this machine that is gone: taken over.
        gone = 2 ** 22 + 12345
        while ladder.pid_alive(gone):
            gone += 1
        path.write_text(json.dumps({"pid": gone, "host": socket.gethostname(), "ladder": "old"}))
        with quiet():
            equal(ladder.Lock(path, "c").acquire(), None, "a lock whose process is gone is taken over")
        path.write_text(json.dumps({"pid": gone, "host": "another-machine", "ladder": "theirs"}))
        check(ladder.Lock(path, "d").acquire() is not None, "another machine's lock is left alone")
        path.write_text("not json")
        check(ladder.Lock(path, "e").acquire() is not None, "a lock that cannot be read is left alone")


def test_ladder_walk():
    with tempfile.TemporaryDirectory() as tmp:
        logs = {"out": meter(players=0), "s0000": meter(tps=20.0, p95=14, players=50, fleet=FLEET, feat=FEAT), "s0001": meter(tps=19.8, p95=22, players=50, fleet=FLEET, feat=FEAT)}
        run, grid = local_mesh(tmp, logs=logs)
        (run / "run.json").write_text(json.dumps({"label": "self test", "sessionMode": "fleet", "modJar": {"sha256": "f" * 64}, "loadAccounts": {"ground": True}}))
        (run / "stages").mkdir()
        (run / "stages" / "clock.json").write_text(json.dumps({"points": {"redstone": ["2001,70,-900"]}, "pairs": [{"guard": ["2004,70,-900"]}]}))
        bots = Bots()
        mesh.CONTROL_PORT, kept = bots.port, mesh.CONTROL_PORT
        base = ["--run", str(run), "--hold", "0.01", "--every", "0.2", "--settle", "0"]
        folder = run / "ladder" / "self-test"
        try:
            with quiet() as (out, _):
                equal(ladder.main(base + ["--dry-run"]), 0, "--dry-run")
            text = out.getvalue()
            check("redstone (to run; hold 0.01 min after 0 s): altitude off | activity-points redstone 2001,70,-900 | activity-points blocks 2004,70,-900 | activity-rate 12 | activity redstone=0.2" in text,
                  f"what a step would send: the points to click, the stage's floor to keep off, the rate, a fifth of the bots on the role:\n{text}")
            check("flying (to run; hold 0.01 min after 0 s): altitude 210 | activity off\n" in text, "a step with no role sends no places and no rate")
            check("| activity blocks=0.2,fluids=0.2,redstone=0.2,mobs=0.2,items=0.2" in text, "the last step: every role at once, the steps before it added together")
            with quiet() as (out, _):
                ladder.main(base + ["--dry-run", "--share", "0.5", "--rate", "30", "--flow", "0"])
            check("activity-rate 30 | activity-flow 0 | activity blocks=0.5\n" in out.getvalue() and "activity blocks=0.2,fluids=0.2,redstone=0.2,mobs=0.2,items=0.2" in out.getvalue(),
                  "--share, --rate and --flow; five roles never get more than a fifth each")
            steps_file = Path(tmp) / "steps.json"
            steps_file.write_text(json.dumps([{"name": "mine", "altitude": "off", "activity": "blocks=0.9,items=0.1", "rate": 3, "lines": ["speed 6"]}]))
            with quiet() as (out, _):
                ladder.main(base + ["--dry-run", "--steps-file", str(steps_file)])
            check("activity-rate 3 | activity blocks=0.9,items=0.1 | speed 6" in out.getvalue(), "--steps-file: a step's own activity, rate and more lines")
            equal(bots.lines, [], "--dry-run sends nothing")
            with quiet() as (out, err):
                code = ladder.main(base + ["--steps", "flying,ground,blocks"])
            equal(code, 0, f"three steps pass: {err.getvalue()} {out.getvalue()[-600:]}")
            sent = [line for line in bots.lines if line != "stats"]
            places = ["activity-points redstone 2001,70,-900", "activity-points blocks 2004,70,-900"]
            equal(sent, ["altitude 210", "activity off", "altitude off", "activity off", "altitude off", *places, "activity-rate 12", "activity blocks=0.2", "activity off"],
                  "each step's control lines, and activity off at the end")
            row = json.loads((folder / "steps" / "blocks.json").read_text())
            equal((row["pass"]["all"], row["run"]["sessionMode"], row["lowestTps"], row["bots"]), (True, "fleet", 19.8, 100), "a step's stored row")
            check(row["samples"] >= 2 and row["actions"]["blocks"]["ok"] >= 10, "readings, and the actions between the first and the last")
            samples = [json.loads(line) for line in (folder / "samples" / "blocks.jsonl").read_text().splitlines()]
            equal((samples[0]["step"], samples[0]["bots"]["play"], len(samples[0]["servers"])), ("blocks", 100, 3), "the readings are a file, as watch --out writes them")
            table = (folder / "ladder.md").read_text()
            check("| flying |" in table and "| blocks |" in table and "| redstone | | | | | | | | | | | | | not run |" in table, "the table has every step, run or not")
            report = json.loads((folder / "ladder.json").read_text())
            equal(([step["step"] for step in report["steps"]], report["run"]["label"]), (["flying", "ground", "blocks", "fluids", "redstone", "mobs", "all"], "self test"), "ladder.json")
            check(not (run / "ladder.lock").exists(), "the lock is gone when the walk ends")
            # Again: the steps with results are not run again; the next one is.
            bots.lines.clear()
            with quiet() as (out, _):
                equal(ladder.main(base + ["--steps", "flying,ground,blocks,fluids"]), 0, "resumed")
            equal([line for line in bots.lines if line != "stats"], ["altitude off", *places, "activity-rate 12", "activity fluids=0.2", "activity off"], "only the step without a result ran")
            bots.lines.clear()
            with quiet() as (out, _):
                equal(ladder.main(base + ["--steps", "flying,ground"]), 0, "nothing left to run")
            equal(bots.lines, [], "and nothing is sent")
            with quiet():
                equal(ladder.main(base + ["--steps", "ground", "--redo", "ground"]), 0, "--redo runs a step again")
            check(any(path.name.startswith("ground.before-") for path in (folder / "samples").iterdir()), "and keeps the readings it replaces")
            # Another ladder holds the run folder: this one does not start.
            (run / "ladder.lock").write_text(json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "ladder": "the other one"}))
            bots.lines.clear()
            with quiet() as (_, err):
                equal(ladder.main(base + ["--steps", "redstone"]), 3, "a second ladder in the run folder does not start")
            check("another ladder is running" in err.getvalue() and bots.lines == [], "and says why, having sent nothing")
            (run / "ladder.lock").unlink()
            # A step that wants places and has none; a load client that does not know activities.
            with quiet() as (_, err):
                equal(ladder.main(base + ["--steps", "redstone", "--no-stage-points"]), 2, "no places for the redstone step")
            check("lay a stage" in err.getvalue(), "and says what to do")
            old = Bots(old=True)
            mesh.CONTROL_PORT = old.port
            with quiet() as (_, err):
                equal(ladder.main(base + ["--steps", "mobs"]), 2, "a load client without activities: the step is not run")
            check("did not take" in err.getvalue() and not (folder / "steps" / "mobs.json").exists(), "and has no result")
            equal(old.lines[-1], "activity off", "the bots are left moving only")
            old.close()
            # Bots that drop out during the hold fail the line.
            dropping = Bots(drop_after=1)
            mesh.CONTROL_PORT = dropping.port
            with quiet():
                equal(ladder.main(base + ["--steps", "mobs", "--name", "drop", "--versions-cmd", "echo api v2.93.0 since Sun 2026-11-29 04:12:39 UTC; echo load $RANDOM"]), 1, "5% out of play")
            row = json.loads((run / "ladder" / "drop" / "steps" / "mobs.json").read_text())
            equal((row["pass"]["disconnected"], row["disconnectedMostPct"], row["rejoins"]), (False, 5.0, 5), "the row says how many")
            equal((row["versions"]["same"], row["versions"]["start"], row.get("rolled")), (True, ["api v2.93.0 v2.93.0 since Sun 2026-11-29 04:12:39"], None),
                  "the versions were read at the step's start and end and were the same; a load figure beside them does not count")
            equal(json.loads((run / "ladder" / "drop" / "ladder.json").read_text())["versions"]["same"], True, "and at the walk's two ends")
            dropping.close()
            # The platform is rolled under a step: the step is marked, run again once, and is not a result until it holds still.
            steady = Bots()
            mesh.CONTROL_PORT = steady.port
            counter = Path(tmp) / "rolls"
            rolling = f"n=$(cat {counter} 2>/dev/null || echo 0); echo $((n + 1)) > {counter}; echo api v2.94.$n since Sun 2026-11-29 16:49:10 UTC"
            with quiet() as (out, _):
                equal(ladder.main(base + ["--steps", "ground", "--name", "roll", "--versions-cmd", rolling]), 1, "a step measured across a roll does not pass")
            row = json.loads((run / "ladder" / "roll" / "steps" / "ground.json").read_text())
            equal((row["rolled"], row["pass"]["versions"], row["versions"]["same"]), (True, False, False), "it is marked rolled")
            check("running it again (1 of 1)" in out.getvalue() and "rolled: run again" in (run / "ladder" / "roll" / "ladder.md").read_text(), "it was run again at once, and the table says it still needs to be")
            # walk start + (step start, step end) x 2 tries + walk end
            equal(int(counter.read_text()), 6, "the versions were read at the walk's and each try's start and end")
            counter.write_text("0")
            with quiet() as (out, _):
                equal(ladder.main(base + ["--steps", "ground", "--name", "roll", "--versions-cmd", "echo api v2.94.0 since Sun 2026-11-29 16:49:10 UTC"]), 0, "started again, a rolled step is run again")
            check(json.loads((run / "ladder" / "roll" / "steps" / "ground.json").read_text()).get("rolled") is None, "and counts once the platform held still")
            steady.close()
        finally:
            mesh.CONTROL_PORT = kept
            bots.close()


def test_dynamic_plan():
    """plan --dynamic: roles (coordinator, chunkstore, 1..N proxies, active+standby sim pool), local & remote, layout."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        run = tmp / "dyn-local"
        with quiet() as (out, _):
            mesh.main([
                "plan", "--dynamic", "--run", str(run), "--name", "dyn-test",
                "--coordinator-id", "coord-a", "--coordinator-state-dir", str(tmp / "cstate"),
                "--chunkstore-id", "cs-a", "--chunkstore-data-dir", str(tmp / "csdata"),
                "--chunkstore-s3-bucket", "ck-test-chunks",
                "--proxy", "edge-1", "--proxy", "edge-2",
                "--active-sims", "3", "--standby-sims", "2",
                "--base-cell-shift", "4", "--max-players", "150",
                "--max-loaded-chunks", "1024", "--target-mspt", "32.5",
                "--local-port", "26000",
            ])
        check("dyn-test (dynamic):" in out.getvalue() and "s3=ck-test-chunks" in out.getvalue(), f"plan summary: {out.getvalue()}")
        plan = mesh.load(run)
        cluster = json.loads((run / "cluster.json").read_text())
        check(mesh.is_dynamic(plan) and plan["topology"] == "dynamic" and plan["local"] is True, "dynamic local flags")
        equal((plan["coordinator"]["id"], plan["coordinator"]["port"], plan["coordinator"]["state_dir"], plan["coordinator"]["base_cell_shift"]),
              ("coord-a", 26000, str(tmp / "cstate"), 4), "coordinator node")
        equal((plan["chunkstore"]["id"], plan["chunkstore"]["port"], plan["chunkstore"]["data_dir"], plan["chunkstore"]["s3_bucket"]),
              ("cs-a", 26010, str(tmp / "csdata"), "ck-test-chunks"), "chunkstore node")
        equal([p["id"] for p in plan["proxies"]], ["edge-1", "edge-2"], "two proxies")
        equal([s["id"] for s in plan["sim_pool"]["active"]], ["sim-1", "sim-2", "sim-3"], "three active sims")
        equal([s["id"] for s in plan["sim_pool"]["standby"]], ["standby-1", "standby-2"], "two standby sims")
        equal((plan["sim_pool"]["base_cell_shift"], plan["sim_pool"]["max_players"],
               plan["sim_pool"]["max_loaded_chunks"], plan["sim_pool"]["target_mspt"], plan["cell"]),
              (4, 150, 1024, 32.5, 16), "sim pool policy and cell size (1 << 4 = 16 chunks)")
        # All local ports distinct
        ports = [plan["coordinator"]["port"], plan["chunkstore"]["port"]] + [s["port"] for s in plan["servers"]]
        equal(len(ports), len(set(ports)), f"all local ports distinct: {ports}")
        # cluster.json reflects all roles and active cell ranges
        equal((cluster["topology"], cluster["base_cell_shift"], cluster["coordinator"]["id"], cluster["chunkstore"]["s3_bucket"]),
              ("dynamic", 4, "coord-a", "ck-test-chunks"), "cluster.json dynamic metadata")
        equal(len(cluster["proxies"]), 2, "cluster.json proxies")
        equal(len(cluster["servers"]), 5, "cluster.json active + standby sims")
        check(len(cluster["servers"][0]["ranges"]) == 1 and len(cluster["servers"][0]["cells"]) == 1, "active sim has initial range & cell")
        equal((cluster["servers"][3]["pool_state"], cluster["servers"][3]["ranges"]), ("standby", []), "standby sim has empty ranges")

        # layout works on dynamic plans (text and --json)
        with quiet() as (lout, _):
            mesh.main(["layout", "--run", str(run)])
        check("coord-a" in lout.getvalue() and "cs-a" in lout.getvalue() and "edge-1" in lout.getvalue() and "warm standby" in lout.getvalue(),
              f"dynamic layout text: {lout.getvalue()}")
        with quiet() as (jout, _):
            mesh.main(["layout", "--run", str(run), "--json"])
        jdata = json.loads(jout.getvalue())
        equal((jdata["topology"], len(jdata["proxies"]), len(jdata["sim_pool"]["active"]), len(jdata["sim_pool"]["standby"])),
              ("dynamic", 2, 3, 2), "dynamic layout --json")

        # Remote dynamic plan with --hosts and explicit --proxy host:port
        hosts = tmp / "hosts.txt"
        hosts.write_text("\n".join([
            "vm-coord 192.0.2.1 100.64.0.1",
            "vm-cs 192.0.2.2 100.64.0.2",
            "vm-p1 192.0.2.3 100.64.0.3",
            "vm-s1 192.0.2.4 100.64.0.4",
            "vm-s2 192.0.2.5 100.64.0.5",
            "vm-sb1 192.0.2.6 100.64.0.6",
        ]) + "\n")
        rem = tmp / "dyn-remote"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(rem), "--hosts", str(hosts),
                       "--proxy", "p1", "--proxy", "p2=192.0.2.99:25566@100.64.0.99",
                       "--active-sims", "2", "--standby-sims", "1"])
        rplan = mesh.load(rem)
        equal((rplan["local"], rplan["coordinator"]["ssh"], rplan["chunkstore"]["ssh"],
               rplan["proxies"][0]["host"], rplan["proxies"][1]["host"], rplan["proxies"][1]["port"], rplan["proxies"][1]["ssh"],
               rplan["sims"][0]["vm"], rplan["sims"][2]["pool_state"]),
              (False, "100.64.0.1", "100.64.0.2", "192.0.2.3", "192.0.2.99", 25566, "100.64.0.99", "vm-s1", "standby"),
              "remote dynamic host placement and explicit proxy endpoint")

        # Validation guards
        check("base-cell-shift" in str(exits(mesh.main, ["plan", "--dynamic", "--run", str(tmp / "bad1"), "--base-cell-shift", "11"])),
              "invalid base_cell_shift refused")
        check("at least 1 proxy" in str(exits(mesh.main, ["plan", "--dynamic", "--run", str(tmp / "bad2"), "--proxies", "0"])),
              "0 proxies refused")
        check("needs 6" in str(exits(mesh.main, ["plan", "--dynamic", "--run", str(tmp / "bad3"), "--hosts", str(hosts),
                                                  "--proxies", "2", "--active-sims", "3", "--standby-sims", "1"])) or
              "names 6 hosts" in str(exits(mesh.main, ["plan", "--dynamic", "--run", str(tmp / "bad3"), "--hosts", str(hosts),
                                                        "--proxies", "2", "--active-sims", "3", "--standby-sims", "1"])),
              "too few hosts refused")
        check("--cols and --rows are required" in str(exits(mesh.main, ["plan", "--run", str(tmp / "bad4")])),
              "fixed-grid plan still requires --cols and --rows")


def test_dynamic_payload():
    """payload --dynamic: packages server, coordinator, chunkstore jars, proxy config, sim config, and per-node configs."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        run = tmp / "dyn"
        with quiet():
            mesh.main([
                "plan", "--dynamic", "--run", str(run), "--name", "dyn-pay",
                "--proxy", "proxy-1", "--proxy", "proxy-2",
                "--active-sims", "2", "--standby-sims", "1",
                "--base-cell-shift", "5", "--max-players", "180",
                "--max-loaded-chunks", "1600", "--target-mspt", "30",
            ])
        (tmp / "api.jar").write_bytes(b"fabric-api")
        (tmp / "launch.jar").write_bytes(b"fabric-launch")
        (tmp / "coord.jar").write_bytes(b"coordinator-jar-bytes")
        (tmp / "cs.jar").write_bytes(b"chunkstore-jar-bytes")
        mod = fake_jar(tmp / "mod.jar", fleet_config=True, fake_fleet=True, locator=True)
        base = ["payload", "--dynamic", "--run", str(run), "--mod-jar", str(mod),
                "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"),
                "--bots", "10", "--fake"]

        # Missing coordinator/chunkstore jars refused
        check("--coordinator-jar is required" in str(exits(mesh.main, base + ["--chunkstore-jar", str(tmp / "cs.jar")])),
              "missing --coordinator-jar refused")
        check("--chunkstore-jar is required" in str(exits(mesh.main, base + ["--coordinator-jar", str(tmp / "coord.jar")])),
              "missing --chunkstore-jar refused")
        # --dynamic on a fixed-grid plan refused
        fixed_run, _ = local_mesh(tmp / "fixed")
        check("requires a dynamic plan" in str(exits(mesh.main, [
            "payload", "--dynamic", "--run", str(fixed_run), "--mod-jar", str(mod),
            "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"),
            "--coordinator-jar", str(tmp / "coord.jar"), "--chunkstore-jar", str(tmp / "cs.jar"), "--fake",
        ])), "--dynamic refused on fixed-grid plan")

        with quiet():
            mesh.main(base + ["--coordinator-jar", str(tmp / "coord.jar"), "--chunkstore-jar", str(tmp / "cs.jar"),
                              "--coordinator-xmx", "512M", "--chunkstore-xmx", "1536M", "--proxy-xmx", "768M"])
        pay = run / "payload"
        check((pay / "mods" / "crowdycraft-server.jar").is_file(), "server mod jar packaged")
        check((pay / "coordinator" / "crowdycraft-coordinator.jar").read_bytes() == b"coordinator-jar-bytes", "coordinator jar packaged")
        check((pay / "chunkstore" / "crowdycraft-chunkstore.jar").read_bytes() == b"chunkstore-jar-bytes", "chunkstore jar packaged")

        proxy_cfg = json.loads((pay / "config" / "crowdedkingdoms-proxy.json").read_text())
        sim_cfg = json.loads((pay / "config" / "crowdedkingdoms-sim.json").read_text())
        equal((proxy_cfg["cluster"]["role"], proxy_cfg["cluster"]["coordinator"], proxy_cfg["cluster"]["coordinatorId"],
               proxy_cfg["cluster"]["fleetSession"], "chunkStore" in proxy_cfg["cluster"]),
              ("proxy", "127.0.0.1:25700", "coord-1", False, False), "proxy config role, coordinator, no fleet session, no chunkStore")
        equal((sim_cfg["cluster"]["role"], sim_cfg["cluster"]["coordinator"], sim_cfg["cluster"]["chunkStore"],
               sim_cfg["cluster"]["baseCellShift"], sim_cfg["cluster"]["maxPlayers"],
               sim_cfg["cluster"]["maxLoadedChunks"], sim_cfg["cluster"]["targetMspt"]),
              ("sim", "127.0.0.1:25700", "127.0.0.1:25710", 5, 180, 1600, 30.0), "sim config role, coordinator, chunkStore, and pool policy")

        # Per-node configs exist for every proxy and sim
        for nid, want_role in (("proxy-1", "proxy"), ("proxy-2", "proxy"), ("sim-1", "sim"), ("sim-2", "sim"), ("standby-1", "sim")):
            ncfg = json.loads((pay / "config" / "nodes" / f"{nid}.json").read_text())
            equal((ncfg["cluster"]["role"], ncfg["cluster"]["serverId"]), (want_role, nid), f"node config for {nid}")
        equal(json.loads((pay / "config" / "nodes" / "standby-1.json").read_text())["cluster"]["poolState"], "standby", "standby poolState")

        # payload.tar contains all jars and configs
        tar_list = subprocess.run(["tar", "-tf", str(run / "payload.tar")], capture_output=True, text=True, check=True).stdout
        for member in ("coordinator/crowdycraft-coordinator.jar", "chunkstore/crowdycraft-chunkstore.jar",
                       "config/crowdedkingdoms-proxy.json", "config/crowdedkingdoms-sim.json", "config/nodes/proxy-1.json"):
            check(member in tar_list, f"{member} in payload.tar")

        record = mesh.run_record(run)
        equal((record["mesh"]["topology"], record["mesh"]["proxies"], record["mesh"]["activeSims"], record["mesh"]["standbySims"],
               record["coordinatorJar"]["file"], record["chunkstoreJar"]["file"]),
              ("dynamic", 2, 2, 1, "coord.jar", "cs.jar"), "run.json records dynamic topology and jar digests")
        check("CROWDY" not in json.dumps(record) and "secret" not in json.dumps(record).lower(), "no secret in run.json")


def test_dynamic_up_down():
    """Dynamic up/down dependency order (Coordinator -> Chunk Store -> Sim Pool -> Proxies, and reverse for down)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        hosts = tmp / "hosts.txt"
        hosts.write_text("\n".join([
            "vm-coord 192.0.2.1 100.64.0.1",
            "vm-cs 192.0.2.2 100.64.0.2",
            "vm-p1 192.0.2.3 100.64.0.3",
            "vm-s1 192.0.2.4 100.64.0.4",
            "vm-sb1 192.0.2.5 100.64.0.5",
        ]) + "\n")
        run = tmp / "dyn-rem"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(run), "--hosts", str(hosts),
                       "--chunkstore-s3-bucket", "ck-bucket", "--proxy", "proxy-1", "--active-sims", "1", "--standby-sims", "1"])
        plan = mesh.load(run)
        equal([stage for stage, _ in mesh.dynamic_start_stages(plan)], ["coordinator", "chunkstore", "sim", "proxy"],
              "start stages strictly Coordinator -> Chunk Store -> Sim Pool -> Proxies")
        equal([stage for stage, _ in mesh.dynamic_stop_stages(plan)], ["proxy", "sim", "chunkstore", "coordinator"],
              "stop stages strictly Proxies -> Sim Pool -> Chunk Store -> Coordinator")

        # Build a dynamic payload and test remote up/down via mocked Tailscale SSH
        (tmp / "api.jar").write_bytes(b"a")
        (tmp / "launch.jar").write_bytes(b"l")
        (tmp / "coord.jar").write_bytes(b"c")
        (tmp / "cs.jar").write_bytes(b"s")
        mod = fake_jar(tmp / "mod.jar", fleet_config=True, fake_fleet=True, locator=True)
        with quiet():
            mesh.main(["payload", "--dynamic", "--run", str(run), "--mod-jar", str(mod),
                       "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"),
                       "--coordinator-jar", str(tmp / "coord.jar"), "--chunkstore-jar", str(tmp / "cs.jar"), "--fake"])

        up_order, up_scripts = [], {}
        down_order, down_cmds = [], {}
        kept_ssh = mesh.ssh

        def fake_up_ssh(node, command, timeout=120, input=None):
            up_order.append((node["role"], node["id"]))
            up_scripts[node["id"]] = input or command
            return "started\n"

        def fake_down_ssh(node, command, timeout=120, input=None):
            down_order.append((node["role"], node["id"]))
            down_cmds[node["id"]] = command
            return "stopped\n"

        # Test remote up (--restart-only skips tar subprocess so SSH mock captures everything cleanly)
        mesh.ssh = fake_up_ssh
        try:
            with quiet() as (out, _):
                mesh.main(["up", "--run", str(run), "--restart-only"])
        finally:
            mesh.ssh = kept_ssh

        role_seq = [r for r, _ in up_order]
        equal(role_seq, ["coordinator", "chunkstore", "sim", "sim", "proxy"], f"remote up executed in dependency order: {up_order}")
        check("EnvironmentFile=/opt/mc-mesh/coord-1/crowdy.env" in up_scripts["coord-1"]
              and "--base-shift 5" in up_scripts["coord-1"] and "CROWDY_CLUSTER_SECRET" not in up_scripts["coord-1"],
              "coordinator unit uses EnvironmentFile and --base-shift without secret in ExecStart")
        check("EnvironmentFile=/opt/mc-mesh/chunkstore-1/crowdy.env" in up_scripts["chunkstore-1"]
              and "--s3-bucket ck-bucket" in up_scripts["chunkstore-1"],
              "chunkstore unit uses EnvironmentFile and --s3-bucket")
        check("-Dcrowdedkingdoms.server.clusterRole=sim" in up_scripts["sim-1"]
              and "-Dcrowdedkingdoms.server.chunkStore=192.0.2.2:25710" in up_scripts["sim-1"]
              and "cp config/nodes/sim-1.json config/crowdedkingdoms-server.json" in up_scripts["sim-1"],
              "sim unit passes clusterRole=sim, chunkStore, and installs node config")
        check("-Dcrowdedkingdoms.server.role=proxy" in up_scripts["proxy-1"]
              and "-Dcrowdedkingdoms.server.clusterRole=proxy" in up_scripts["proxy-1"]
              and "-Dcrowdedkingdoms.server.coordinator=192.0.2.1:25700" in up_scripts["proxy-1"]
              and "cp config/nodes/proxy-1.json config/crowdedkingdoms-server.json" in up_scripts["proxy-1"],
              "proxy unit passes role=proxy, coordinator, and installs proxy node config")

        # Test remote down in reverse dependency order
        mesh.ssh = fake_down_ssh
        try:
            with quiet() as (out, _):
                mesh.main(["down", "--run", str(run), "--wait", "20"])
        finally:
            mesh.ssh = kept_ssh
        equal([r for r, _ in down_order], ["proxy", "sim", "sim", "chunkstore", "coordinator"],
              f"remote down executed in reverse dependency order: {down_order}")
        check("console stop" in down_cmds["proxy-1"] and "console stop" in down_cmds["sim-1"], "proxies and sims get console stop")
        check("console stop" not in down_cmds["coord-1"] and "console stop" not in down_cmds["chunkstore-1"]
              and "systemctl stop mc-mesh-coord-1" in down_cmds["coord-1"], "coordinator and chunkstore stop via systemd directly")

        # Test local dynamic up AND down with a stub `java` on PATH:
        # verifies Coordinator -> Chunk Store -> Sim Pool -> Proxies startup order, env secret delivery (never argv),
        # node config installation, and reverse shutdown order (Proxies -> Sim Pool -> Chunk Store -> Coordinator).
        lrun = tmp / "dyn-loc"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(lrun), "--proxy", "proxy-1", "--active-sims", "1", "--standby-sims", "0",
                       "--local-port", "26200"])
        with quiet():
            mesh.main(["payload", "--dynamic", "--run", str(lrun), "--mod-jar", str(mod),
                       "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"),
                       "--coordinator-jar", str(tmp / "coord.jar"), "--chunkstore-jar", str(tmp / "cs.jar"), "--fake"])
        lplan = mesh.load(lrun)
        start_log = tmp / "start_order.log"
        stop_log = tmp / "stop_order.log"
        env_log = tmp / "env_check.log"
        fake_bin = tmp / "fakebin"
        fake_bin.mkdir()
        fake_java = fake_bin / "java"
        fake_java.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, sys, time\n"
            "argv = ' '.join(sys.argv[1:])\n"
            "if 'crowdycraft-coordinator.jar' in argv:\n"
            "    role = 'coordinator'\n"
            "    print('CrowdyCraft Coordinator listening on 127.0.0.1:26200', flush=True)\n"
            "elif 'crowdycraft-chunkstore.jar' in argv:\n"
            "    role = 'chunkstore'\n"
            "    print('CrowdyCraft ChunkStore listening on 127.0.0.1:26210', flush=True)\n"
            "elif 'clusterRole=proxy' in argv:\n"
            "    role = 'proxy'\n"
            "    print('[12:00:00] [Server thread/INFO]: Done (0.1s)!', flush=True)\n"
            "    print(\"[12:00:01] [Server thread/INFO]: Crowded Kingdoms proxy 'proxy-1': active\", flush=True)\n"
            "else:\n"
            "    role = 'sim'\n"
            "    print('[12:00:00] [Server thread/INFO]: Done (0.1s)!', flush=True)\n"
            "    print('[12:00:01] [Server thread/INFO]: Crowded Kingdoms meter: tps=20.0 msptAvg=1.0 msptP95=1.5 msptMax=2.0 players=0 links=0 heapMB=200', flush=True)\n"
            f"open({str(start_log)!r}, 'a').write(role + '\\n')\n"
            f"open({str(env_log)!r}, 'a').write(f'{{role}}:env={{bool(os.environ.get(\"CROWDY_CLUSTER_SECRET\"))}}:argv={{\"CROWDY_CLUSTER_SECRET\" in argv}}\\n')\n"
            "def h(s, f):\n"
            f"    open({str(stop_log)!r}, 'a').write(role + '\\n')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, h)\n"
            "while True: time.sleep(0.1)\n"
        )
        fake_java.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        old_popen = subprocess.Popen
        spawned = []

        def tracked_popen(*pargs, **pkwargs):
            proc = old_popen(*pargs, **pkwargs)
            if pargs and isinstance(pargs[0], list) and pargs[0] and pargs[0][0] == "java":
                spawned.append(proc)
                threading.Thread(target=proc.wait, daemon=True).start()
            return proc

        os.environ["PATH"] = f"{fake_bin}:{old_path}"
        subprocess.Popen = tracked_popen
        try:
            with quiet():
                mesh.main(["up", "--run", str(lrun)])
            equal(start_log.read_text().splitlines(), ["coordinator", "chunkstore", "sim", "proxy"],
                  "local dynamic up started roles in dependency order")
            env_lines = set(env_log.read_text().splitlines())
            check("coordinator:env=True:argv=False" in env_lines and "chunkstore:env=True:argv=False" in env_lines,
                  f"coordinator and chunkstore receive CROWDY_CLUSTER_SECRET via env, never argv: {env_lines}")
            # Verify each local MC node received its own role config in config/crowdedkingdoms-server.json
            sim_installed = json.loads((mesh.local_folder(lrun, lplan["sims"][0]) / "config" / "crowdedkingdoms-server.json").read_text())
            proxy_installed = json.loads((mesh.local_folder(lrun, lplan["proxies"][0]) / "config" / "crowdedkingdoms-server.json").read_text())
            equal((sim_installed["cluster"]["role"], proxy_installed["cluster"]["role"]), ("sim", "proxy"),
                  "local dynamic up installs role-specific configs for sim and proxy")
            with quiet():
                mesh.main(["down", "--run", str(lrun), "--wait", "5"])
            for p in spawned:
                p.wait(timeout=5)
            equal(stop_log.read_text().splitlines(), ["proxy", "sim", "chunkstore", "coordinator"],
                  "local dynamic down terminated roles in reverse dependency order")
        finally:
            subprocess.Popen = old_popen
            os.environ["PATH"] = old_path
            for p in spawned:
                if p.poll() is None:
                    p.kill()


def test_dynamic_watch():
    """watch displays dynamic mesh telemetry (active cells, standby count, loaded chunks/sim, commit p99, STALE_EPOCH, proxy clients)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        run = tmp / "dyn-watch"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(run), "--proxy", "proxy-1", "--proxy", "proxy-2",
                       "--active-sims", "2", "--standby-sims", "1"])
        plan = mesh.load(run)
        for node in mesh.dynamic_nodes(plan):
            mesh.local_folder(run, node).mkdir(parents=True, exist_ok=True)
        (mesh.local_folder(run, plan["coordinator"]) / "server.log").write_text(
            "[12:00:05] [coord/INFO]: Crowded Kingdoms coordinator: activeCells=6 standbySims=1 cellMigrations=2 cutoverMs=18.4 staleEpochCount=0\n"
        )
        (mesh.local_folder(run, plan["chunkstore"]) / "server.log").write_text(
            "[12:00:06] [cs/INFO]: Crowded Kingdoms chunkstore: commitP99Ms=4.7 staleEpochCount=0\n"
        )
        (mesh.local_folder(run, plan["sims"][0]) / "server.log").write_text(
            meter(tps=20.0, p95=12.0, players=45, feat=late(kept={"chunksNow": 410}), at="12:00:10") + "\n"
        )
        (mesh.local_folder(run, plan["sims"][1]) / "server.log").write_text(
            meter(tps=19.9, p95=14.0, players=55, feat=late(kept={"chunksNow": 520}), at="12:00:10") + "\n"
        )
        (mesh.local_folder(run, plan["sims"][2]) / "server.log").write_text(
            meter(tps=20.0, p95=2.0, players=0, feat=late(kept={"chunksNow": 0}), at="12:00:10") + "\n"
        )
        (mesh.local_folder(run, plan["proxies"][0]) / "server.log").write_text(
            meter(tps=20.0, p95=1.5, players=60, at="12:00:10") + "\n"
        )
        (mesh.local_folder(run, plan["proxies"][1]) / "server.log").write_text(
            "[12:00:10] [Server thread/INFO]: Crowded Kingdoms proxy 'proxy-2': connectedClients=40\n"
        )

        one = mesh.sample(run, plan)
        dyn = one["dynamic"]
        equal((dyn["activeCells"], dyn["standbySims"], dyn["loadedChunks"]["total"], dyn["loadedChunks"]["perSim"],
               dyn["chunkStoreCommitP99Ms"], dyn["staleEpochCount"], dyn["cellMigrations"], dyn["cutoverMsMax"],
               dyn["proxyConnectedClients"]["total"], dyn["proxyConnectedClients"]["perProxy"]),
              (6, 1, 930, {"sim-1": 410, "sim-2": 520, "standby-1": 0}, 4.7, 0, 2, 18.4, 100, {"proxy-1": 60, "proxy-2": 40}),
              "Sampler extracts all dynamic telemetry fields")

        with quiet() as (out, _):
            mesh.main(["watch", "--run", str(run)])
        text = out.getvalue()
        check("activeCells=6" in text and "standbySims=1" in text and "proxyClients=100" in text
              and "loadedChunks=930" in text and "sim-1=410" in text and "sim-2=520" in text
              and "commitP99=4.7 ms" in text and "STALE_EPOCH=0" in text and "FAILURE" not in text,
              f"watch prints healthy dynamic telemetry:\n{text}")

        # Inject a STALE_EPOCH error in chunkstore log -> watch flags FAILURE
        with open(mesh.local_folder(run, plan["chunkstore"]) / "server.log", "a") as f:
            f.write("[12:00:15] [cs/WARN]: Crowded Kingdoms chunkstore: rejected PutChunk from sim-1: STALE_EPOCH (current=4)\n")
        with quiet() as (out2, _):
            mesh.main(["watch", "--run", str(run)])
        check("STALE_EPOCH=1 [FAILURE: STALE_EPOCH > 0]" in out2.getvalue(),
              f"watch highlights STALE_EPOCH failure:\n{out2.getvalue()}")


def test_holdlog_dynamic():
    """holdlog parses dynamic meshing metrics and fails (exit 1) whenever staleEpochCount > 0."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        run = tmp / "dyn-hold"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(run), "--proxy", "proxy-1", "--active-sims", "2", "--standby-sims", "1"])
        grid = mesh.load(run)
        logs = tmp / "logs"
        logs.mkdir()
        (logs / "coord-1.log").write_text("\n".join([
            "[11:55:00] [coord/WARN]: out-of-window STALE_EPOCH ignored",
            "[12:00:00] [coord/INFO]: Crowded Kingdoms coordinator: activeCells=4 standbySims=1 cellMigrations=0 staleEpochCount=0",
            "[12:00:10] [coord/INFO]: Crowded Kingdoms coordinator: migrated cell (0,0) sim-1 -> sim-2 in 14.5 ms",
            "[12:00:20] [coord/INFO]: Crowded Kingdoms coordinator: cell migration completed cell=(1,0) cutoverMs=22.0",
            "[12:00:30] [coord/INFO]: Crowded Kingdoms coordinator: activeCells=6 standbySims=0 cellMigrations=2 staleEpochCount=0",
        ]) + "\n")
        (logs / "chunkstore-1.log").write_text("\n".join([
            "[12:00:05] [cs/INFO]: Crowded Kingdoms chunkstore: commitP99Ms=3.4 staleEpochCount=0",
            "[12:00:25] [cs/INFO]: Crowded Kingdoms chunkstore: commitP99Ms=5.8 staleEpochCount=0",
        ]) + "\n")
        (logs / "sim-1.log").write_text("\n".join([
            meter(at="12:00:00", players=40, feat=late(kept={"chunksNow": 350})),
            meter(at="12:00:10", players=42, feat=late(kept={"chunksNow": 380})),
        ]) + "\n")
        (logs / "sim-2.log").write_text("\n".join([
            meter(at="12:00:00", players=38, feat=late(kept={"chunksNow": 420})),
            meter(at="12:00:10", players=40, feat=late(kept={"chunksNow": 460})),
        ]) + "\n")
        (logs / "standby-1.log").write_text(meter(at="12:00:00", players=0, feat=late(kept={"chunksNow": 0})) + "\n")
        (logs / "proxy-1.log").write_text(meter(at="12:00:10", players=82) + "\n")

        dyn = holdlog.dynamic_metrics(grid, logs, "12:00:00", "12:00:59")
        equal((dyn["present"], dyn["activeCells"], dyn["activeCellsMax"], dyn["standbySims"], dyn["standbySimsMin"],
               dyn["loadedChunks"], dyn["loadedChunksTotal"], dyn["loadedChunksMax"],
               dyn["cellMigrations"], dyn["cutoverMs"], dyn["cutoverMsMax"],
               dyn["chunkStoreCommitP99Ms"], dyn["staleEpochCount"], dyn["proxyConnectedClientsTotal"], dyn["failed"]),
              (True, 6, 6, 0, 0, {"sim-1": 380, "sim-2": 460, "standby-1": 0}, 840, 460,
               2, [14.5, 22.0], 22.0, 5.8, 0, 82, False),
              "healthy dynamic window metrics (out-of-window STALE_EPOCH excluded, staleEpochCount=0 not miscounted)")

        out_json = tmp / "report.json"
        with quiet() as (out, err):
            rc = holdlog.main(["--run", str(run), "--logs", str(logs), "--from", "12:00:00", "--to", "12:00:59", "--json", str(out_json)])
        equal(rc, 0, f"healthy dynamic holdlog exits 0: {err.getvalue()}")
        md = out.getvalue()
        check("### Dynamic meshing" in md and "**activeCells**: 6" in md and "**standbySims**: 0" in md
              and "**loadedChunks**: total 840" in md and "**cellMigrations**: 2" in md
              and "**cutoverMs**: 2 sample(s)" in md and "**chunkStoreCommitP99Ms**: 5.8 ms" in md
              and "**STALE_EPOCH count (`staleEpochCount`)**: 0 (PASS)" in md,
              f"dynamic markdown report:\n{md[md.find('### Dynamic'):]}")
        jdata = json.loads(out_json.read_text())
        equal((jdata["dynamic"]["staleEpochCount"], jdata["dynamic"]["failed"], jdata["dynamic"]["chunkStoreCommitP99Ms"]),
              (0, False, 5.8), "holdlog --json includes dynamic metrics")

        # Now inject a STALE_EPOCH inside the window -> holdlog MUST flag failure and exit 1!
        with open(logs / "chunkstore-1.log", "a") as f:
            f.write("[12:00:28] [cs/ERROR]: BatchPut rejected for sim-1 (0,0): PutStatus.STALE_EPOCH expected=5 got=4\n")
            f.write("[12:00:29] [cs/ERROR]: PutChunk rejected for sim-1 (0,1): STALE_EPOCH expected=5 got=4\n")
        dyn_bad = holdlog.dynamic_metrics(grid, logs, "12:00:00", "12:00:59")
        equal((dyn_bad["staleEpochCount"], dyn_bad["failed"], dyn_bad["staleEpochBySource"]),
              (2, True, {"chunkstore-1": 2}), "staleEpochCount > 0 sets failed=True and attributes source")
        with quiet() as (out_bad, err_bad):
            rc_bad = holdlog.main(["--run", str(run), "--logs", str(logs), "--from", "12:00:00", "--to", "12:00:59"])
        equal(rc_bad, 1, "holdlog exits 1 when staleEpochCount > 0")
        check("FAILURE: STALE_EPOCH count (`staleEpochCount`): 2 (must be 0; chunkstore-1 2)" in out_bad.getvalue()
              and "holdlog: FAILURE: STALE_EPOCH violation: staleEpochCount=2" in err_bad.getvalue(),
              f"holdlog flags STALE_EPOCH failure in report and stderr:\n{out_bad.getvalue()[-600:]}\nERR:{err_bad.getvalue()}")


def test_dynamic_multishard_plan_and_payload():
    """Multi-shard ChunkStore planning (--chunkstores N and repeatable --chunkstore), ports, ordered CSV, WAL CLI flags, and validation."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)

        # 1) Local 4-shard plan via --chunkstores 4 with WAL CLI flags + S3 bucket
        run4 = tmp / "dyn-local-4"
        with quiet() as (out, _):
            mesh.main([
                "plan", "--dynamic", "--run", str(run4), "--name", "shard4",
                "--chunkstores", "4",
                "--chunkstore-s3-bucket", "ck-shards",
                "--wal-checkpoint-interval-ms", "15000",
                "--wal-soft-limit-mb", "64",
                "--wal-hard-limit-mb", "256",
                "--proxy", "proxy-1", "--active-sims", "2", "--standby-sims", "1",
                "--local-port", "26000",
            ])
        check("4 chunkstores" in out.getvalue() and "chunkstore-1=127.0.0.1:26010" in out.getvalue(),
              f"4-shard plan summary: {out.getvalue()}")
        plan4 = mesh.load(run4)
        cluster4 = json.loads((run4 / "cluster.json").read_text())

        equal([c["id"] for c in plan4["chunkstores"]], ["chunkstore-1", "chunkstore-2", "chunkstore-3", "chunkstore-4"],
              "4 deterministic shard IDs")
        equal(plan4["chunkstore"], plan4["chunkstores"][0], "legacy chunkstore alias points to first shard")
        equal([(c["port"], c["control_port"]) for c in plan4["chunkstores"]],
              [(26010, 26011), (26012, 26013), (26014, 26015), (26016, 26017)],
              "deterministic non-overlapping data (+2*i) and control (+1) ports")
        all_ports = (
            [plan4["coordinator"]["port"]]
            + [p for c in plan4["chunkstores"] for p in (c["port"], c["control_port"])]
            + [p for s in plan4["servers"] for p in (s["port"], s["link"])]
        )
        equal(len(all_ports), len(set(all_ports)), f"all local ports strictly unique: {all_ports}")

        want_ctrl_csv = (
            "chunkstore-1=127.0.0.1:26011,chunkstore-2=127.0.0.1:26013,"
            "chunkstore-3=127.0.0.1:26015,chunkstore-4=127.0.0.1:26017"
        )
        want_data_csv = (
            "chunkstore-1=127.0.0.1:26010,chunkstore-2=127.0.0.1:26012,"
            "chunkstore-3=127.0.0.1:26014,chunkstore-4=127.0.0.1:26016"
        )
        equal(plan4["coordinator"]["chunkstore_control"], want_ctrl_csv, "coordinator ordered control CSV")
        equal(cluster4["chunkstore"]["address"], want_data_csv, "cluster.json chunkstore.address ordered data CSV")
        equal(len(cluster4["chunkstores"]), 4, "cluster.json chunkstores lists all 4 shards")
        equal((cluster4["chunkstores"][2]["id"], cluster4["chunkstores"][2]["host"], cluster4["chunkstores"][2]["port"],
               cluster4["chunkstores"][2]["control_port"], cluster4["chunkstores"][2]["s3_bucket"],
               cluster4["chunkstores"][2]["wal_checkpoint_interval_ms"],
               cluster4["chunkstores"][2]["wal_soft_limit_mb"], cluster4["chunkstores"][2]["wal_hard_limit_mb"]),
              ("chunkstore-3", "127.0.0.1", 26014, 26015, "ck-shards", 15000, 64, 256),
              "cluster.json shard entry includes ports, s3_bucket, and WAL flags")

        # Coordinator JVM args pass ordered CSV without conflicting --chunkstore-id
        coord_argv = mesh.coordinator_java_args({"coordinatorXmx": "1G"}, "/opt/c", plan4["coordinator"])
        check("--chunkstore-control" in coord_argv and coord_argv[coord_argv.index("--chunkstore-control") + 1] == want_ctrl_csv
              and "--chunkstore-id" not in coord_argv,
              f"coordinator args pass multi-shard CSV without conflicting --chunkstore-id: {coord_argv}")

        # ChunkStore JVM args forward WAL CLI flags
        cs_argv = mesh.chunkstore_java_args({"chunkstoreXmx": "2G"}, "/opt/cs", plan4["chunkstores"][1])
        check("--wal-checkpoint-interval-ms" in cs_argv and cs_argv[cs_argv.index("--wal-checkpoint-interval-ms") + 1] == "15000"
              and "--wal-soft-limit-mb" in cs_argv and cs_argv[cs_argv.index("--wal-soft-limit-mb") + 1] == "64"
              and "--wal-hard-limit-mb" in cs_argv and cs_argv[cs_argv.index("--wal-hard-limit-mb") + 1] == "256",
              f"chunkstore_java_args forwards WAL flags: {cs_argv}")

        # Layout lists all 4 shards (text and JSON)
        with quiet() as (lout, _):
            mesh.main(["layout", "--run", str(run4)])
        for sid in ("chunkstore-1", "chunkstore-2", "chunkstore-3", "chunkstore-4"):
            check(sid in lout.getvalue(), f"layout text contains {sid}")
        with quiet() as (ljout, _):
            mesh.main(["layout", "--run", str(run4), "--json"])
        equal(len(json.loads(ljout.getvalue())["chunkstores"]), 4, "layout --json exposes all 4 chunkstores")

        # Local 8-shard plan shifts proxy/sim ports past 2*8 so ports never overlap even for N > 5
        run8 = tmp / "dyn-local-8"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(run8), "--chunkstores", "8", "--local-port", "27000"])
        plan8 = mesh.load(run8)
        ports8 = (
            [plan8["coordinator"]["port"]]
            + [p for c in plan8["chunkstores"] for p in (c["port"], c["control_port"])]
            + [p for s in plan8["servers"] for p in (s["port"], s["link"])]
        )
        equal(len(ports8), len(set(ports8)), f"8-shard local ports strictly non-overlapping: {ports8}")

        # 2) Remote repeatable --chunkstore with explicit id=host:port@ssh + payload verification
        hosts = tmp / "hosts.txt"
        hosts.write_text("\n".join([
            "vm-coord 192.0.2.1 100.64.0.1",
            "vm-p1 192.0.2.3 100.64.0.3",
            "vm-s1 192.0.2.4 100.64.0.4",
            "vm-s2 192.0.2.5 100.64.0.5",
        ]) + "\n")
        rem = tmp / "dyn-rem-2"
        with quiet():
            mesh.main([
                "plan", "--dynamic", "--run", str(rem), "--hosts", str(hosts),
                "--chunkstore", "cs-1=192.0.2.10:25710@100.64.0.10",
                "--chunkstore", "cs-2=192.0.2.11:25712@100.64.0.11",
                "--wal-checkpoint-interval-ms", "20000",
                "--wal-soft-limit-mb", "32",
                "--wal-hard-limit-mb", "128",
                "--proxy", "proxy-1", "--active-sims", "2", "--standby-sims", "0",
            ])
        rplan = mesh.load(rem)
        rcluster = json.loads((rem / "cluster.json").read_text())
        equal(rplan["local"], False, "remote multi-shard plan local=False")
        equal([(c["id"], c["host"], c["port"], c["control_port"], c["ssh"]) for c in rplan["chunkstores"]],
              [("cs-1", "192.0.2.10", 25710, 25711, "100.64.0.10"),
               ("cs-2", "192.0.2.11", 25712, 25713, "100.64.0.11")],
              "repeatable --chunkstore parses id, host, port, control_port, and ssh")
        equal(rplan["coordinator"]["chunkstore_control"], "cs-1=192.0.2.10:25711,cs-2=192.0.2.11:25713",
              "remote coordinator ordered control CSV")
        equal(rcluster["chunkstore"]["address"], "cs-1=192.0.2.10:25710,cs-2=192.0.2.11:25712",
              "remote cluster.json ordered data CSV")
        equal([c["ssh"] for c in rcluster["chunkstores"]], ["100.64.0.10", "100.64.0.11"],
              "remote cluster.json chunkstores carries ssh")

        # Payload packages ordered data CSV into sim config & node configs
        (tmp / "api.jar").write_bytes(b"a")
        (tmp / "launch.jar").write_bytes(b"l")
        (tmp / "coord.jar").write_bytes(b"c")
        (tmp / "cs.jar").write_bytes(b"s")
        mod = fake_jar(tmp / "mod.jar", fleet_config=True, fake_fleet=True, locator=True)
        with quiet():
            mesh.main(["payload", "--dynamic", "--run", str(rem), "--mod-jar", str(mod),
                       "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"),
                       "--coordinator-jar", str(tmp / "coord.jar"), "--chunkstore-jar", str(tmp / "cs.jar"), "--fake"])
        sim_cfg = json.loads((rem / "payload" / "config" / "crowdedkingdoms-sim.json").read_text())
        sim1_cfg = json.loads((rem / "payload" / "config" / "nodes" / "sim-1.json").read_text())
        equal(sim_cfg["cluster"]["chunkStore"], "cs-1=192.0.2.10:25710,cs-2=192.0.2.11:25712",
              "sim config carries ordered multi-shard CSV")
        equal(sim1_cfg["cluster"]["chunkStore"], "cs-1=192.0.2.10:25710,cs-2=192.0.2.11:25712",
              "per-sim node config carries ordered multi-shard CSV")
        equal(mesh.run_record(rem)["mesh"]["chunkstores"], 2, "run.json records chunkstores count")

        # Single-shard (N == 1) keeps backwards-compatible plain host:port + 1-element chunkstores list
        run1 = tmp / "dyn-local-1"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(run1), "--chunkstore-id", "cs-only", "--local-port", "26500"])
        plan1 = mesh.load(run1)
        cluster1 = json.loads((run1 / "cluster.json").read_text())
        equal((plan1["coordinator"]["chunkstore_control"], plan1["coordinator"]["chunkstore_id"],
               cluster1["chunkstore"]["address"], len(plan1["chunkstores"]), len(cluster1["chunkstores"])),
              ("127.0.0.1:26511", "cs-only", "127.0.0.1:26510", 1, 1),
              "N==1 preserves plain host:port alongside 1-element chunkstores list")
        coord1_argv = mesh.coordinator_java_args({"coordinatorXmx": "1G"}, "/opt/c", plan1["coordinator"])
        check("--chunkstore-control" in coord1_argv and "--chunkstore-id" in coord1_argv
              and coord1_argv[coord1_argv.index("--chunkstore-id") + 1] == "cs-only",
              f"N==1 coordinator args keep --chunkstore-id: {coord1_argv}")

        # 3) Validation guards for counts, conflicting flags, duplicate IDs, port collisions, and WAL bounds
        check("--chunkstores must be >= 1" in str(exits(mesh.main, [
            "plan", "--dynamic", "--run", str(tmp / "b1"), "--chunkstores", "0"])), "chunkstores=0 refused")
        check("cannot be combined" in str(exits(mesh.main, [
            "plan", "--dynamic", "--run", str(tmp / "b2"), "--chunkstores", "2", "--chunkstore", "cs-1"])),
            "--chunkstore + --chunkstores conflict refused")
        check("--chunkstore-id cannot be used" in str(exits(mesh.main, [
            "plan", "--dynamic", "--run", str(tmp / "b3"), "--chunkstores", "2", "--chunkstore-id", "cs-x"])),
            "--chunkstore-id with N>1 refused")
        check("duplicate node id" in str(exits(mesh.main, [
            "plan", "--dynamic", "--run", str(tmp / "b4"),
            "--chunkstore", "cs-1=192.0.2.10", "--chunkstore", "cs-1=192.0.2.11"])),
            "duplicate shard IDs refused")
        check("port collision" in str(exits(mesh.main, [
            "plan", "--dynamic", "--run", str(tmp / "b5"),
            "--chunkstore", "cs-1=192.0.2.10:25710", "--chunkstore", "cs-2=192.0.2.10:25711"])),
            "control/data port collision on same host refused")
        check("--wal-hard-limit-mb" in str(exits(mesh.main, [
            "plan", "--dynamic", "--run", str(tmp / "b6"),
            "--wal-soft-limit-mb", "128", "--wal-hard-limit-mb", "64"])),
            "wal-hard-limit-mb < wal-soft-limit-mb refused")
        check("--wal-checkpoint-interval-ms" in str(exits(mesh.main, [
            "plan", "--dynamic", "--run", str(tmp / "b7"), "--wal-checkpoint-interval-ms", "-5"])),
            "negative wal-checkpoint-interval-ms refused")


def test_dynamic_multishard_up_down():
    """Multi-shard dynamic_start_stages / dynamic_stop_stages and remote + local up/down with 3 ChunkStore shards."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        hosts = tmp / "hosts.txt"
        hosts.write_text("\n".join([
            "vm-coord 192.0.2.1 100.64.0.1",
            "vm-cs1 192.0.2.10 100.64.0.10",
            "vm-cs2 192.0.2.11 100.64.0.11",
            "vm-cs3 192.0.2.12 100.64.0.12",
            "vm-p1 192.0.2.20 100.64.0.20",
            "vm-s1 192.0.2.21 100.64.0.21",
            "vm-sb1 192.0.2.22 100.64.0.22",
        ]) + "\n")
        rem = tmp / "dyn-rem-3"
        with quiet():
            mesh.main([
                "plan", "--dynamic", "--run", str(rem), "--hosts", str(hosts),
                "--chunkstores", "3",
                "--wal-checkpoint-interval-ms", "10000", "--wal-soft-limit-mb", "48", "--wal-hard-limit-mb", "192",
                "--proxy", "proxy-1", "--active-sims", "1", "--standby-sims", "1",
            ])
        rplan = mesh.load(rem)
        equal([(st, [n["id"] for n in nodes]) for st, nodes in mesh.dynamic_start_stages(rplan)],
              [("coordinator", ["coord-1"]),
               ("chunkstore", ["chunkstore-1", "chunkstore-2", "chunkstore-3"]),
               ("sim", ["sim-1", "standby-1"]),
               ("proxy", ["proxy-1"])],
              "start stages group all 3 chunkstores between coordinator and sims")
        equal([(st, [n["id"] for n in nodes]) for st, nodes in mesh.dynamic_stop_stages(rplan)],
              [("proxy", ["proxy-1"]),
               ("sim", ["sim-1", "standby-1"]),
               ("chunkstore", ["chunkstore-1", "chunkstore-2", "chunkstore-3"]),
               ("coordinator", ["coord-1"])],
              "stop stages reverse order with all 3 chunkstores between sims and coordinator")

        (tmp / "api.jar").write_bytes(b"a")
        (tmp / "launch.jar").write_bytes(b"l")
        (tmp / "coord.jar").write_bytes(b"c")
        (tmp / "cs.jar").write_bytes(b"s")
        mod = fake_jar(tmp / "mod.jar", fleet_config=True, fake_fleet=True, locator=True)
        with quiet():
            mesh.main(["payload", "--dynamic", "--run", str(rem), "--mod-jar", str(mod),
                       "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"),
                       "--coordinator-jar", str(tmp / "coord.jar"), "--chunkstore-jar", str(tmp / "cs.jar"), "--fake"])

        up_order, up_scripts = [], {}
        down_order, down_cmds = [], {}
        order_lock = threading.Lock()
        kept_ssh = mesh.ssh

        def fake_up_ssh(node, command, timeout=120, input=None):
            with order_lock:
                up_order.append((node["role"], node["id"], "prestop" if input is None else "up"))
                if input is not None:
                    up_scripts[node["id"]] = input
            return "stopped\n" if input is None else "started\n"

        def fake_down_ssh(node, command, timeout=120, input=None):
            with order_lock:
                down_order.append((node["role"], node["id"]))
                down_cmds[node["id"]] = command
            return "stopped\n"

        mesh.ssh = fake_up_ssh
        try:
            with quiet():
                mesh.main(["up", "--run", str(rem), "--restart-only", "--fresh"])
        finally:
            mesh.ssh = kept_ssh

        up_roles = [r for r, _, kind in up_order if kind == "up"]
        equal(up_roles, ["coordinator", "chunkstore", "chunkstore", "chunkstore", "sim", "sim", "proxy"],
              f"remote up starts all 3 chunkstores after coordinator and before sims: {up_order}")
        want_ctrl = "chunkstore-1=192.0.2.10:25711,chunkstore-2=192.0.2.11:25711,chunkstore-3=192.0.2.12:25711"
        want_data = "chunkstore-1=192.0.2.10:25710,chunkstore-2=192.0.2.11:25710,chunkstore-3=192.0.2.12:25710"
        check(f"--chunkstore-control {want_ctrl}" in up_scripts["coord-1"]
              and "--chunkstore-id" not in up_scripts["coord-1"],
              "coordinator systemd unit carries multi-shard control CSV without --chunkstore-id")
        check(f"-Dcrowdedkingdoms.server.chunkStore={want_data}" in up_scripts["sim-1"],
              "sim systemd unit carries multi-shard data CSV")
        for sid in ("chunkstore-1", "chunkstore-2", "chunkstore-3"):
            sc = up_scripts[sid]
            check(f"/etc/systemd/system/mc-mesh-{sid}.service" in sc
                  and f"EnvironmentFile=/opt/mc-mesh/{sid}/crowdy.env" in sc
                  and f"--id {sid}" in sc
                  and f"--data-dir /opt/mc-mesh/{sid}/data" in sc
                  and "rm -rf world server.log steps.txt state data" in sc
                  and "--wal-checkpoint-interval-ms 10000" in sc
                  and "--wal-soft-limit-mb 48" in sc
                  and "--wal-hard-limit-mb 192" in sc
                  and "CROWDY_CLUSTER_SECRET" not in sc,
                  f"shard {sid} systemd unit has isolated unit/env/fresh/WAL and no secret on argv")

        mesh.ssh = fake_down_ssh
        try:
            with quiet():
                mesh.main(["down", "--run", str(rem), "--wait", "20"])
        finally:
            mesh.ssh = kept_ssh
        equal([r for r, _ in down_order], ["proxy", "sim", "sim", "chunkstore", "chunkstore", "chunkstore", "coordinator"],
              f"remote down stops all 3 chunkstores after sims and before coordinator: {down_order}")
        for sid in ("chunkstore-1", "chunkstore-2", "chunkstore-3"):
            check(f"systemctl stop mc-mesh-{sid}" in down_cmds[sid] and "console stop" not in down_cmds[sid],
                  f"shard {sid} stops via its own systemd unit")

        # Local 3-shard up/down with stub `java`: parallel shard start, --fresh data wipe, env-only secret, reverse stop
        lrun = tmp / "dyn-loc-3"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(lrun), "--chunkstores", "3",
                       "--wal-checkpoint-interval-ms", "12000", "--wal-soft-limit-mb", "32", "--wal-hard-limit-mb", "96",
                       "--proxy", "proxy-1", "--active-sims", "1", "--standby-sims", "0", "--local-port", "26300"])
        with quiet():
            mesh.main(["payload", "--dynamic", "--run", str(lrun), "--mod-jar", str(mod),
                       "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"),
                       "--coordinator-jar", str(tmp / "coord.jar"), "--chunkstore-jar", str(tmp / "cs.jar"), "--fake"])
        lplan = mesh.load(lrun)
        # Seed stale marker files in each shard's data dir to verify --fresh wipes them
        for cs in lplan["chunkstores"]:
            stale_dir = Path(cs["data_dir"])
            stale_dir.mkdir(parents=True, exist_ok=True)
            (stale_dir / "stale.marker").write_text("old")

        start_log = tmp / "start3.log"
        stop_log = tmp / "stop3.log"
        env_log = tmp / "env3.log"
        args_log = tmp / "args3.log"
        fake_bin = tmp / "fakebin3"
        fake_bin.mkdir()
        fake_java = fake_bin / "java"
        fake_java.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, sys, time\n"
            "argv_list = sys.argv[1:]\n"
            "argv = ' '.join(argv_list)\n"
            "def flag_val(name):\n"
            "    return argv_list[argv_list.index(name) + 1] if name in argv_list else ''\n"
            "if 'crowdycraft-coordinator.jar' in argv:\n"
            "    role, nid = 'coordinator', flag_val('--id')\n"
            "    print(f'CrowdyCraft Coordinator listening on {flag_val(\"--bind\")}', flush=True)\n"
            "elif 'crowdycraft-chunkstore.jar' in argv:\n"
            "    role, nid = 'chunkstore', flag_val('--id')\n"
            "    print(f'CrowdyCraft ChunkStore listening on {flag_val(\"--bind\")}', flush=True)\n"
            "elif 'clusterRole=proxy' in argv:\n"
            "    role, nid = 'proxy', 'proxy-1'\n"
            "    print('[12:00:00] [Server thread/INFO]: Done (0.1s)!', flush=True)\n"
            "    print(\"[12:00:01] [Server thread/INFO]: Crowded Kingdoms proxy 'proxy-1': active\", flush=True)\n"
            "else:\n"
            "    role, nid = 'sim', 'sim-1'\n"
            "    print('[12:00:00] [Server thread/INFO]: Done (0.1s)!', flush=True)\n"
            "    print('[12:00:01] [Server thread/INFO]: Crowded Kingdoms meter: tps=20.0 msptAvg=1.0 msptP95=1.5 msptMax=2.0 players=0 links=0 heapMB=200', flush=True)\n"
            f"open({str(start_log)!r}, 'a').write(f'{{role}}:{{nid}}\\n')\n"
            f"open({str(env_log)!r}, 'a').write(f'{{nid}}:env={{bool(os.environ.get(\"CROWDY_CLUSTER_SECRET\"))}}:argv={{\"CROWDY_CLUSTER_SECRET\" in argv}}\\n')\n"
            f"open({str(args_log)!r}, 'a').write(f'{{nid}}|{{argv}}\\n')\n"
            "def h(s, f):\n"
            f"    open({str(stop_log)!r}, 'a').write(f'{{role}}:{{nid}}\\n')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, h)\n"
            "while True: time.sleep(0.1)\n"
        )
        fake_java.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        old_popen = subprocess.Popen
        spawned = []

        def tracked_popen(*pargs, **pkwargs):
            proc = old_popen(*pargs, **pkwargs)
            if pargs and isinstance(pargs[0], list) and pargs[0] and pargs[0][0] == "java":
                spawned.append(proc)
                threading.Thread(target=proc.wait, daemon=True).start()
            return proc

        os.environ["PATH"] = f"{fake_bin}:{old_path}"
        subprocess.Popen = tracked_popen
        try:
            with quiet():
                mesh.main(["up", "--run", str(lrun), "--fresh"])
            for cs in lplan["chunkstores"]:
                check(not (Path(cs["data_dir"]) / "stale.marker").exists(), f"--fresh wiped {cs['id']} data dir")
            started_roles = [line.split(":")[0] for line in start_log.read_text().splitlines()]
            equal(started_roles, ["coordinator", "chunkstore", "chunkstore", "chunkstore", "sim", "proxy"],
                  f"local 3-shard startup order: {started_roles}")
            env_lines = set(env_log.read_text().splitlines())
            for sid in ("coord-1", "chunkstore-1", "chunkstore-2", "chunkstore-3"):
                check(f"{sid}:env=True:argv=False" in env_lines, f"{sid} gets secret via env only: {env_lines}")
            argv_by_id = dict(line.split("|", 1) for line in args_log.read_text().splitlines())
            for sid in ("chunkstore-1", "chunkstore-2", "chunkstore-3"):
                check("--wal-checkpoint-interval-ms 12000" in argv_by_id[sid]
                      and "--wal-soft-limit-mb 32" in argv_by_id[sid]
                      and "--wal-hard-limit-mb 96" in argv_by_id[sid],
                      f"local {sid} received WAL CLI flags")
            with quiet():
                mesh.main(["down", "--run", str(lrun), "--wait", "5"])
            for p in spawned:
                p.wait(timeout=5)
            stopped_roles = [line.split(":")[0] for line in stop_log.read_text().splitlines()]
            equal(stopped_roles, ["proxy", "sim", "chunkstore", "chunkstore", "chunkstore", "coordinator"],
                  f"local 3-shard shutdown order: {stopped_roles}")
        finally:
            subprocess.Popen = old_popen
            os.environ["PATH"] = old_path
            for p in spawned:
                if p.poll() is None:
                    p.kill()


def test_dynamic_multishard_watch():
    """watch aggregates chunkStoreCommitP99Ms (max), staleEpochCount (sum), WAL metrics, and per-shard reporting across 4 shards."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        run = tmp / "dyn-watch-4"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(run), "--chunkstores", "4",
                       "--proxy", "proxy-1", "--active-sims", "2", "--standby-sims", "0"])
        plan = mesh.load(run)
        for node in mesh.dynamic_nodes(plan):
            mesh.local_folder(run, node).mkdir(parents=True, exist_ok=True)
        (mesh.local_folder(run, plan["coordinator"]) / "server.log").write_text(
            "[2026-12-15T12:00:05Z] [coord/INFO]: Crowded Kingdoms coordinator: activeCells=8 standbySims=0 cellMigrations=3 cutoverMs=16.2 staleEpochCount=0\n"
        )
        # Populate shards 1..3 first (leave shard 4 silent to test per-shard reporting status)
        (mesh.local_folder(run, plan["chunkstores"][0]) / "server.log").write_text(
            "[2026-12-15T12:00:05Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=100 putCount=40 batchPutCount=10 staleEpochCount=0 commitLatencyP50Ms=0.40 chunkStoreCommitP99Ms=2.50 archiveQueueDepth=0 archiveErrors=0 walBytes=1048576 walCheckpoints=2 walEscalations=0\n"
            "[2026-12-15T12:00:10Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=150 putCount=60 batchPutCount=15 staleEpochCount=0 commitLatencyP50Ms=0.45 chunkStoreCommitP99Ms=3.10 archiveQueueDepth=0 archiveErrors=0 walBytes=524288 walCheckpoints=4 walEscalations=1\n"
        )
        (mesh.local_folder(run, plan["chunkstores"][1]) / "server.log").write_text(
            "[2026-12-15T12:00:10Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=200 putCount=80 batchPutCount=20 staleEpochCount=0 commitLatencyP50Ms=0.60 chunkStoreCommitP99Ms=7.85 archiveQueueDepth=1 archiveErrors=0 walBytes=4194304 walCheckpoints=5 walEscalations=0\n"
        )
        (mesh.local_folder(run, plan["chunkstores"][2]) / "server.log").write_text(
            "[2026-12-15T12:00:10Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=120 putCount=50 batchPutCount=12 staleEpochCount=0 commitLatencyP50Ms=0.35 chunkStoreCommitP99Ms=4.20 archiveQueueDepth=0 archiveErrors=0 walBytes=2097152 walCheckpoints=3 walEscalations=2\n"
        )
        (mesh.local_folder(run, plan["sims"][0]) / "server.log").write_text(
            meter(tps=20.0, p95=11.0, players=30, feat=late(kept={"chunksNow": 300}), at="12:00:10") + "\n"
        )
        (mesh.local_folder(run, plan["sims"][1]) / "server.log").write_text(
            meter(tps=20.0, p95=12.0, players=35, feat=late(kept={"chunksNow": 340}), at="12:00:10") + "\n"
        )
        (mesh.local_folder(run, plan["proxies"][0]) / "server.log").write_text(
            meter(tps=20.0, p95=1.2, players=65, at="12:00:10") + "\n"
        )

        one = mesh.sample(run, plan)
        dyn = one["dynamic"]
        equal((dyn["chunkStoreCommitP99Ms"], dyn["staleEpochCount"],
               dyn["walBytesMax"], dyn["walCheckpointsTotal"], dyn["walEscalationsTotal"]),
              (7.85, 0, 4194304, 12, 3),
              "multi-shard watch aggregates max p99, sum stale, max walBytes, sum checkpoints & escalations")
        equal([(c["id"], c["reporting"]) for c in dyn["chunkstores"]],
              [("chunkstore-1", True), ("chunkstore-2", True), ("chunkstore-3", True), ("chunkstore-4", False)],
              "per-shard reporting reflects silent shard 4")

        # Now shard 4 reports with higher p99 and WAL, and shard 3 logs STALE_EPOCH
        (mesh.local_folder(run, plan["chunkstores"][3]) / "server.log").write_text(
            "[2026-12-15T12:00:15Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=90 putCount=30 batchPutCount=8 staleEpochCount=0 commitLatencyP50Ms=0.55 chunkStoreCommitP99Ms=9.40 archiveQueueDepth=0 archiveErrors=0 walBytes=8388608 walCheckpoints=6 walEscalations=1\n"
        )
        with open(mesh.local_folder(run, plan["chunkstores"][2]) / "server.log", "a") as f:
            f.write("[2026-12-15T12:00:16Z] [chunkstore/WARN]: Crowded Kingdoms chunkstore: rejected PutChunk from sim-1: STALE_EPOCH (current=7)\n")

        two = mesh.sample(run, plan)
        dyn2 = two["dynamic"]
        equal((dyn2["chunkStoreCommitP99Ms"], dyn2["staleEpochCount"],
               dyn2["walBytesMax"], dyn2["walCheckpointsTotal"], dyn2["walEscalationsTotal"]),
              (9.4, 1, 8388608, 18, 4),
              "all 4 shards aggregated after shard 4 joins and shard 3 logs STALE_EPOCH")
        equal([c["reporting"] for c in dyn2["chunkstores"]], [True, True, True, True], "all 4 shards reporting")
        equal({c["id"]: c["staleEpochCount"] for c in dyn2["chunkstores"]},
              {"chunkstore-1": 0, "chunkstore-2": 0, "chunkstore-3": 1, "chunkstore-4": 0},
              "per-shard staleEpochCount attributes failure to shard 3")

        with quiet() as (out, _):
            mesh.main(["watch", "--run", str(run)])
        text = out.getvalue()
        check("commitP99=9.4 ms" in text and "STALE_EPOCH=1 [FAILURE: STALE_EPOCH > 0]" in text
              and "shards=4/4" in text and "walMax=8388608B" in text
              and "walCkpt=18" in text and "walEsc=4" in text,
              f"watch prints multi-shard summary and WAL stats:\n{text}")


def test_holdlog_dynamic_multishard():
    """holdlog aggregates multi-shard ChunkStore logs (declared & conventional filenames), WAL metrics, and fails on ANY shard STALE_EPOCH."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        run = tmp / "dyn-hold-4"
        with quiet():
            mesh.main([
                "plan", "--dynamic", "--run", str(run),
                "--chunkstore", "cs-1", "--chunkstore", "cs-2", "--chunkstore", "cs-3", "--chunkstore", "cs-4",
                "--proxy", "proxy-1", "--active-sims", "2", "--standby-sims", "0",
            ])
        grid = mesh.load(run)
        logs = tmp / "logs"
        logs.mkdir()
        (logs / "coord-1.log").write_text(
            "[12:00:05] [coord/INFO]: Crowded Kingdoms coordinator: activeCells=8 standbySims=0 cellMigrations=1 cutoverMs=19.5 staleEpochCount=0\n"
        )
        (logs / "cs-1.log").write_text("\n".join([
            "[11:55:00] [chunkstore/WARN]: out-of-window STALE_EPOCH ignored",
            "[2026-12-15T12:00:05Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=100 putCount=50 batchPutCount=10 staleEpochCount=0 commitLatencyP50Ms=0.30 chunkStoreCommitP99Ms=2.10 archiveQueueDepth=0 archiveErrors=0 walBytes=1000000 walCheckpoints=2 walEscalations=0",
            "[2026-12-15T12:00:25Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=200 putCount=90 batchPutCount=20 staleEpochCount=0 commitLatencyP50Ms=0.35 chunkStoreCommitP99Ms=3.40 archiveQueueDepth=0 archiveErrors=0 walBytes=2000000 walCheckpoints=5 walEscalations=1",
        ]) + "\n")
        (logs / "cs-2.log").write_text(
            "[2026-12-15T12:00:15Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=150 putCount=70 batchPutCount=15 staleEpochCount=0 commitLatencyP50Ms=0.50 chunkStoreCommitP99Ms=8.75 archiveQueueDepth=2 archiveErrors=0 walBytes=6000000 walCheckpoints=4 walEscalations=0\n"
        )
        (logs / "cs-3.log").write_text(
            "[2026-12-15T12:00:20Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=120 putCount=60 batchPutCount=12 staleEpochCount=0 commitLatencyP50Ms=0.40 chunkStoreCommitP99Ms=5.20 archiveQueueDepth=0 archiveErrors=0 walBytes=3000000 walCheckpoints=3 walEscalations=2\n"
        )
        # Write shard 4 as gzipped log to verify .log.gz shard support too
        with gzip.open(logs / "cs-4.log.gz", "wt") as gf:
            gf.write("[2026-12-15T12:00:22Z] [chunkstore/INFO]: Crowded Kingdoms chunkstore: getCount=110 putCount=45 batchPutCount=9 staleEpochCount=0 commitLatencyP50Ms=0.42 chunkStoreCommitP99Ms=4.60 archiveQueueDepth=0 archiveErrors=0 walBytes=9000000 walCheckpoints=6 walEscalations=1\n")
        (logs / "sim-1.log").write_text(meter(at="12:00:10", players=40, feat=late(kept={"chunksNow": 300})) + "\n")
        (logs / "sim-2.log").write_text(meter(at="12:00:10", players=45, feat=late(kept={"chunksNow": 350})) + "\n")
        (logs / "proxy-1.log").write_text(meter(at="12:00:10", players=85) + "\n")

        dyn = holdlog.dynamic_metrics(grid, logs, "12:00:00", "12:00:59")
        equal((dyn["chunkStoreCommitP99Ms"], dyn["walBytesMax"], dyn["walCheckpoints"], dyn["walEscalations"],
               dyn["staleEpochCount"], dyn["failed"], sorted(dyn["chunkstoreShards"].keys())),
              (8.75, 9000000, 18, 4, 0, False, ["cs-1", "cs-2", "cs-3", "cs-4"]),
              "holdlog aggregates 4 declared shards (including .log.gz): max p99, max walBytes, sum checkpoints & escalations")

        out_json = tmp / "multi.json"
        with quiet() as (out, err):
            rc = holdlog.main(["--run", str(run), "--logs", str(logs), "--from", "12:00:00", "--to", "12:00:59", "--json", str(out_json)])
        equal(rc, 0, f"healthy 4-shard holdlog exits 0: {err.getvalue()}")
        md = out.getvalue()
        check("**chunkStoreCommitP99Ms**: 8.75 ms (4 shards:" in md
              and "`walBytesMax` 9,000,000 B" in md and "`walCheckpoints` 18" in md and "`walEscalations` 4" in md
              and "**STALE_EPOCH count (`staleEpochCount`)**: 0 (PASS)" in md,
              f"4-shard markdown report:\n{md[md.find('### Dynamic'):]}")
        jdata = json.loads(out_json.read_text())["dynamic"]
        equal((jdata["chunkStoreCommitP99Ms"], jdata["walBytesMax"], jdata["walCheckpoints"], jdata["walEscalations"], jdata["failed"]),
              (8.75, 9000000, 18, 4, False), "holdlog JSON carries multi-shard WAL and commit p99 metrics")

        # Inject STALE_EPOCH on cs-3 (1) and cs-4 (2) -> holdlog sums across shards, attributes each shard, fails & exits 1
        with open(logs / "cs-3.log", "a") as f:
            f.write("[2026-12-15T12:00:30Z] [chunkstore/ERROR]: PutChunk rejected for sim-1: STALE_EPOCH expected=8 got=7\n")
        with gzip.open(logs / "cs-4.log.gz", "at") as gf:
            gf.write("[2026-12-15T12:00:31Z] [chunkstore/ERROR]: BatchPut rejected for sim-2: PutStatus.STALE_EPOCH expected=9 got=8\n")
            gf.write("[2026-12-15T12:00:32Z] [chunkstore/ERROR]: PutChunk rejected for sim-2: STALE_EPOCH expected=9 got=8\n")
        dyn_bad = holdlog.dynamic_metrics(grid, logs, "12:00:00", "12:00:59")
        equal((dyn_bad["staleEpochCount"], dyn_bad["failed"], dyn_bad["staleEpochBySource"]),
              (3, True, {"cs-3": 1, "cs-4": 2}),
              "holdlog sums STALE_EPOCH across shards with exact per-shard attribution")
        with quiet() as (out_bad, err_bad):
            rc_bad = holdlog.main(["--run", str(run), "--logs", str(logs), "--from", "12:00:00", "--to", "12:00:59"])
        equal(rc_bad, 1, "holdlog exits 1 when ANY shard logs STALE_EPOCH")
        check("FAILURE: STALE_EPOCH count (`staleEpochCount`): 3 (must be 0; cs-3 1, cs-4 2)" in out_bad.getvalue()
              and "holdlog: FAILURE: STALE_EPOCH violation: staleEpochCount=3" in err_bad.getvalue(),
              f"holdlog attributes multi-shard STALE_EPOCH in markdown & stderr:\n{out_bad.getvalue()[-600:]}\nERR:{err_bad.getvalue()}")

        # Also test conventional chunkstore-*.log auto-discovery when mesh.json has only legacy single chunkstore
        legacy_grid = dict(grid)
        legacy_grid.pop("chunkstores", None)
        legacy_grid["chunkstore"] = {"id": "chunkstore-1"}
        conv_logs = tmp / "conv-logs"
        conv_logs.mkdir()
        (conv_logs / "chunkstore-1.log").write_text(
            "[12:00:10] [cs/INFO]: Crowded Kingdoms chunkstore: chunkStoreCommitP99Ms=3.20 staleEpochCount=0 walBytes=500000 walCheckpoints=2 walEscalations=0\n"
        )
        (conv_logs / "chunkstore-2.log").write_text(
            "[12:00:11] [cs/INFO]: Crowded Kingdoms chunkstore: chunkStoreCommitP99Ms=6.50 staleEpochCount=0 walBytes=1500000 walCheckpoints=3 walEscalations=1\n"
        )
        (conv_logs / "chunkstore-3.log").write_text(
            "[12:00:12] [cs/WARN]: rejected PutChunk: STALE_EPOCH\n"
        )
        dyn_conv = holdlog.dynamic_metrics(legacy_grid, conv_logs, "12:00:00", "12:00:59")
        equal((sorted(dyn_conv["chunkstoreShards"].keys()), dyn_conv["chunkStoreCommitP99Ms"],
               dyn_conv["walBytesMax"], dyn_conv["walCheckpoints"], dyn_conv["walEscalations"],
               dyn_conv["staleEpochCount"], dyn_conv["staleEpochBySource"], dyn_conv["failed"]),
              (["chunkstore-1", "chunkstore-2", "chunkstore-3"], 6.5, 1500000, 5, 1, 1, {"chunkstore-3": 1}, True),
              "holdlog auto-discovers conventional chunkstore-*.log files even on legacy mesh.json")


def test_dynamic_compression_flags():
    """Role-specific network-compression-threshold and proxy/sim compression JVM flags across dynamic & static plans."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        sample_settings = {
            "fake": True, "xmx": "2G", "proxyXmx": "1G", "coordinatorXmx": "1G", "chunkstoreXmx": "2G",
            "viewDistance": 8, "simulationDistance": 6, "difficulty": "normal", "flags": [],
        }

        # 1) Dynamic plan defaults: proxy=256, sim=-1, no compressionLevel, nativeCompression enabled (no =false flag)
        run_def = tmp / "dyn-default"
        with quiet() as (out, _):
            mesh.main(["plan", "--dynamic", "--run", str(run_def), "--proxy", "proxy-1",
                       "--active-sims", "1", "--standby-sims", "1", "--local-port", "26400"])
        check("compression(proxy=256, sim=-1)" in out.getvalue(), f"default plan summary mentions compression: {out.getvalue()}")
        plan_def = mesh.load(run_def)
        equal(plan_def["compression"],
              {"proxy_threshold": 256, "sim_threshold": -1, "proxy_level": None, "native_compression": True},
              "default dynamic mesh.json compression block")
        with quiet() as (ljout, _):
            mesh.main(["layout", "--run", str(run_def), "--json"])
        equal(json.loads(ljout.getvalue())["compression"], plan_def["compression"], "layout --json exposes compression")

        proxy_props_def = mesh.properties(plan_def, sample_settings, plan_def["proxies"][0]).splitlines()
        sim_props_def = mesh.properties(plan_def, sample_settings, plan_def["sims"][0]).splitlines()
        standby_props_def = mesh.properties(plan_def, sample_settings, plan_def["sims"][1]).splitlines()
        check("network-compression-threshold=256" in proxy_props_def, "default dynamic proxy server.properties uses threshold 256")
        check("network-compression-threshold=-1" in sim_props_def, "default dynamic active sim server.properties disables compression (-1)")
        check("network-compression-threshold=-1" in standby_props_def, "default dynamic standby sim server.properties disables compression (-1)")

        proxy_argv_def = mesh.dynamic_server_java_args(plan_def, sample_settings, "/opt/p", plan_def["proxies"][0])
        sim_argv_def = mesh.dynamic_server_java_args(plan_def, sample_settings, "/opt/s", plan_def["sims"][0])
        check(not any(a.startswith("-Dcrowdedkingdoms.server.compressionLevel=") for a in proxy_argv_def),
              "default proxy JVM args omit compressionLevel")
        check("-Dcrowdedkingdoms.server.nativeCompression=false" not in proxy_argv_def,
              "default proxy JVM args omit nativeCompression=false")
        check(not any(a.startswith("-Dcrowdedkingdoms.server.compressionLevel=") for a in sim_argv_def),
              "default sim JVM args omit compressionLevel")
        check("-Dcrowdedkingdoms.server.nativeCompression=false" not in sim_argv_def,
              "default sim JVM args omit nativeCompression=false")

        # Legacy dynamic mesh.json without 'compression' key falls back cleanly to defaults
        legacy_dyn = copy.deepcopy(plan_def)
        legacy_dyn.pop("compression", None)
        check("network-compression-threshold=256" in mesh.properties(legacy_dyn, sample_settings, legacy_dyn["proxies"][0]).splitlines(),
              "legacy dynamic plan without compression key defaults proxy threshold to 256")
        check("network-compression-threshold=-1" in mesh.properties(legacy_dyn, sample_settings, legacy_dyn["sims"][0]).splitlines(),
              "legacy dynamic plan without compression key defaults sim threshold to -1")

        # 2) Boundary valid values: threshold=0 (must not be treated as falsy), proxy=-1, level=1 and level=12
        run_zero = tmp / "dyn-zero"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(run_zero),
                       "--proxy-compression-threshold", "0", "--sim-compression-threshold", "0",
                       "--proxy-compression-level", "1", "--local-port", "26430"])
        plan_zero = mesh.load(run_zero)
        check("network-compression-threshold=0" in mesh.properties(plan_zero, sample_settings, plan_zero["proxies"][0]).splitlines(),
              "proxy threshold 0 preserved (not overwritten by default)")
        check("network-compression-threshold=0" in mesh.properties(plan_zero, sample_settings, plan_zero["sims"][0]).splitlines(),
              "sim threshold 0 preserved (not overwritten by default)")
        check("-Dcrowdedkingdoms.server.compressionLevel=1" in mesh.dynamic_server_java_args(
            plan_zero, sample_settings, "/opt/p", plan_zero["proxies"][0]), "proxy level=1 forwarded")
        check(not any(a.startswith("-Dcrowdedkingdoms.server.compressionLevel=") for a in mesh.dynamic_server_java_args(
            plan_zero, sample_settings, "/opt/s", plan_zero["sims"][0])), "sim never receives compressionLevel")

        run_hi = tmp / "dyn-hi"
        with quiet():
            mesh.main(["plan", "--dynamic", "--run", str(run_hi),
                       "--proxy-compression-threshold", "-1", "--sim-compression-threshold", "512",
                       "--proxy-compression-level", "12", "--local-port", "26460"])
        plan_hi = mesh.load(run_hi)
        check("network-compression-threshold=-1" in mesh.properties(plan_hi, sample_settings, plan_hi["proxies"][0]).splitlines(),
              "proxy threshold -1 disables proxy compression")
        check("network-compression-threshold=512" in mesh.properties(plan_hi, sample_settings, plan_hi["sims"][0]).splitlines(),
              "sim threshold 512 overrides default -1")
        check("-Dcrowdedkingdoms.server.compressionLevel=12" in mesh.dynamic_server_java_args(
            plan_hi, sample_settings, "/opt/p", plan_hi["proxies"][0]), "proxy level=12 forwarded")

        # 3) Custom flags propagate end-to-end into REMOTE up (server.properties + systemd ExecStart)
        hosts = tmp / "hosts.txt"
        hosts.write_text("\n".join([
            "vm-coord 192.0.2.1 100.64.0.1",
            "vm-cs 192.0.2.2 100.64.0.2",
            "vm-p1 192.0.2.3 100.64.0.3",
            "vm-s1 192.0.2.4 100.64.0.4",
            "vm-sb1 192.0.2.5 100.64.0.5",
        ]) + "\n")
        rem = tmp / "dyn-rem-comp"
        with quiet() as (rout, _):
            mesh.main([
                "plan", "--dynamic", "--run", str(rem), "--hosts", str(hosts),
                "--proxy", "proxy-1", "--active-sims", "1", "--standby-sims", "1",
                "--proxy-compression-threshold", "512",
                "--sim-compression-threshold", "128",
                "--proxy-compression-level", "6",
                "--no-native-compression",
            ])
        check("compression(proxy=512, sim=128, level=6, native=off)" in rout.getvalue(),
              f"custom compression summary: {rout.getvalue()}")
        rplan = mesh.load(rem)
        equal(rplan["compression"],
              {"proxy_threshold": 512, "sim_threshold": 128, "proxy_level": 6, "native_compression": False},
              "remote dynamic mesh.json persists custom compression flags")

        (tmp / "api.jar").write_bytes(b"a")
        (tmp / "launch.jar").write_bytes(b"l")
        (tmp / "coord.jar").write_bytes(b"c")
        (tmp / "cs.jar").write_bytes(b"s")
        mod = fake_jar(tmp / "mod.jar", fleet_config=True, fake_fleet=True, locator=True)
        with quiet():
            mesh.main(["payload", "--dynamic", "--run", str(rem), "--mod-jar", str(mod),
                       "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"),
                       "--coordinator-jar", str(tmp / "coord.jar"), "--chunkstore-jar", str(tmp / "cs.jar"), "--fake"])
        equal(mesh.run_record(rem)["mesh"]["compression"], rplan["compression"], "run.json records dynamic compression config")

        up_scripts = {}
        kept_ssh = mesh.ssh

        def fake_up_ssh(node, command, timeout=120, input=None):
            if input is not None:
                up_scripts[node["id"]] = input
            return "started\n"

        mesh.ssh = fake_up_ssh
        try:
            with quiet():
                mesh.main(["up", "--run", str(rem), "--restart-only"])
        finally:
            mesh.ssh = kept_ssh

        check("network-compression-threshold=512" in up_scripts["proxy-1"]
              and "-Dcrowdedkingdoms.server.compressionLevel=6" in up_scripts["proxy-1"]
              and "-Dcrowdedkingdoms.server.nativeCompression=false" in up_scripts["proxy-1"],
              "remote proxy up writes threshold=512, compressionLevel=6, nativeCompression=false")
        for sid in ("sim-1", "standby-1"):
            check("network-compression-threshold=128" in up_scripts[sid]
                  and "-Dcrowdedkingdoms.server.nativeCompression=false" in up_scripts[sid]
                  and "-Dcrowdedkingdoms.server.compressionLevel=" not in up_scripts[sid],
                  f"remote {sid} up writes threshold=128, nativeCompression=false, no compressionLevel")
        for svc in ("coord-1", "chunkstore-1"):
            check("-Dcrowdedkingdoms.server.compressionLevel=" not in up_scripts[svc]
                  and "-Dcrowdedkingdoms.server.nativeCompression=false" not in up_scripts[svc],
                  f"remote {svc} does not receive Minecraft server compression JVM flags")

        # 4) Custom flags AND defaults propagate end-to-end into LOCAL dynamic up (on-disk server.properties + java argv)
        for label, extra_flags, want_proxy_th, want_sim_th, want_level, want_no_native, lport in (
            ("defaults", [], 256, -1, None, False, "26500"),
            ("custom", ["--proxy-compression-threshold", "512", "--sim-compression-threshold", "128",
                        "--proxy-compression-level", "6", "--no-native-compression"], 512, 128, 6, True, "26540"),
        ):
            lrun = tmp / f"dyn-loc-comp-{label}"
            with quiet():
                mesh.main(["plan", "--dynamic", "--run", str(lrun), "--proxy", "proxy-1",
                           "--active-sims", "1", "--standby-sims", "1", "--local-port", lport] + extra_flags)
            with quiet():
                mesh.main(["payload", "--dynamic", "--run", str(lrun), "--mod-jar", str(mod),
                           "--fabric-api", str(tmp / "api.jar"), "--fabric-launch", str(tmp / "launch.jar"),
                           "--coordinator-jar", str(tmp / "coord.jar"), "--chunkstore-jar", str(tmp / "cs.jar"), "--fake"])
            lplan = mesh.load(lrun)
            args_log = tmp / f"comp-args-{label}.log"
            fake_bin = tmp / f"fakebin-comp-{label}"
            fake_bin.mkdir()
            fake_java = fake_bin / "java"
            fake_java.write_text(
                f"#!{sys.executable}\n"
                "import signal, sys, time\n"
                "argv_list = sys.argv[1:]\n"
                "argv = ' '.join(argv_list)\n"
                "def prop(prefix):\n"
                "    for a in argv_list:\n"
                "        if a.startswith(prefix): return a[len(prefix):]\n"
                "    return ''\n"
                "def flag_val(name):\n"
                "    return argv_list[argv_list.index(name) + 1] if name in argv_list else ''\n"
                "if 'crowdycraft-coordinator.jar' in argv:\n"
                "    nid = flag_val('--id')\n"
                "    print(f'CrowdyCraft Coordinator listening on {flag_val(\"--bind\")}', flush=True)\n"
                "elif 'crowdycraft-chunkstore.jar' in argv:\n"
                "    nid = flag_val('--id')\n"
                "    print(f'CrowdyCraft ChunkStore listening on {flag_val(\"--bind\")}', flush=True)\n"
                "elif 'clusterRole=proxy' in argv:\n"
                "    nid = prop('-Dcrowdedkingdoms.server.clusterId=')\n"
                "    print('[12:00:00] [Server thread/INFO]: Done (0.1s)!', flush=True)\n"
                "    print(f\"[12:00:01] [Server thread/INFO]: Crowded Kingdoms proxy '{nid}': active\", flush=True)\n"
                "else:\n"
                "    nid = prop('-Dcrowdedkingdoms.server.clusterId=')\n"
                "    print('[12:00:00] [Server thread/INFO]: Done (0.1s)!', flush=True)\n"
                "    print('[12:00:01] [Server thread/INFO]: Crowded Kingdoms meter: tps=20.0 msptAvg=1.0 msptP95=1.5 msptMax=2.0 players=0 links=0 heapMB=200', flush=True)\n"
                f"open({str(args_log)!r}, 'a').write(f'{{nid}}|{{argv}}\\n')\n"
                "signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0))\n"
                "while True: time.sleep(0.1)\n"
            )
            fake_java.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            old_popen = subprocess.Popen
            spawned = []

            def tracked_popen(*pargs, **pkwargs):
                proc = old_popen(*pargs, **pkwargs)
                if pargs and isinstance(pargs[0], list) and pargs[0] and pargs[0][0] == "java":
                    spawned.append(proc)
                    threading.Thread(target=proc.wait, daemon=True).start()
                return proc

            os.environ["PATH"] = f"{fake_bin}:{old_path}"
            subprocess.Popen = tracked_popen
            try:
                with quiet():
                    mesh.main(["up", "--run", str(lrun)])
                argv_by_id = dict(line.split("|", 1) for line in args_log.read_text().splitlines())
                p_props = (mesh.local_folder(lrun, lplan["proxies"][0]) / "server.properties").read_text().splitlines()
                check(f"network-compression-threshold={want_proxy_th}" in p_props,
                      f"local dynamic ({label}) proxy server.properties has threshold={want_proxy_th}")
                for sim_node in lplan["sims"]:
                    s_props = (mesh.local_folder(lrun, sim_node) / "server.properties").read_text().splitlines()
                    check(f"network-compression-threshold={want_sim_th}" in s_props,
                          f"local dynamic ({label}) {sim_node['id']} server.properties has threshold={want_sim_th}")
                if want_level is not None:
                    check(f"-Dcrowdedkingdoms.server.compressionLevel={want_level}" in argv_by_id["proxy-1"],
                          f"local dynamic ({label}) proxy argv carries compressionLevel={want_level}")
                else:
                    check("-Dcrowdedkingdoms.server.compressionLevel=" not in argv_by_id["proxy-1"],
                          f"local dynamic ({label}) proxy argv omits compressionLevel")
                for sid in ("sim-1", "standby-1"):
                    check("-Dcrowdedkingdoms.server.compressionLevel=" not in argv_by_id[sid],
                          f"local dynamic ({label}) {sid} argv omits compressionLevel")
                for nid in ("proxy-1", "sim-1", "standby-1"):
                    has_no_nat = "-Dcrowdedkingdoms.server.nativeCompression=false" in argv_by_id[nid]
                    equal(has_no_nat, want_no_native,
                          f"local dynamic ({label}) {nid} nativeCompression=false presence == {want_no_native}")
                with quiet():
                    mesh.main(["down", "--run", str(lrun), "--wait", "5"])
                for p in spawned:
                    p.wait(timeout=5)
            finally:
                subprocess.Popen = old_popen
                os.environ["PATH"] = old_path
                for p in spawned:
                    if p.poll() is None:
                        p.kill()

        # 5) Validation guards reject out-of-range thresholds (< -1) and compression levels (outside 1..12)
        for bad_th in ("-2", "-10"):
            check("--proxy-compression-threshold must be >= -1" in str(exits(mesh.main, [
                "plan", "--dynamic", "--run", str(tmp / f"bad-pth-{bad_th}"),
                "--proxy-compression-threshold", bad_th])), f"proxy threshold {bad_th} rejected")
            check("--sim-compression-threshold must be >= -1" in str(exits(mesh.main, [
                "plan", "--dynamic", "--run", str(tmp / f"bad-sth-{bad_th}"),
                "--sim-compression-threshold", bad_th])), f"sim threshold {bad_th} rejected")
        for bad_lvl in ("0", "-1", "13"):
            check("--proxy-compression-level must be in 1..12" in str(exits(mesh.main, [
                "plan", "--dynamic", "--run", str(tmp / f"bad-lvl-{bad_lvl}"),
                "--proxy-compression-level", bad_lvl])), f"proxy compression level {bad_lvl} rejected")

        # 6) Static grids keep network-compression-threshold=256 and omit dynamic compression JVM flags
        srun, smesh = local_mesh(tmp / "static-comp")
        check("compression" not in smesh, "static mesh.json does not add dynamic compression block")
        for srv in smesh["servers"]:
            s_props = mesh.properties(smesh, sample_settings, srv).splitlines()
            check("network-compression-threshold=256" in s_props,
                  f"static server {srv['id']} keeps network-compression-threshold=256")
            s_argv = mesh.java_args(sample_settings, "/opt/s", srv)
            check(not any(a.startswith("-Dcrowdedkingdoms.server.compressionLevel=") for a in s_argv)
                  and "-Dcrowdedkingdoms.server.nativeCompression=false" not in s_argv,
                  f"static server {srv['id']} omits dynamic compression JVM flags")


SECTIONS = {
    "mesh": [test_meter, test_slow_lines, test_layout, test_summary, test_show, test_stats, test_payload, test_switches, test_config_switches, test_hosts, test_bots, test_look, test_boxes, test_watch, test_watch_places,
             test_down, test_remote_stop, test_stage],
    "holdlog": [test_holdlog],
    "scenario": [test_scenario_units, test_headless_walker_insertion, test_isolate, test_remote_commands, test_scenario_runs,
                 test_pair_crossing_plays, test_two_server_crossing, test_four_server_loop],
    "managed_players": [test_managed_players],
    "ladder": [test_ladder_rows, test_ladder_places, test_ladder_lock, test_ladder_walk],
}
# (Added here and not in the line above it: that line is beside one another open change edits.)
SECTIONS["holdlog"].append(test_unsaved_record)
SECTIONS["holdlog"].append(test_holdlog_dynamic)
SECTIONS["holdlog"].append(test_holdlog_dynamic_multishard)
SECTIONS["mesh"].append(test_tier_guard)
SECTIONS["mesh"].extend([
    test_dynamic_plan, test_dynamic_payload, test_dynamic_up_down, test_dynamic_watch,
    test_dynamic_multishard_plan_and_payload, test_dynamic_multishard_up_down, test_dynamic_multishard_watch,
    test_dynamic_compression_flags,
])
SECTIONS["managed_players"].append(test_managed_players_guard)


def main(argv=None):
    raw = sys.argv[1:] if argv is None else argv
    wanted = [arg for arg in raw if arg != "--self-test"] or list(SECTIONS)
    failed = 0
    for section in wanted:
        if section not in SECTIONS:
            print(f"self_test: no section {section} (there are: {', '.join(SECTIONS)})")
            return 2
        for test in SECTIONS[section]:
            before = CHECKS["n"]
            try:
                test()
            except AssertionError as e:
                failed += 1
                print(f"FAIL {section} {test.__name__}: {e}")
            except Exception:  # noqa: BLE001 - a test that broke is a failure with its trace, and the rest still run
                failed += 1
                print(f"FAIL {section} {test.__name__}:\n{traceback.format_exc()}")
            else:
                print(f"ok   {section} {test.__name__} ({CHECKS['n'] - before} checks)")
    print(f"self_test: {'FAILED' if failed else 'ok'}, {CHECKS['n']} checks")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
