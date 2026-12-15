#!/usr/bin/env python3
"""Lay out, start, fill and watch a grid of CrowdyCraft servers that share one Minecraft world.

One run folder (--run) holds everything about a mesh: mesh.json (the plan), cluster.json (what every
server loads), payload/ (the files every server gets) and, for a local mesh, one folder per server.

  plan     write mesh.json and cluster.json for a grid of cols x rows servers and a default server
  layout   the plan as a table: every server's cell, machine and ports, the server across each of its lines and at each corner
  secrets-tier  which tier a secrets file's API origin is on; exit 1 unless it is dev's. Run it before a machine is made
  payload  collect the files every server needs (mod, launcher, whitelist, ages, config); refused unless the secrets file's origin is dev's
  up       start the servers (this machine for a local plan, the plan's hosts otherwise)
  switches what every server says, since its start, of the switches the payload asked for (its log, and the config it wrote back); exit 1 where one does nothing
  down     stop them
  watch    one table from every server's last meter line, and the sums; --out keeps every sample in a file
  say      run a console command on some or all servers
  stage    lay a persistent build (the mod's tools/mesh-stages) across the line of one or more pairs of servers
  bots     start the load client where it runs and add the bots, spread over the grid's servers
  boxes    where the bots wander: the whole grid, or each load client's bots near the server they joined
  botctl   send one control line to every load client and print the replies (stats, rally, activity, ...)

ladder.py beside this walks the measurement steps on a mesh that is up; scenario.py plays one of the mod's
two-server scenarios on a pair. Nothing here creates or deletes a machine (loadgen-fleet.mjs does), and no secret
is written to a file in git: the servers' crowdy.env comes from --secrets-env and stays in the run folder, mode
600. Tailscale SSH is the only way this reaches another machine.
"""
import argparse
import concurrent.futures
import copy
import hashlib
import io
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path

SEED = "7270301997446181"
GAME_PORT = 25565
LINK_PORT = 26565
COORDINATOR_PORT = 25700
CHUNKSTORE_PORT = 25710
DEFAULT_BASE_CELL_SHIFT = 5
MAX_BASE_CELL_SHIFT = 10
DEFAULT_MAX_PLAYERS = 200
DEFAULT_MAX_LOADED_CHUNKS = 2048
DEFAULT_TARGET_MSPT = 35.0
DEFAULT_PROXY_COMPRESSION_THRESHOLD = 256
DEFAULT_SIM_COMPRESSION_THRESHOLD = -1
DEFAULT_STATIC_COMPRESSION_THRESHOLD = 256
MIN_PROXY_COMPRESSION_LEVEL = 1
MAX_PROXY_COMPRESSION_LEVEL = 12
# The load clients' control port; CK_MC_CONTROL_PORT names another (two local meshes on one machine).
CONTROL_PORT = int(os.environ.get("CK_MC_CONTROL_PORT", "9100"))
REMOTE_DIR = "/opt/mc-mesh"
BOT_DIR = "/opt/ck-mc-load"


def remote_stop(wait=90, unit="mc-mesh", remote_dir=REMOTE_DIR, use_console=True):
    """Shell lines that stop a remote server the way an operator would: the console's `stop` through the step file,
    then a wait for the process to be gone, and only then systemd's stop. A SIGTERM alone ended the JVM with status
    143 and no "Stopping server" in its log (2026-11-29): nothing said the world was saved, a redstone clock across a
    line stood still after the restart, and a fleet session of such a server would stay open at CK until it expires."""
    if not use_console:
        return f"""if systemctl is-active --quiet {unit} 2>/dev/null; then
  sudo systemctl stop {unit} 2>/dev/null || true
  for i in $(seq 1 {int(wait)}); do systemctl is-active --quiet {unit} || break; sleep 1; done
  systemctl is-active --quiet {unit} && echo "still running after {int(wait)} s of systemd stop"
fi
sudo systemctl stop {unit} 2>/dev/null || true
"""
    return f"""if systemctl is-active --quiet {unit} 2>/dev/null; then
  echo 'console stop' >> {remote_dir}/steps.txt
  for i in $(seq 1 {int(wait)}); do systemctl is-active --quiet {unit} || break; sleep 1; done
  systemctl is-active --quiet {unit} && echo "still running after {int(wait)} s of the console's stop; ended by systemd"
fi
sudo systemctl stop {unit} 2>/dev/null || true
"""


QUIET_UPGRADES = r"""# This machine lives a few hours. Ubuntu upgrades packages by itself soon after a first boot, and needrestart then
# restarts the services that use an upgraded library, ours among them: every player on the server is dropped.
sudo mkdir -p /etc/needrestart/conf.d
echo "\$nrconf{restart} = 'l'; \$nrconf{kernelhints} = 0;" | sudo tee /etc/needrestart/conf.d/90-mesh.conf >/dev/null
sudo systemctl disable --now apt-daily.timer apt-daily-upgrade.timer >/dev/null 2>&1 || true
sudo systemctl stop unattended-upgrades apt-daily.service apt-daily-upgrade.service >/dev/null 2>&1 || true
"""


def offline_uuid(name):
    """Java's UUID.nameUUIDFromBytes("OfflinePlayer:" + name): the id an offline-mode server gives that name."""
    digest = bytearray(hashlib.md5(("OfflinePlayer:" + name).encode()).digest())
    digest[6] = (digest[6] & 0x0F) | 0x30
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def load(run):
    return json.loads((Path(run) / "mesh.json").read_text())


def is_dynamic(mesh):
    return bool(mesh.get("dynamic") or mesh.get("topology") == "dynamic")


def dynamic_compression(mesh):
    """Return normalized compression settings for a dynamic mesh (defaulting cleanly on older plans)."""
    raw = mesh.get("compression") if isinstance(mesh, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    proxy_threshold = raw.get("proxy_threshold")
    if proxy_threshold is None:
        proxy_threshold = DEFAULT_PROXY_COMPRESSION_THRESHOLD
    sim_threshold = raw.get("sim_threshold")
    if sim_threshold is None:
        sim_threshold = DEFAULT_SIM_COMPRESSION_THRESHOLD
    proxy_level = raw.get("proxy_level")
    native_compression = raw.get("native_compression")
    if native_compression is None:
        native_compression = True
    return {
        "proxy_threshold": proxy_threshold,
        "sim_threshold": sim_threshold,
        "proxy_level": proxy_level,
        "native_compression": bool(native_compression),
    }


def compression_threshold(mesh, server):
    """Role-specific network-compression-threshold for server.properties."""
    if not is_dynamic(mesh):
        return DEFAULT_STATIC_COMPRESSION_THRESHOLD
    comp = dynamic_compression(mesh)
    if server.get("role") == "proxy":
        return comp["proxy_threshold"]
    return comp["sim_threshold"]


def dynamic_remote_dir(node):
    return f"{REMOTE_DIR}/{node['id']}"


def dynamic_unit_name(node):
    return f"mc-mesh-{node['id']}"


def mesh_chunkstores(mesh):
    """Return ordered list of ChunkStore shard nodes from a dynamic mesh (supports legacy single-shard plans)."""
    shards = mesh.get("chunkstores")
    if shards:
        return list(shards)
    single = mesh.get("chunkstore")
    return [single] if single else []


def chunkstore_data_spec(chunkstores):
    """Ordered shard data endpoint spec: 'host:port' when N==1, 'id1=host1:port1,id2=host2:port2,...' when N>1."""
    if not chunkstores:
        return ""
    if len(chunkstores) == 1:
        cs = chunkstores[0]
        return f"{cs['host']}:{cs['port']}"
    return ",".join(f"{cs['id']}={cs['host']}:{cs['port']}" for cs in chunkstores)


def chunkstore_control_spec(chunkstores):
    """Ordered shard control endpoint spec: 'host:ctrlPort' when N==1, 'id1=host1:ctrlPort1,...' when N>1."""
    if not chunkstores:
        return ""
    if len(chunkstores) == 1:
        cs = chunkstores[0]
        ctrl = cs.get("control_port") or (cs["port"] + 1)
        return f"{cs['host']}:{ctrl}"
    return ",".join(
        f"{cs['id']}={cs['host']}:{cs.get('control_port') or (cs['port'] + 1)}"
        for cs in chunkstores
    )


def dynamic_start_stages(mesh, only=None):
    """Ordered [(stage_name, [node, ...])] for dynamic startup: Coordinator -> Chunk Store -> Sim Pool -> Proxies."""
    def keep(nodes):
        return [n for n in nodes if n and (only is None or n["id"] in only)]

    stages = [
        ("coordinator", keep([mesh.get("coordinator")])),
        ("chunkstore", keep(mesh_chunkstores(mesh))),
        ("sim", keep(mesh.get("sims") or [])),
        ("proxy", keep(mesh.get("proxies") or [])),
    ]
    return [(name, nodes) for name, nodes in stages if nodes]


def dynamic_stop_stages(mesh, only=None):
    """Reverse dependency order for dynamic shutdown: Proxies -> Sim Pool -> Chunk Store -> Coordinator."""
    return list(reversed(dynamic_start_stages(mesh, only)))


def dynamic_nodes(mesh):
    return [node for _, nodes in dynamic_start_stages(mesh) for node in nodes]


def parse_host_port(raw, default_port):
    """Parse 'host:port', '[ipv6]:port', or 'host' -> (host, int port)."""
    raw = raw.strip()
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            sys.exit(f"bad host:port: {raw}")
        host = raw[1:end]
        rest = raw[end + 1:]
        if rest.startswith(":"):
            port = int(rest[1:])
        elif not rest:
            port = default_port
        else:
            sys.exit(f"bad host:port: {raw}")
    elif ":" in raw:
        host, _, port_s = raw.rpartition(":")
        port = int(port_s)
    else:
        host, port = raw, default_port
    if not host or not (1 <= port <= 65535):
        sys.exit(f"bad host:port: {raw}")
    return host, port


def parse_node_spec(raw, default_id, default_port):
    """Parse a CLI node spec: 'id=host:port@ssh', 'id=host:port', 'id=host', 'host:port@ssh', 'host:port', or 'id'.
    Returns {id, host (or None), port (or None), ssh (or None)}."""
    raw = raw.strip()
    if not raw:
        sys.exit("empty node specification")
    node_id = default_id
    endpoint = None
    if "=" in raw:
        node_id, _, endpoint = raw.partition("=")
        node_id = node_id.strip()
        endpoint = endpoint.strip()
        if not node_id:
            sys.exit(f"missing node id in {raw}")
    elif any(ch in raw for ch in (":", ".", "@")):
        endpoint = raw
    else:
        return {"id": raw, "host": None, "port": None, "ssh": None}
    ssh_addr = None
    if "@" in endpoint:
        endpoint, _, ssh_addr = endpoint.rpartition("@")
        ssh_addr = ssh_addr.strip() or None
    host, port = parse_host_port(endpoint, default_port)
    return {"id": node_id, "host": host, "port": port, "ssh": ssh_addr}


def grid_servers(mesh):
    if is_dynamic(mesh):
        return list(mesh.get("proxies") or mesh.get("sims") or [])
    return [s for s in mesh["servers"] if not s.get("default")]


def utc(seconds=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path, default=None):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else default


def run_record(run):
    """What `payload` said this run folder measures (run.json): the label, the session mode, the mod jar's sha256."""
    return read_json(Path(run) / "run.json", {})


# ----- machines -----

def cmd_hosts(args):
    """From loadgen-fleet.mjs's state files: hosts.txt for the game servers, generators.txt for the load clients."""
    run = Path(args.run)
    run.mkdir(parents=True, exist_ok=True)
    for state, out in ((args.game_state, "hosts.txt"), (args.loadgen_state, "generators.txt")):
        if not state:
            continue
        vms = []
        for path in state.split(","):
            vms += json.loads(Path(path).read_text())["vms"]
        lines = []
        ready = [vm for vm in vms if vm.get("ip") and vm.get("tailnetIp")]
        if out == "generators.txt" and args.clients_in_all:
            if args.clients > 1:
                sys.exit("hosts: --clients is so many a generator and --clients-in-all so many over all of them: one or the other")
            if not ready:
                sys.exit("hosts: --clients-in-all needs --loadgen-state with a machine that has its addresses")
        # --clients-in-all: the clients go to the machines in runs, the first machine the first run, as evenly as
        # they divide: nine over three machines is one row of a 3 x 3 a machine. A client is named by its number in
        # all (-c0, -c1, ...), which is its place in generators.txt and so the grid server whose bots `bots` gives it.
        share = [len(range(k, args.clients_in_all, len(ready))) for k in range(len(ready))] if out == "generators.txt" and args.clients_in_all else []
        numbered = 0
        for vm in vms:
            if not vm.get("ip") or not vm.get("tailnetIp"):
                print(f"{vm['name']} has no address yet; left out")
                continue
            # name, the address servers and bots use (public, or the tailnet's with --tailnet), the address this machine uses
            row = f"{vm['name']} {vm['tailnetIp'] if args.tailnet else vm['ip']} {vm['tailnetIp']}"
            if share:
                count = share[ready.index(vm)]
                lines += [f"{vm['name']}-c{numbered + k} {row.split()[1]} {vm['tailnetIp']}:{CONTROL_PORT + k}" for k in range(count)]
                numbered += count
                continue
            if out == "generators.txt" and args.clients > 1:
                # Several load clients on one machine, each on a control port of its own: with as many clients as the
                # grid has servers, `bots` gives each client the bots of one server, so a `bounds` sent to one client
                # (botctl --only) moves one cell's bots.
                lines += [f"{vm['name']}-c{k} {row.split()[1]} {vm['tailnetIp']}:{CONTROL_PORT + k}" for k in range(args.clients)]
                continue
            lines.append(row)
        (run / out).write_text("\n".join(lines) + "\n")
        print(f"{out}: {len(lines)} machines")
    if args.default_on_generator:
        # The default server holds no players: with one game machine a cell it can run beside the load client. `plan`
        # gives the first host to the default, so the first generator goes first in hosts.txt.
        gens = [line.split() for line in (run / "generators.txt").read_text().splitlines() if line.strip()] if (run / "generators.txt").exists() else []
        if not gens:
            sys.exit("hosts: --default-on-generator needs --loadgen-state with a machine in it")
        # A generator's row may name a client and a control port (--clients): the server's row is the machine's.
        first = f"{re.sub(r'-c[0-9]+$', '', gens[0][0]) if args.clients > 1 or args.clients_in_all else gens[0][0]} {gens[0][1]} {gens[0][2].split(':')[0]}"
        rest = [line for line in (run / "hosts.txt").read_text().splitlines() if line.strip() and line != first]
        (run / "hosts.txt").write_text("\n".join([first] + rest) + "\n")
        print(f"hosts.txt: the default server goes on {first.split()[0]}, beside its load client ({len(rest)} machines for the grid)")
    # Who may reach the game and link ports besides the tailnet: every machine of the run, by its public address.
    allow = []
    for name in ("hosts.txt", "generators.txt"):
        if (run / name).exists():
            allow += [line.split()[1] for line in (run / name).read_text().splitlines() if line.strip()]
    (run / "allow.json").write_text(json.dumps(sorted(set(allow))))


def cmd_gen_install(args):
    """Builds the load client on every generator from this checkout's source and runs it as a service."""
    run = Path(args.run)
    gens = generators(run, load(run))
    source = Path(__file__).resolve().parents[1] / "cpp"
    archive = run / "ck-mc-load-src.tar"
    subprocess.run(["tar", "-cf", str(archive), "--exclude", "build", "-C", str(source), "."], check=True)

    # The load client is built once a machine; each client of that machine (generators.txt may name several, each
    # with a control port of its own) is a service of its own with a journal of its own.
    machines = {}
    for gen in gens:
        machines.setdefault(gen["ssh"], []).append(gen)

    def unit_of(gen):
        return "\n".join([
            "[Unit]", f"Description={gen['unit']}", "After=network-online.target", "[Service]", f"WorkingDirectory={BOT_DIR}", "User=ubuntu",
            "LimitNOFILE=200000",
            f"ExecStart={BOT_DIR}/build/ck-mc-load --control {gen['ssh']}:{gen['port']} --threads {args.threads} --journal {BOT_DIR}/{gen['journal']}",
            "Restart=on-failure", "RestartSec=2", f"StandardOutput=append:{BOT_DIR}/{gen['unit']}.log", f"StandardError=append:{BOT_DIR}/{gen['unit']}.log",
            "[Install]", "WantedBy=multi-user.target", ""])

    def install(first):
        clients = machines[first["ssh"]]
        with open(archive, "rb") as file:
            copy = subprocess.run(["tailscale", "ssh", f"ubuntu@{first['ssh']}", "cat > /tmp/ck-mc-load-src.tar"], stdin=file, capture_output=True, timeout=300)
        if copy.returncode != 0:
            raise RuntimeError("copy: " + copy.stderr.decode(errors="replace").strip()[-200:])
        names = " ".join(gen["unit"] for gen in clients)
        units = "".join(f"sudo tee /etc/systemd/system/{gen['unit']}.service >/dev/null <<'UNIT'\n{unit_of(gen)}UNIT\n" for gen in clients)
        script = f"""set -euo pipefail
{QUIET_UPGRADES}if ! command -v cmake >/dev/null 2>&1 || ! command -v g++ >/dev/null 2>&1; then
  sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 update -qq >/tmp/apt-build.log 2>&1
  sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -qq cmake g++ make libssl-dev zlib1g-dev >>/tmp/apt-build.log 2>&1
fi
for unit in $(systemctl list-units --all --plain --no-legend 'ck-mc-load*' | cut -d' ' -f1); do sudo systemctl stop $unit 2>/dev/null || true; done
for unit in /etc/systemd/system/ck-mc-load*.service; do [ -e "$unit" ] && sudo systemctl disable $(basename $unit) >/dev/null 2>&1; sudo rm -f $unit; done
sudo mkdir -p {BOT_DIR}
sudo chown -R ubuntu:ubuntu {BOT_DIR}
rm -rf {BOT_DIR}/src-tree && mkdir -p {BOT_DIR}/src-tree && tar -xf /tmp/ck-mc-load-src.tar -C {BOT_DIR}/src-tree
cmake -S {BOT_DIR}/src-tree -B {BOT_DIR}/build -DCMAKE_BUILD_TYPE=Release >/tmp/ck-mc-load-cmake.log 2>&1
cmake --build {BOT_DIR}/build -j 4 >/tmp/ck-mc-load-build.log 2>&1 || {{ tail -30 /tmp/ck-mc-load-build.log; exit 1; }}
{BOT_DIR}/build/protocol_test | tail -1
{units}sudo systemctl daemon-reload
sudo systemctl restart {names}
sleep 1
echo $(systemctl is-active {names})
"""
        return ssh(first, "bash -s", timeout=900, input=script).strip().splitlines()[-2:]

    done = each([clients[0] for clients in machines.values()], install, "gen-install", workers=len(machines))
    for name, lines in sorted(done.items()):
        print(name, " | ".join(lines))


# ----- plan -----

def plan_dynamic(args):
    """Generate a dynamic meshing plan (mesh.json + cluster.json) with Coordinator, Chunk Store, Proxies, and Sim Pool."""
    run = Path(args.run)
    run.mkdir(parents=True, exist_ok=True)
    shift = args.base_cell_shift
    if not (0 <= shift <= MAX_BASE_CELL_SHIFT):
        sys.exit(f"plan --dynamic: --base-cell-shift must be in 0..{MAX_BASE_CELL_SHIFT}, got {shift}")
    if args.active_sims < 1:
        sys.exit(f"plan --dynamic: --active-sims must be >= 1, got {args.active_sims}")
    if args.standby_sims < 0:
        sys.exit(f"plan --dynamic: --standby-sims must be >= 0, got {args.standby_sims}")
    if args.max_players < 1:
        sys.exit(f"plan --dynamic: --max-players must be >= 1, got {args.max_players}")
    if args.max_loaded_chunks < 1:
        sys.exit(f"plan --dynamic: --max-loaded-chunks must be >= 1, got {args.max_loaded_chunks}")
    if args.target_mspt <= 0:
        sys.exit(f"plan --dynamic: --target-mspt must be > 0, got {args.target_mspt}")
    if args.wal_checkpoint_interval_ms is not None and args.wal_checkpoint_interval_ms < 0:
        sys.exit(f"plan --dynamic: --wal-checkpoint-interval-ms must be >= 0, got {args.wal_checkpoint_interval_ms}")
    if args.wal_soft_limit_mb is not None and args.wal_soft_limit_mb < 1:
        sys.exit(f"plan --dynamic: --wal-soft-limit-mb must be >= 1, got {args.wal_soft_limit_mb}")
    if args.wal_hard_limit_mb is not None and args.wal_hard_limit_mb < 1:
        sys.exit(f"plan --dynamic: --wal-hard-limit-mb must be >= 1, got {args.wal_hard_limit_mb}")
    if (args.wal_soft_limit_mb is not None and args.wal_hard_limit_mb is not None
            and args.wal_hard_limit_mb < args.wal_soft_limit_mb):
        sys.exit(f"plan --dynamic: --wal-hard-limit-mb ({args.wal_hard_limit_mb}) must be >= --wal-soft-limit-mb ({args.wal_soft_limit_mb})")
    proxy_comp_threshold = args.proxy_compression_threshold
    sim_comp_threshold = args.sim_compression_threshold
    proxy_comp_level = args.proxy_compression_level
    native_compression = not bool(args.no_native_compression)
    if proxy_comp_threshold < -1:
        sys.exit(f"plan --dynamic: --proxy-compression-threshold must be >= -1, got {proxy_comp_threshold}")
    if sim_comp_threshold < -1:
        sys.exit(f"plan --dynamic: --sim-compression-threshold must be >= -1, got {sim_comp_threshold}")
    if proxy_comp_level is not None and not (MIN_PROXY_COMPRESSION_LEVEL <= proxy_comp_level <= MAX_PROXY_COMPRESSION_LEVEL):
        sys.exit(
            f"plan --dynamic: --proxy-compression-level must be in "
            f"{MIN_PROXY_COMPRESSION_LEVEL}..{MAX_PROXY_COMPRESSION_LEVEL}, got {proxy_comp_level}"
        )

    raw_proxies = list(args.proxy or [])
    if not raw_proxies:
        if args.proxies < 1:
            sys.exit(f"plan --dynamic: at least 1 proxy is required (--proxy or --proxies >= 1)")
        proxy_specs = [{"id": f"proxy-{i + 1}", "host": None, "port": None, "ssh": None} for i in range(args.proxies)]
    else:
        proxy_specs = [parse_node_spec(raw, f"proxy-{i + 1}", GAME_PORT) for i, raw in enumerate(raw_proxies)]

    coord_spec = (parse_node_spec(args.coordinator, args.coordinator_id, COORDINATOR_PORT)
                  if args.coordinator else {"id": args.coordinator_id, "host": None, "port": None, "ssh": None})
    if args.coordinator and "=" not in args.coordinator:
        coord_spec["id"] = args.coordinator_id

    raw_chunkstores = list(args.chunkstore or [])
    if raw_chunkstores and args.chunkstores is not None:
        sys.exit("plan --dynamic: --chunkstore and --chunkstores cannot be combined")
    if not raw_chunkstores:
        cs_count = 1 if args.chunkstores is None else args.chunkstores
        if cs_count < 1:
            sys.exit(f"plan --dynamic: --chunkstores must be >= 1, got {cs_count}")
        if cs_count > 1 and args.chunkstore_id is not None:
            sys.exit("plan --dynamic: --chunkstore-id cannot be used with multiple chunkstore shards; "
                     "name each shard with --chunkstore <id>=...")
        if cs_count == 1:
            cs_specs = [{"id": args.chunkstore_id or "chunkstore-1", "host": None, "port": None, "ssh": None}]
        else:
            cs_specs = [{"id": f"chunkstore-{i + 1}", "host": None, "port": None, "ssh": None} for i in range(cs_count)]
    else:
        if len(raw_chunkstores) > 1 and args.chunkstore_id is not None:
            sys.exit("plan --dynamic: --chunkstore-id cannot be used with multiple chunkstore shards; "
                     "name each shard with --chunkstore <id>=...")
        cs_specs = []
        for i, raw in enumerate(raw_chunkstores):
            default_id = (args.chunkstore_id or "chunkstore-1") if len(raw_chunkstores) == 1 else f"chunkstore-{i + 1}"
            spec = parse_node_spec(raw, default_id, CHUNKSTORE_PORT)
            if len(raw_chunkstores) == 1 and args.chunkstore_id is not None and spec["id"] != args.chunkstore_id:
                sys.exit(f"plan --dynamic: --chunkstore-id ({args.chunkstore_id}) conflicts with --chunkstore id ({spec['id']})")
            cs_specs.append(spec)
    for spec in cs_specs:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", spec["id"]):
            sys.exit(f"plan --dynamic: invalid chunkstore id {spec['id']!r} (use letters, digits, '.', '_' or '-')")

    sim_active_specs = [{"id": f"sim-{i + 1}", "host": None, "port": None, "ssh": None, "pool_state": "active"} for i in range(args.active_sims)]
    sim_standby_specs = [{"id": f"standby-{i + 1}", "host": None, "port": None, "ssh": None, "pool_state": "standby"} for i in range(args.standby_sims)]

    all_ids = [coord_spec["id"]] + [c["id"] for c in cs_specs] + [p["id"] for p in proxy_specs] + [s["id"] for s in sim_active_specs + sim_standby_specs]
    if len(set(all_ids)) != len(all_ids):
        sys.exit(f"plan --dynamic: duplicate node id in {', '.join(all_ids)}")

    hosts = None
    if args.hosts:
        hosts = [line.split() for line in Path(args.hosts).read_text().splitlines() if line.strip() and not line.startswith("#")]
    host_cursor = [0]
    local = hosts is None and all(spec["host"] is None for spec in [coord_spec] + cs_specs + proxy_specs)
    need_from_hosts = sum(1 for spec in [coord_spec] + cs_specs + proxy_specs + sim_active_specs + sim_standby_specs if spec["host"] is None)
    if hosts is not None and len(hosts) < need_from_hosts:
        cs_word = "chunkstore" if len(cs_specs) == 1 else f"{len(cs_specs)} chunkstore"
        sys.exit(f"{args.hosts} names {len(hosts)} hosts; this dynamic plan needs {need_from_hosts} "
                 f"(coordinator + {cs_word} + {len(proxy_specs)} proxy + {len(sim_active_specs)} active sim + {len(sim_standby_specs)} standby sim)")

    def place_node(spec, role, default_local_port, default_remote_port, with_link=False):
        if spec["host"] is not None:
            bind = "127.0.0.1" if is_loopback(spec["host"]) else "0.0.0.0"
            node = {"id": spec["id"], "role": role, "host": spec["host"], "bind": bind,
                    "port": spec["port"] or default_remote_port, "ssh": spec["ssh"] or (None if is_loopback(spec["host"]) else spec["host"])}
        elif hosts is None:
            node = {"id": spec["id"], "role": role, "host": "127.0.0.1", "bind": "127.0.0.1",
                    "port": spec["port"] or default_local_port, "ssh": None}
        else:
            row = hosts[host_cursor[0]]
            host_cursor[0] += 1
            node = {"id": spec["id"], "role": role, "host": row[1], "bind": "0.0.0.0",
                    "port": spec["port"] or default_remote_port, "ssh": row[2] if len(row) > 2 else row[1], "vm": row[0]}
        if with_link:
            node["link"] = (node["port"] + 1000) if node["ssh"] is None else LINK_PORT
        return node

    base_port = args.local_port
    coordinator = place_node(coord_spec, "coordinator", base_port, COORDINATOR_PORT, with_link=False)
    coordinator["state_dir"] = args.coordinator_state_dir or (
        str(local_folder(run, coordinator) / "state") if coordinator["ssh"] is None else f"{dynamic_remote_dir(coordinator)}/state"
    )
    coordinator["base_cell_shift"] = shift
    coordinator["max_players"] = args.max_players
    coordinator["max_loaded_chunks"] = args.max_loaded_chunks
    coordinator["target_mspt"] = args.target_mspt
    coordinator["idle_release_ms"] = args.idle_release_ms
    coordinator["auto_balance"] = bool(args.auto_balance)
    if args.split_players is not None:
        coordinator["split_players"] = args.split_players
    if args.split_mspt is not None:
        coordinator["split_mspt"] = args.split_mspt
    if args.split_sustained_ms is not None:
        coordinator["split_sustained_ms"] = args.split_sustained_ms
    if args.min_split_dwell_ms is not None:
        coordinator["min_split_dwell_ms"] = args.min_split_dwell_ms
    if args.merge_sustained_ms is not None:
        coordinator["merge_sustained_ms"] = args.merge_sustained_ms
    if args.max_concurrent_migrations is not None:
        coordinator["max_concurrent_migrations"] = args.max_concurrent_migrations
    if args.max_connections is not None:
        coordinator["max_connections"] = args.max_connections
    if args.max_handshakes is not None:
        coordinator["max_handshakes"] = args.max_handshakes
    if args.outbound_queue is not None:
        coordinator["outbound_queue"] = args.outbound_queue
    if args.relay_start_limit_ms is not None:
        coordinator["relay_start_limit_ms"] = args.relay_start_limit_ms

    chunkstores = []
    for i, spec in enumerate(cs_specs):
        cs = place_node(spec, "chunkstore", base_port + 10 + 2 * i, CHUNKSTORE_PORT, with_link=False)
        cs["control_port"] = cs["port"] + 1
        cs["coordinator_id"] = coordinator["id"]
        cs["base_cell_shift"] = shift
        if args.read_pool_size is not None:
            cs["read_pool_size"] = args.read_pool_size
        if args.max_connections is not None:
            cs["max_connections"] = args.max_connections
        if args.max_handshakes is not None:
            cs["max_handshakes"] = args.max_handshakes
        if args.wal_checkpoint_interval_ms is not None:
            cs["wal_checkpoint_interval_ms"] = args.wal_checkpoint_interval_ms
        if args.wal_soft_limit_mb is not None:
            cs["wal_soft_limit_mb"] = args.wal_soft_limit_mb
        if args.wal_hard_limit_mb is not None:
            cs["wal_hard_limit_mb"] = args.wal_hard_limit_mb
        cs["s3_bucket"] = args.chunkstore_s3_bucket or None
        chunkstores.append(cs)

    # Assign per-shard data directories: when multiple shards share a host (including local), isolate under <dir>/<id>.
    cs_host_counts = {}
    for cs in chunkstores:
        key = cs["ssh"] or cs["host"]
        cs_host_counts[key] = cs_host_counts.get(key, 0) + 1
    for cs in chunkstores:
        if args.chunkstore_data_dir:
            key = cs["ssh"] or cs["host"]
            if len(chunkstores) > 1 and (cs["ssh"] is None or cs_host_counts[key] > 1):
                cs["data_dir"] = str(Path(args.chunkstore_data_dir) / cs["id"])
            else:
                cs["data_dir"] = args.chunkstore_data_dir
        else:
            cs["data_dir"] = (
                str(local_folder(run, cs) / "data") if cs["ssh"] is None else f"{dynamic_remote_dir(cs)}/data"
            )

    chunkstore = chunkstores[0]
    coordinator["chunkstore_control"] = chunkstore_control_spec(chunkstores)
    if len(chunkstores) == 1:
        coordinator["chunkstore_id"] = chunkstore["id"]
    else:
        coordinator["chunkstore_ids"] = [cs["id"] for cs in chunkstores]

    cell_chunks = 1 << shift
    cols = max(1, math.ceil(math.sqrt(len(sim_active_specs))))
    rows = max(1, math.ceil(len(sim_active_specs) / cols))

    mc_base_port = max(base_port + 20, base_port + 10 + 2 * len(chunkstores))
    proxies = []
    for i, spec in enumerate(proxy_specs):
        proxies.append(place_node(spec, "proxy", mc_base_port + i, GAME_PORT, with_link=True))

    active_sims = []
    for i, spec in enumerate(sim_active_specs):
        sim = place_node(spec, "sim", mc_base_port + len(proxies) + i, GAME_PORT, with_link=True)
        col, row = i % cols, i // cols
        min_cx = args.origin_chunk_x + col * cell_chunks
        min_cz = args.origin_chunk_z + row * cell_chunks
        sim.update(
            pool_state="active",
            minChunkX=min_cx, maxChunkX=min_cx + cell_chunks - 1,
            minChunkZ=min_cz, maxChunkZ=min_cz + cell_chunks - 1,
            initialCell={"dimension": "minecraft:overworld", "depth": 0, "x": min_cx >> shift, "z": min_cz >> shift},
        )
        active_sims.append(sim)

    standby_sims = []
    for i, spec in enumerate(sim_standby_specs):
        sim = place_node(spec, "sim", mc_base_port + len(proxies) + len(active_sims) + i, GAME_PORT, with_link=True)
        sim["pool_state"] = "standby"
        standby_sims.append(sim)

    # Guard against accidental (host, port) collisions across coordinator, chunkstore data/control, proxies, and sims.
    used_ports = {}
    def claim_port(host, port, label):
        key = (host, port)
        if key in used_ports:
            sys.exit(f"plan --dynamic: port collision on {host}:{port} ({used_ports[key]} vs {label})")
        used_ports[key] = label

    claim_port(coordinator["host"], coordinator["port"], f"{coordinator['id']} (coordinator)")
    for cs in chunkstores:
        claim_port(cs["host"], cs["port"], f"{cs['id']} (data)")
        claim_port(cs["host"], cs["control_port"], f"{cs['id']} (control)")
    for node in proxies + active_sims + standby_sims:
        claim_port(node["host"], node["port"], f"{node['id']} (game)")
        claim_port(node["host"], node["link"], f"{node['id']} (link)")

    sims = active_sims + standby_sims
    servers = sims + proxies
    sim_pool = {
        "base_cell_shift": shift,
        "max_players": args.max_players,
        "max_loaded_chunks": args.max_loaded_chunks,
        "target_mspt": args.target_mspt,
        "active": active_sims,
        "standby": standby_sims,
    }
    compression = {
        "proxy_threshold": proxy_comp_threshold,
        "sim_threshold": sim_comp_threshold,
        "proxy_level": proxy_comp_level,
        "native_compression": native_compression,
    }
    mesh = {
        "name": args.name,
        "topology": "dynamic",
        "dynamic": True,
        "local": local,
        "margin": args.margin,
        "base_cell_shift": shift,
        "cell": cell_chunks,
        "cols": cols,
        "rows": rows,
        "originChunkX": args.origin_chunk_x,
        "originChunkZ": args.origin_chunk_z,
        "compression": compression,
        "coordinator": coordinator,
        "chunkstore": chunkstore,
        "chunkstores": chunkstores,
        "proxies": proxies,
        "sim_pool": sim_pool,
        "sims": sims,
        "servers": servers,
    }
    (run / "mesh.json").write_text(json.dumps(mesh, indent=1))

    cs_data_spec = chunkstore_data_spec(chunkstores)
    cluster = {
        "name": args.name,
        "topology": "dynamic",
        "margin_blocks": args.margin,
        "base_cell_shift": shift,
        "coordinator": {
            "id": coordinator["id"],
            "address": f"{coordinator['host']}:{coordinator['port']}",
            "state_dir": coordinator["state_dir"],
        },
        "chunkstore": {
            "id": chunkstore["id"],
            "address": cs_data_spec,
            "data_dir": chunkstore["data_dir"],
            **({"s3_bucket": chunkstore["s3_bucket"]} if chunkstore["s3_bucket"] else {}),
        },
        "chunkstores": [
            {
                "id": cs["id"],
                "host": cs["host"],
                "port": cs["port"],
                "control_port": cs["control_port"],
                "address": f"{cs['host']}:{cs['port']}",
                "control_address": f"{cs['host']}:{cs['control_port']}",
                "data_dir": cs["data_dir"],
                **({"s3_bucket": cs["s3_bucket"]} if cs.get("s3_bucket") else {}),
                **({"ssh": cs["ssh"]} if cs.get("ssh") is not None else {}),
                **({"vm": cs["vm"]} if cs.get("vm") else {}),
                **({"wal_checkpoint_interval_ms": cs["wal_checkpoint_interval_ms"]} if cs.get("wal_checkpoint_interval_ms") is not None else {}),
                **({"wal_soft_limit_mb": cs["wal_soft_limit_mb"]} if cs.get("wal_soft_limit_mb") is not None else {}),
                **({"wal_hard_limit_mb": cs["wal_hard_limit_mb"]} if cs.get("wal_hard_limit_mb") is not None else {}),
            }
            for cs in chunkstores
        ],
        "sim_pool": {
            "base_cell_shift": shift,
            "max_players": args.max_players,
            "max_loaded_chunks": args.max_loaded_chunks,
            "target_mspt": args.target_mspt,
            "active": [s["id"] for s in active_sims],
            "standby": [s["id"] for s in standby_sims],
        },
        "proxies": [
            {"id": p["id"], "role": "proxy", "address": f"{p['host']}:{p['port']}",
             "internal_address": f"{p['host']}:{p['port']}", "link": f"{p['host']}:{p['link']}"}
            for p in proxies
        ],
        "servers": [],
    }
    for sim in active_sims:
        cluster["servers"].append({
            "id": sim["id"],
            "role": "sim",
            "pool_state": "active",
            "address": f"{sim['host']}:{sim['port']}",
            "internal_address": f"{sim['host']}:{sim['port']}",
            "link": f"{sim['host']}:{sim['link']}",
            "ranges": [{"dimension": "minecraft:overworld", "min_chunk_x": sim["minChunkX"], "max_chunk_x": sim["maxChunkX"],
                        "min_chunk_z": sim["minChunkZ"], "max_chunk_z": sim["maxChunkZ"]}],
            "cells": [sim["initialCell"]],
        })
    for sim in standby_sims:
        cluster["servers"].append({
            "id": sim["id"],
            "role": "sim",
            "pool_state": "standby",
            "address": f"{sim['host']}:{sim['port']}",
            "internal_address": f"{sim['host']}:{sim['port']}",
            "link": f"{sim['host']}:{sim['link']}",
            "ranges": [],
            "cells": [],
        })
    (run / "cluster.json").write_text(json.dumps(cluster, indent=1))
    if len(chunkstores) == 1:
        cs_summary = (f"chunkstore {chunkstore['id']} ({chunkstore['host']}:{chunkstore['port']}"
                      f"{', s3=' + chunkstore['s3_bucket'] if chunkstore['s3_bucket'] else ''})")
    else:
        cs_summary = (f"{len(chunkstores)} chunkstores ("
                      + ", ".join(f"{cs['id']}={cs['host']}:{cs['port']}" for cs in chunkstores)
                      + (f"; s3={chunkstore['s3_bucket']}" if chunkstore["s3_bucket"] else "")
                      + ")")
    comp_parts = [f"proxy={proxy_comp_threshold}", f"sim={sim_comp_threshold}"]
    if proxy_comp_level is not None:
        comp_parts.append(f"level={proxy_comp_level}")
    if not native_compression:
        comp_parts.append("native=off")
    print(f"{args.name} (dynamic): coordinator {coordinator['id']} ({coordinator['host']}:{coordinator['port']}), "
          f"{cs_summary}, "
          f"{len(proxies)} proxy ({', '.join(p['id'] for p in proxies)}), "
          f"sim pool {len(active_sims)} active + {len(standby_sims)} standby "
          f"(base_cell_shift={shift} [{cell_chunks}x{cell_chunks} chunks], max_players={args.max_players}, "
          f"max_loaded_chunks={args.max_loaded_chunks}, target_mspt={args.target_mspt:g}); "
          f"compression({', '.join(comp_parts)}); "
          f"{'local' if local else 'remote'}")


def cmd_plan(args):
    if getattr(args, "dynamic", False):
        return plan_dynamic(args)
    if args.cols is None or args.rows is None:
        sys.exit("plan: --cols and --rows are required unless --dynamic is set")
    run = Path(args.run)
    run.mkdir(parents=True, exist_ok=True)
    names = {}
    for item in args.name_cell or []:
        where, name = item.split("=")
        col, row = (int(v) for v in where.split(","))
        names[(col, row)] = name
    hosts = None
    if args.hosts:
        hosts = [line.split() for line in Path(args.hosts).read_text().splitlines() if line.strip() and not line.startswith("#")]
        need = args.cols * args.rows + 1
        if len(hosts) < need:
            sys.exit(f"{args.hosts} names {len(hosts)} hosts; a {args.cols}x{args.rows} grid and its default need {need}")
    servers = []
    # A grid grown from an earlier one (a 2 x 2 made a 3 x 3): a server that plan had keeps its machine, which holds
    # its world and its block cache; the others take the machines left, in order.
    kept, ranges = {}, {}
    if args.keep_machines_of:
        if hosts is None:
            sys.exit("plan: --keep-machines-of goes with --hosts")
        for server in json.loads(Path(args.keep_machines_of).read_text())["servers"]:
            if server.get("vm"):
                kept[server["id"]] = server["vm"]
                ranges[server["id"]] = tuple(server.get(key) for key in ("minChunkX", "maxChunkX", "minChunkZ", "maxChunkZ"))
        named = {row[0] for row in hosts}
        gone = sorted(f"{sid} ({vm})" for sid, vm in kept.items() if vm not in named)
        if gone:
            sys.exit(f"plan: {args.keep_machines_of} has {', '.join(gone)}, and {args.hosts} does not name {'that machine' if len(gone) == 1 else 'those machines'}")
    free = [row for row in hosts or [] if row[0] not in kept.values()]

    def place(index, sid):
        if hosts is None:
            return {"id": sid, "host": "127.0.0.1", "bind": "127.0.0.1", "port": args.local_port + index, "link": args.local_port + 1000 + index,
                    "ssh": None}
        if args.keep_machines_of:
            if sid in kept:
                row = next(row for row in hosts if row[0] == kept[sid])
            elif free:
                row = free.pop(0)
            else:
                sys.exit(f"plan: no machine left for {sid}: {args.hosts} names {len(hosts)} and the kept ones take {len(kept)}")
        else:
            row = hosts[index]
        # name, the address the servers and the bots use, and the address this machine reaches it by (ssh, a watching client)
        return {"id": sid, "host": row[1], "bind": "0.0.0.0", "port": GAME_PORT, "link": LINK_PORT, "ssh": row[2] if len(row) > 2 else row[1],
                "vm": row[0]}

    # The default runs everything outside the grid and holds no players: first, so it is the first host.
    out = place(0, "out")
    out["default"] = True
    servers.append(out)
    index = 1
    for row in range(args.rows):
        for col in range(args.cols):
            server = place(index, names.get((col, row), f"s{row:02d}{col:02d}"))
            server.update(col=col, row=row,
                          minChunkX=args.origin_chunk_x + col * args.cell, maxChunkX=args.origin_chunk_x + (col + 1) * args.cell - 1,
                          minChunkZ=args.origin_chunk_z + row * args.cell, maxChunkZ=args.origin_chunk_z + (row + 1) * args.cell - 1)
            servers.append(server)
            index += 1
            was = ranges.get(server["id"])
            if was and was != (server["minChunkX"], server["maxChunkX"], server["minChunkZ"], server["maxChunkZ"]):
                sys.exit(f"plan: {server['id']} was chunks x {was[0]}..{was[1]}, z {was[2]}..{was[3]} in {args.keep_machines_of} and would be x {server['minChunkX']}..{server['maxChunkX']}, "
                         f"z {server['minChunkZ']}..{server['maxChunkZ']}: its machine holds another cell's world. Keep the origin and the cell, or plan without --keep-machines-of")
    mesh = {"name": args.name, "cols": args.cols, "rows": args.rows, "cell": args.cell, "originChunkX": args.origin_chunk_x,
            "originChunkZ": args.origin_chunk_z, "margin": args.margin, "local": hosts is None, "servers": servers}
    (run / "mesh.json").write_text(json.dumps(mesh, indent=1))
    cluster = {"name": args.name, "margin_blocks": args.margin, "servers": []}
    for server in servers:
        entry = {"id": server["id"], "address": f"{server['host']}:{server['port']}", "internal_address": f"{server['host']}:{server['port']}",
                 "link": f"{server['host']}:{server['link']}"}
        if server.get("default"):
            entry["default"] = True
        else:
            entry["ranges"] = [{"dimension": "minecraft:overworld", "min_chunk_x": server["minChunkX"], "max_chunk_x": server["maxChunkX"],
                                "min_chunk_z": server["minChunkZ"], "max_chunk_z": server["maxChunkZ"]}]
        cluster["servers"].append(entry)
    (run / "cluster.json").write_text(json.dumps(cluster, indent=1))
    x0, z0, x1, z1 = bounds(mesh)
    print(f"{args.name}: {args.cols}x{args.rows} servers of {args.cell} chunks ({args.cell * 16} blocks), blocks x {x0}..{x1}, z {z0}..{z1}, "
          f"and a default; {'local' if hosts is None else 'on ' + args.hosts}")
    print("plan: " + "; ".join(f"{place}: {', '.join(ids)}" for place, ids in places(mesh).items()) + " (`layout` prints every server's lines and neighbours)")


def bounds(mesh):
    x0 = mesh["originChunkX"] * 16
    z0 = mesh["originChunkZ"] * 16
    return x0, z0, x0 + mesh["cols"] * mesh["cell"] * 16 - 1, z0 + mesh["rows"] * mesh["cell"] * 16 - 1


# A server's four lines, by the side its neighbour is on: (side, columns east, rows south). North is the lower z.
SIDES = (("west", -1, 0), ("east", 1, 0), ("north", 0, -1), ("south", 0, 1))
# What a server is called by the lines it has: one on every side, on three, on two that meet, and on a grid one
# cell wide two that face each other, one, or none.
PLACES = ("centre", "edge", "corner", "strip", "end", "alone")


def neighbours(mesh):
    """{id: ...} for every grid server: the server across each of its four lines (None where the grid ends and the
    default server's ground begins), the servers it meets at a corner only, how many lines it has, and its place:
    centre (a neighbour on every side), edge (on three), corner (on two that meet). The middle cell of a 3 x 3 is
    the first server with four line neighbours and four corners; on a 2 x 2 every server is a corner."""
    by = {(s["col"], s["row"]): s["id"] for s in grid_servers(mesh) if "col" in s and "row" in s}
    out = {}
    for (col, row), sid in by.items():
        sides = {side: by.get((col + dc, row + dr)) for side, dc, dr in SIDES}
        corners = [by[(col + dc, row + dr)] for dr in (-1, 1) for dc in (-1, 1) if (col + dc, row + dr) in by]
        lines = sum(1 for other in sides.values() if other)
        across = bool(sides["west"] and sides["east"]) + bool(sides["north"] and sides["south"])
        place = {4: "centre", 3: "edge", 1: "end", 0: "alone"}.get(lines) or ("strip" if across else "corner")
        out[sid] = dict(sides, corners=corners, lines=lines, place=place)
    return out


def places(mesh):
    """{place: [ids]} of the grid's servers, in PLACES' order: the centre apart from the edges and the corners."""
    near = neighbours(mesh)
    return {place: [sid for sid, one in near.items() if one["place"] == place] for place in PLACES if any(one["place"] == place for one in near.values())}


def cmd_layout(args):
    """The plan as a table: every server's cell, its blocks, where it runs and its ports, the server across each of
    its lines and at each corner; then the lines themselves. --json prints the same as one object."""
    mesh = load(args.run)
    if is_dynamic(mesh):
        coord, chunkstores, pool = mesh["coordinator"], mesh_chunkstores(mesh), mesh["sim_pool"]
        cs0 = chunkstores[0] if chunkstores else None
        if args.json:
            print(json.dumps({"name": mesh["name"], "topology": "dynamic", "coordinator": coord,
                              "chunkstore": cs0, "chunkstores": chunkstores,
                              "proxies": mesh["proxies"], "sim_pool": pool,
                              "compression": dynamic_compression(mesh)}))
            return
        cell_chunks = 1 << pool["base_cell_shift"]
        print(f"{mesh['name']} (dynamic): base_cell_shift={pool['base_cell_shift']} ({cell_chunks}x{cell_chunks} chunks), "
              f"max_players={pool['max_players']}, max_loaded_chunks={pool['max_loaded_chunks']}, target_mspt={pool['target_mspt']:g}")
        print(f"{'id':14} {'role':12} {'state':8} {'machine':16} {'address':>21} {'link':>6}  details")
        print(f"{coord['id']:14} {'coordinator':12} {'active':8} {coord.get('vm', 'local'):16} {coord['host'] + ':' + str(coord['port']):>21} {'-':>6}  state_dir={coord['state_dir']}")
        for cs in chunkstores:
            cs_det = f"ctrl={cs.get('control_port', cs['port'] + 1)} data_dir={cs['data_dir']}" + (f" s3_bucket={cs['s3_bucket']}" if cs.get("s3_bucket") else "")
            print(f"{cs['id']:14} {'chunkstore':12} {'active':8} {cs.get('vm', 'local'):16} {cs['host'] + ':' + str(cs['port']):>21} {'-':>6}  {cs_det}")
        for p in mesh["proxies"]:
            print(f"{p['id']:14} {'proxy':12} {'active':8} {p.get('vm', 'local'):16} {p['host'] + ':' + str(p['port']):>21} {p['link']:>6}  entry")
        for s in mesh["sims"]:
            det = f"cell={s['initialCell']['x']},{s['initialCell']['z']}" if s.get("initialCell") else "warm standby"
            print(f"{s['id']:14} {'sim':12} {s.get('pool_state', 'active'):8} {s.get('vm', 'local'):16} {s['host'] + ':' + str(s['port']):>21} {s['link']:>6}  {det}")
        return
    near = neighbours(mesh)
    x0, z0, x1, z1 = bounds(mesh)
    rows = []
    for server in mesh["servers"]:
        if server.get("default"):
            rows.append({"id": server["id"], "place": "default", "vm": server.get("vm", "local"), "host": server["host"], "port": server["port"], "link": server["link"]})
            continue
        one = near[server["id"]]
        rows.append({"id": server["id"], "col": server["col"], "row": server["row"], "place": one["place"], "lines": one["lines"],
                     "x": [server["minChunkX"] * 16, server["maxChunkX"] * 16 + 15], "z": [server["minChunkZ"] * 16, server["maxChunkZ"] * 16 + 15],
                     "vm": server.get("vm", "local"), "host": server["host"], "port": server["port"], "link": server["link"],
                     **{side: one[side] for side, _, _ in SIDES}, "corners": one["corners"]})
    lines = {"x": [x0 + col * mesh["cell"] * 16 for col in range(1, mesh["cols"])], "z": [z0 + row * mesh["cell"] * 16 for row in range(1, mesh["rows"])]}
    if args.json:
        print(json.dumps({"name": mesh["name"], "cols": mesh["cols"], "rows": mesh["rows"], "cellBlocks": mesh["cell"] * 16, "x": [x0, x1], "z": [z0, z1],
                          "lines": lines, "places": places(mesh), "servers": rows}))
        return
    print(f"{mesh['name']}: {mesh['cols']} x {mesh['rows']} servers of {mesh['cell'] * 16} blocks, x {x0}..{x1}, z {z0}..{z1}; lines at x "
          f"{', '.join(str(v) for v in lines['x']) or 'none'} and z {', '.join(str(v) for v in lines['z']) or 'none'}")
    print(f"{'id':8} {'place':7} {'x':>15} {'z':>15} {'machine':16} {'game':>21} {'link':>6}  {'west':6} {'east':6} {'north':6} {'south':6} corners")
    for row in rows:
        if row["place"] == "default":
            print(f"{row['id']:8} {'default':7} {'the ground around':>31} {row['vm']:16} {row['host'] + ':' + str(row['port']):>21} {row['link']:>6}  (every edge of the grid)")
            continue
        print(f"{row['id']:8} {row['place']:7} {str(row['x'][0]) + '..' + str(row['x'][1]):>15} {str(row['z'][0]) + '..' + str(row['z'][1]):>15} {row['vm']:16} "
              f"{row['host'] + ':' + str(row['port']):>21} {row['link']:>6}  " + " ".join(f"{row[side] or '-':6}" for side, _, _ in SIDES) + " " + (",".join(row["corners"]) or "-"))
    print("-- " + "; ".join(f"{place}: {', '.join(ids)}" for place, ids in places(mesh).items()))


# ----- payload -----

SESSION_MODES = ("fleet", "home", "everywhere")


def cluster_sessions(mode):
    """The cluster switches of crowdedkingdoms-server.json for a session mode.

    fleet       one realtime session a game server, carrying its players; a crossing makes no sign-in
    home        the server a load account joined keeps its session while other servers play it (cluster.sessionAtHome)
    everywhere  each server that plays a player opens a session for them, as for any player
    """
    return {"fleet": {"fleetSession": True, "sessionAtHome": False},
            "home": {"fleetSession": False, "sessionAtHome": True},
            "everywhere": {"fleetSession": False, "sessionAtHome": False}}[mode]


def jar_classes(jar):
    """(name, bytes) of the mod's own classes in a jar, and in the jars it carries inside it."""
    with zipfile.ZipFile(jar) as outer:
        for name in outer.namelist():
            if name.endswith(".class") and "crowdedkingdoms" in name:
                yield name, outer.read(name)
            elif name.endswith(".jar") and "crowd" in name.lower():
                with zipfile.ZipFile(io.BytesIO(outer.read(name))) as inner:
                    for inner_name in inner.namelist():
                        if inner_name.endswith(".class") and "crowdedkingdoms" in inner_name:
                            yield inner_name, inner.read(inner_name)


def jar_support(jar):
    """What a server jar knows of the switches this writes, read from its classes' names for things: whether its
    config has cluster.fleetSession, whether its in-memory CK (a class named Fake...) speaks of a fleet at all, and
    the fields of loadAccounts. A reading of names, not a proof: --force-session-mode overrules it."""
    out = {"fleetSession": False, "fakeFleetSession": False, "locatorBar": False, "fluidSourcesOnly": False, "editCompleteThrough": False,
           "editServerReads": False, "loadAccountsClass": None}
    try:
        for name, data in jar_classes(jar):
            base = name.rsplit("/", 1)[-1]
            if base.startswith("ServerConfig") and b"fleetSession" in data:
                out["fleetSession"] = True
            if base.startswith("ServerConfig") and b"locatorBar" in data:
                out["locatorBar"] = True
            if base.startswith("ServerConfig") and b"fluidSourcesOnly" in data:
                out["fluidSourcesOnly"] = True
            if base.startswith("ServerConfig") and b"editCompleteThrough" in data:
                out["editCompleteThrough"] = True
            if base.startswith("ServerConfig") and b"editServerReads" in data:
                out["editServerReads"] = True
            if base.startswith("Fake") and b"fleet" in data.lower():
                out["fakeFleetSession"] = True
            if base == "ServerConfig$LoadAccounts.class":
                out["loadAccountsClass"] = data
    except (zipfile.BadZipFile, OSError) as e:
        out["unread"] = str(e)
    return out


def class_pool(data):
    """A compiled class's constant pool, read from its bytes: ({index: text} of its text constants, the indexes of
    the texts that are string constants of its code, where the pool ends). Raises ValueError on bytes that are not
    a class."""
    if data[:4] != b"\xca\xfe\xba\xbe":
        raise ValueError("not a class file")
    at, text, strings = 10, {}, []
    count = struct.unpack_from(">H", data, 8)[0]
    index = 1
    while index < count:
        tag = data[at]
        if tag == 1:
            length = struct.unpack_from(">H", data, at + 1)[0]
            text[index] = data[at + 3:at + 3 + length].decode("utf-8", errors="replace")
            at += 3 + length
        elif tag in (5, 6):
            at += 9
            index += 1
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18):
            at += 5
        elif tag in (7, 8, 16, 19, 20):
            if tag == 8:
                strings.append(struct.unpack_from(">H", data, at + 1)[0])
            at += 3
        elif tag == 15:
            at += 4
        else:
            raise ValueError(f"constant of kind {tag}")
        index += 1
    return text, strings, at


def class_fields(data):
    """{name: descriptor} of a compiled class's own fields that are not static, read from its bytes (the constant
    pool, then the fields' table). Raises ValueError on bytes that are not a class."""
    text, _, at = class_pool(data)
    at += 6
    at += 2 + 2 * struct.unpack_from(">H", data, at)[0]
    fields = {}
    count = struct.unpack_from(">H", data, at)[0]
    at += 2
    for _ in range(count):
        access, name, descriptor, attributes = struct.unpack_from(">HHHH", data, at)
        at += 8
        for _ in range(attributes):
            at += 6 + struct.unpack_from(">I", data, at + 2)[0]
        if not access & 0x0008:
            fields[text[name]] = text[descriptor]
    return fields


def config_fields(jar):
    """The keys a server jar's config has, read from its ServerConfig classes: {"": {key: descriptor}, "cluster":
    {...}, "signIn": {...}, ...}, a section being a field of ServerConfig whose type is one of its own classes. None
    when the jar or its config's class cannot be read as such (a stand-in jar): nothing can then be checked."""
    try:
        classes = {name.rsplit("/", 1)[-1][:-len(".class")]: data for name, data in jar_classes(jar) if name.rsplit("/", 1)[-1].startswith("ServerConfig")}
        top = class_fields(classes["ServerConfig"])
        out = {"": top}
        for key, descriptor in top.items():
            inner = re.fullmatch(r"L[\w/]*/(ServerConfig\$\w+);", descriptor)
            if inner and inner.group(1) in classes:
                out[key] = class_fields(classes[inner.group(1)])
        return out
    except (zipfile.BadZipFile, OSError, KeyError, ValueError, IndexError, struct.error):
        return None


# ----- which tier a payload is for -----

# The host of the Application API on each tier, and the tier this tooling builds a mesh for. Where each was read, on
# 2026-12-07:
#   dev, test, prod  cks-minecraft-mod at d7dbf23e, server/.../config/ServerConfig.java, defaultEnvironments(): the
#                    origin the mod itself uses for each `environment` when its environment file names none. It is
#                    the source the servers have, compiled into the jar a payload ships. The platform's own table
#                    of its tiers (the `api` of TIERS in its root repository's scripts/github-app-register.mjs) has
#                    the same three, and CrowdyCPP's include/crowdy/default_origin.hpp has dev's on its dev branch.
#   prod's other     The platform's open-issues list, OI-2026-10-23-003 and -004: production also answers at the
#   name             bare name.
# A payload reads the same addresses out of the jar it ships (jar_hosts) and is refused when the jar and this table
# do not agree, so a table gone stale is found at the payload and not on a tier.
TIER_HOSTS = {"ck.dev.crowdedkingdoms.com": "dev", "ck.test.crowdedkingdoms.com": "test", "ck.prod.crowdedkingdoms.com": "prod",
              "ck.crowdedkingdoms.com": "prod"}
PAYLOAD_TIER = "dev"
ALLOWED_TIERS = ("dev", "test")
# Any other host of this domain is an address of the platform that the table cannot place: refused whatever is passed.
PLATFORM_DOMAIN = "crowdedkingdoms.com"
# The one value `payload` reads out of a secrets file, and the keys whose presence it checks (never their values).
ORIGIN_KEY = b"CROWDY_API_ORIGIN"
SECRET_KEYS = (b"CROWDY_ORG_TOKEN", b"CROWDY_ID_PEPPER", b"CROWDY_CLUSTER_SECRET")


class Refused(Exception):
    """A secrets file a payload is not built from. The words never hold a line of the file or a value of it other
    than the host of its API origin."""


def read_secrets(path):
    """What `payload` needs to know of a secrets file, and nothing else of it: {"origin": the value of
    CROWDY_API_ORIGIN (an address) or None, "keys": the names among SECRET_KEYS that have a value}.

    The file is read a line at a time, as bytes, the way the mod reads it (its config/EnvFile: blank lines and #
    comments skipped, KEY=value, the key trimmed, the value trimmed and its double quotes unwrapped, the last of two
    lines for one key winning). Only the origin's value is ever decoded or kept. Of every other line the key is
    compared with the names above and the value's length with 0; the line is then dropped. Raises Refused for a
    file that cannot be read, a line that is not KEY=value (the mod skips such a line in silence, and it may be the
    origin's), an origin line the mod would not read, and two origin lines that differ. An error names a line by
    its number, never by what is on it."""
    origins, keys = [], set()
    try:
        with open(path, "rb") as file:
            for number, raw in enumerate(file, 1):
                line = raw.strip()
                del raw
                if not line or line.startswith(b"#"):
                    continue
                eq = line.find(b"=")
                if eq <= 0:
                    raise Refused(f"{path}: line {number} is not KEY=value. A server skips such a line in silence, so what it was meant to "
                                  "set is not set. Mend the line (it is not shown here: the file holds secrets)")
                key, has_value = line[:eq].strip(), bool(line[eq + 1:].strip().strip(b'"'))
                if key == ORIGIN_KEY:
                    value = line[eq + 1:].strip()
                    if len(value) >= 2 and value.startswith(b'"') and value.endswith(b'"'):
                        value = value[1:-1]
                    try:
                        origins.append((number, value.decode("utf-8")))
                    except UnicodeDecodeError:
                        raise Refused(f"{path}: line {number} sets {ORIGIN_KEY.decode()} to something that is not text") from None
                elif ORIGIN_KEY.lower() in key.lower():
                    raise Refused(f"{path}: line {number} names {ORIGIN_KEY.decode()} in a way a server does not read (the key is exactly "
                                  f"{ORIGIN_KEY.decode()}, with no `export` before it): the server would fall back to its config's own origin")
                elif key in SECRET_KEYS and has_value:
                    keys.add(key.decode())
                del line
    except OSError as e:
        raise Refused(f"{path}: the secrets file cannot be read ({e.strerror or type(e).__name__})") from None
    if len({value for _, value in origins}) > 1:
        raise Refused(f"{path}: lines {', '.join(str(number) for number, _ in origins)} set {ORIGIN_KEY.decode()} to different addresses "
                      "(a server takes the last): leave one")
    return {"origin": origins[-1][1] if origins and origins[-1][1] else None, "keys": keys}


# An API origin as this tooling takes one: http or https, a host name or an address, a port, a plain path. Nothing
# before the host (a user name), no query: an address written any other way is not placed at all.
ORIGIN = re.compile(r"(https?)://(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?(/[A-Za-z0-9._~/-]*)?")


def origin_host(origin):
    """The host of an API origin, in lower case; None when the text is not such an address (ORIGIN)."""
    found = ORIGIN.fullmatch((origin or "").strip())
    host = found.group(2).strip("[]").rstrip(".").lower() if found else ""
    return host or None


def is_loopback(host):
    """Whether a host is this machine's own: `localhost`, or a loopback address."""
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def place_origin(origin, where, allow_loopback=False, local_plan=False, jar=None, target_tier=PAYLOAD_TIER):
    """Which tier a secrets file's API origin is on, for a payload: {"host", "tier"} for `target_tier` (dev by default;
    test when explicitly requested; production is NEVER allowed under any flag), or {"host", "tier": None, "loopback": True}
    for a CK on this machine when the caller allowed that and the plan is a local one. Raises Refused for everything else."""
    if target_tier not in ALLOWED_TIERS:
        raise Refused(f"target tier {target_tier!r} is forbidden: this tooling only permits {', '.join(ALLOWED_TIERS)} (never production)")
    ours = sorted(host for host, tier in TIER_HOSTS.items() if tier == target_tier)
    only = (f"This tooling builds a mesh for {target_tier} only: its payload writes {target_tier}'s rules into every server (online-mode off, load "
            f"accounts), which must never run against another tier")
    if jar:
        strange = sorted(jar - set(TIER_HOSTS))
        if strange or not jar & set(ours):
            raise Refused(f"the jar's own config names the API of its environments at {', '.join(sorted(jar))}, and this tooling's table of the tiers "
                          f"(TIER_HOSTS in mesh.py) has {target_tier}'s at {', '.join(ours)}"
                          + (f" and does not have {', '.join(strange)}" if strange else "") + ". One of the two is out of date: read where the mod "
                          "states each tier's origin (config/ServerConfig.java, defaultEnvironments) and bring the table to it before a payload is built")
    if not origin:
        raise Refused(f"{where} has no {ORIGIN_KEY.decode()}, so nothing in it says which tier's Application API the servers would talk to. Say it "
                      f"in the file ({target_tier}'s is https://{ours[0]}), and check that the rest of the file is {target_tier}'s too")
    host = origin_host(origin)
    if host is None:
        raise Refused(f"{where}: {ORIGIN_KEY.decode()} is not an address of the form https://host, so it cannot be placed on a tier. "
                      f"{target_tier}'s is https://{ours[0]}")
    tier = TIER_HOSTS.get(host)
    if tier == target_tier:
        return {"host": host, "tier": tier}
    if tier is not None:
        raise Refused(f"{where} points the servers at {host}, which is the Application API of {tier}. {only}. No flag changes this. "
                      f"Check which tier's secrets file this is: {target_tier}'s origin is https://{ours[0]}")
    if host == PLATFORM_DOMAIN or host.endswith("." + PLATFORM_DOMAIN):
        raise Refused(f"{where} points the servers at {host}, an address of Crowded Kingdoms that this tooling cannot place on a tier (it knows "
                      f"{', '.join(sorted(TIER_HOSTS))}). {only}. No flag changes this. If {host} is {target_tier}'s, add it to TIER_HOSTS in "
                      "mesh.py with where that was read")
    if is_loopback(host):
        if allow_loopback and local_plan:
            return {"host": host, "tier": None, "loopback": True}
        raise Refused(f"{where} points the servers at {host}, this machine's own address: a CK run here, which is on no tier. "
                      + ("--allow-loopback-origin is for a local plan (`plan` with no --hosts): on other machines that address is each machine's own"
                         if allow_loopback else "For a local plan, `payload --allow-loopback-origin` takes it; a mesh on machines cannot use it"))
    raise Refused(f"{where} points the servers at {host}, which this tooling cannot place on a tier (it knows {', '.join(sorted(TIER_HOSTS))}). {only}. "
                  f"No flag changes this. {target_tier}'s origin is https://{ours[0]}")


def jar_hosts(jar):
    """The hosts a server jar's own config names for the API of its environments: the http and https addresses among
    the string constants of its ServerConfig class (the mod's defaultEnvironments). An empty set when the jar or
    the class cannot be read, or names none."""
    try:
        for name, data in jar_classes(jar):
            if name.rsplit("/", 1)[-1] == "ServerConfig.class":
                text, strings, _ = class_pool(data)
                return {host for host in (origin_host(text.get(index, "")) for index in strings) if host}
    except (zipfile.BadZipFile, OSError, ValueError, IndexError, struct.error):
        pass
    return set()


def cmd_secrets_tier(args):
    """Which tier a secrets file's API origin is on, before anything is made or started with it. Exit 1, with what to
    check, unless it matches --tier (dev by default; test allowed explicitly; production is always refused)."""
    target_tier = getattr(args, "tier", PAYLOAD_TIER) or PAYLOAD_TIER
    try:
        placed = place_origin(read_secrets(args.secrets_env)["origin"], args.secrets_env, target_tier=target_tier)
    except Refused as e:
        sys.exit(f"secrets-tier: REFUSED: {e}")
    print(f"secrets-tier: the API origin in {args.secrets_env} is {placed['tier']}'s ({placed['host']}): a payload for {placed['tier']} may be built from it")


# A value's kinds by the field's type in the class: a wrong kind is a config the server cannot read, and a server that
# cannot read its config starts on the mod's defaults, production among them.
FIELD_KINDS = {"Z": (bool,), "I": (int,), "J": (int,), "S": (int,), "B": (int,), "D": (int, float), "F": (int, float), "Ljava/lang/String;": (str,)}
# Keys of the server's config that --config-json does not take, and what sets each. The tier's own keys are refused
# outright: this tooling builds a mesh for dev (see the README, "Another tier").
CONFIG_OWNED = {"version": "the payload itself", "environment": None, "environments": None, "testOfflineMode": None, "viewDistanceBlocks": "--ck-view",
                "loadAccounts": "--load-accounts-json and the load accounts' own flags", "cluster.file": "the mesh's own map", "cluster.serverId": "the mesh's own map",
                "cluster.fleetSession": "--session-mode", "cluster.sessionAtHome": "--session-mode", "cluster.locatorBar": "--locator-bar",
                "cluster.presenceBlocks": "--presence", "blocks.fluidSourcesOnly": "--fluid-sources-only", "blocks.editCompleteThrough": "--edit-complete-through",
                "blocks.editServerReads": "--edit-server-reads", "geoip.countryDatabase": "--country-database"}


def flat(value, prefix=""):
    """{"cluster.refuseTooBigTakes": False, ...} of a config object: its sections' keys by their path, one level
    down; a top-level key that is not an object by its own name."""
    out = {}
    for key, inner in value.items():
        if isinstance(inner, dict) and not prefix:
            out.update(flat(inner, key + "."))
        else:
            out[prefix + key] = inner
    return out


def config_overlay(args, fields, unchecked):
    """What --config-json and the switches' own flags lay over the server's config, as {path: value}, each key
    checked against the jar's config (`fields`, from config_fields): a key the jar does not have is refused, since a
    server ignores it and the run would say one thing and measure another; so is a value of another kind than the
    key's, a key another flag owns and a key of the tier. With a jar whose config cannot be read nothing is checked,
    and a line that begins NOT CHECKED is added to `unchecked`."""
    asked = {}
    if args.config_json:
        text = args.config_json
        extra = json.loads(text if text.lstrip().startswith("{") else Path(text).read_text())
        if not isinstance(extra, dict):
            sys.exit("--config-json is one JSON object of the server config's sections, or a file that holds one, "
                     "such as {\"signIn\": {\"queueTicket\": true}}")
        asked.update(flat(extra))
    if args.no_refuse_too_big_takes:
        if asked.get("cluster.refuseTooBigTakes", False) is not False:
            sys.exit("--no-refuse-too-big-takes turns cluster.refuseTooBigTakes off, and --config-json turns it on: ask for one")
        asked["cluster.refuseTooBigTakes"] = False
    for path, value in sorted(asked.items()):
        section, _, key = path.rpartition(".")
        if path in CONFIG_OWNED or section in CONFIG_OWNED:
            owner = CONFIG_OWNED[path if path in CONFIG_OWNED else section]
            if owner is None:
                sys.exit(f"--config-json: {path} is the tier's, and this tooling builds a mesh for dev only (the README, \"Another tier\")")
            sys.exit(f"--config-json: {path} is set by {owner}, which checks it: ask for it there")
        if value is None:
            sys.exit(f"--config-json: {path} is null. A key left out keeps the jar's own default; say the value to set one")
        if fields is None:
            continue
        if section not in fields or key not in fields[section]:
            sys.exit(f"{args.mod_jar} has no {path} in its config: its servers would ignore it. Build the mod with the switch, or leave {path} out")
        kinds = FIELD_KINDS.get(fields[section][key])
        if kinds is not None and (not isinstance(value, kinds) or isinstance(value, bool) and bool not in kinds):
            sys.exit(f"--config-json: {path} is {json.dumps(value)}, and the jar's {path} is {'on or off (true or false)' if kinds == (bool,) else 'a number' if str not in kinds else 'text'}: "
                     "a server that cannot read its config starts on the mod's defaults")
    if asked and fields is None:
        unchecked.append(f"payload: NOT CHECKED: this jar's config could not be read, so nothing says it has {', '.join(sorted(asked))}. A server ignores a key "
                         "its jar does not have. Run `mesh.py switches` after the first start: it reads each key back from the config every server wrote")
    return asked


def load_accounts(args):
    """The loadAccounts object of the server's config: today's defaults, then the switches, then --load-accounts-json
    over all of it (a key given as null is left out), so a key the mod renames needs no change here."""
    accounts = {"names": re.escape(args.bot_prefix) + "[0-9]+", "flyAtY": args.fly_at_y}
    if args.ground:
        # On the ground: no forced flight and no height to start at.
        del accounts["flyAtY"]
        accounts["ground"] = True
    if args.vulnerable:
        accounts["invulnerable"] = False
    if args.kit:
        kit = json.loads(Path(args.kit).read_text())
        if not isinstance(kit, dict) or not all(isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0 for k, v in kit.items()):
            sys.exit(f"{args.kit}: a kit is one object of item id to a count above 0, such as {{\"minecraft:cobblestone\": 64}}")
        if len(kit) > 9:
            sys.exit(f"{args.kit}: a kit is at most nine items (the hotbar's slots, in the order listed); this has {len(kit)}")
        accounts["kit"] = kit
    if args.load_accounts_json:
        text = args.load_accounts_json
        extra = json.loads(text if text.lstrip().startswith("{") else Path(text).read_text())
        if not isinstance(extra, dict):
            sys.exit("--load-accounts-json is one JSON object, or a file that holds one")
        for key, value in extra.items():
            if value is None:
                accounts.pop(key, None)
            else:
                accounts[key] = value
    return accounts


def tooling_commit():
    try:
        return subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "describe", "--always", "--dirty"], capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def session_mode(args):
    if args.session_everywhere and args.session_mode not in (None, "everywhere"):
        sys.exit(f"--session-everywhere is --session-mode everywhere; --session-mode {args.session_mode} was asked too")
    # Fleet sessions are what a mesh runs on (cks-minecraft-mod PR 42, on its dev since 2026-11-30); home and everywhere
    # are asked for by name, as the controls they now are.
    return args.session_mode or ("everywhere" if args.session_everywhere else "fleet")


# The Application API a stored-edit switch of the mod needs before it does anything (the mod's docs/stored-edits.md):
# CK answers its mark since v2.97.0 (MC-41), and an org token that holds fleet:session reads an app's stored edits
# since v2.101.0 (MC-51). What a server does on an older API, which is why a run must not find it out at its end.
SWITCH_API = {"editCompleteThrough": ((2, 97, 0), "each server asks for the mark once, is refused the field and reads by its own rule: the run says the mark "
                                                    "and measures the own rule"),
              "editServerReads": ((2, 101, 0), "each server asks as itself once, is refused, and reads with its players' tokens for half an hour at a time, "
                                               "its neighbours reading for it while it has no player: the run says server reads and measures the old way")}


def switch_api(switch, flag, versions_cmd, unchecked):
    """Whether the tier's Application API takes what a switch of the mod asks, read from a versions command's
    `api-instance <name> <status> ... v<version>` lines. Exits when an instance that takes players is older than the
    switch needs. Where there is no command, or it names no version, a line that begins NOT CHECKED is added to
    `unchecked`, for the payload to say last. What is written to run.json: {least, checked, instances}."""
    least, older = SWITCH_API[switch]
    need = "v" + ".".join(str(part) for part in least)
    if not versions_cmd:
        unchecked.append(f"payload: NOT CHECKED: {flag} needs an Application API of {need} or later on the tier. On an older one {older}. "
                         f"Pass --versions-cmd to have the tier's version read here, and run `mesh.py switches` after the first start")
        return {"least": need, "checked": False}
    result = subprocess.run(versions_cmd, shell=True, capture_output=True, text=True, timeout=600)
    taking = {name: version for name, (status, version) in api_versions(result.stdout).items() if status == READY}
    old = sorted(f"{name} v{'.'.join(str(part) for part in version)}" for name, version in taking.items() if version is not None and version < least)
    if old:
        sys.exit(f"{flag} needs an Application API of {need} or later, and the tier has {', '.join(old)} taking players. On an older one {older}. "
                 f"Leave {flag} out, or build the payload when the tier has {need}")
    known = {name: "v" + ".".join(str(part) for part in version) for name, version in taking.items() if version is not None}
    if not known:
        unchecked.append(f"payload: NOT CHECKED: {flag} needs an Application API of {need} or later, and the versions command printed no line "
                         f"`api-instance <name> {READY} ... v<version>` (exit {result.returncode}). On an older API {older}. Run `mesh.py switches` after the first start")
        return {"least": need, "checked": False}
    return {"least": need, "checked": True, "instances": known}


def cmd_payload(args):
    run = Path(args.run)
    mesh = load(run)
    dynamic = bool(getattr(args, "dynamic", False) or is_dynamic(mesh))
    if getattr(args, "dynamic", False) and not is_dynamic(mesh):
        sys.exit("payload: --dynamic requires a dynamic plan (run `plan --dynamic` first)")
    if dynamic:
        if not getattr(args, "coordinator_jar", None):
            sys.exit("payload --dynamic: --coordinator-jar is required")
        if not getattr(args, "chunkstore_jar", None):
            sys.exit("payload --dynamic: --chunkstore-jar is required")
        for flag, path in (("--coordinator-jar", args.coordinator_jar), ("--chunkstore-jar", args.chunkstore_jar)):
            if not Path(path).is_file():
                sys.exit(f"payload --dynamic: {flag} not found: {path}")
    mode = session_mode(args)
    support = jar_support(args.mod_jar)
    accounts = load_accounts(args)
    # Which tier the servers would talk to, before anything is written: the secrets file's API origin must be the
    # tier this payload is for. The in-memory CK has no secrets file and no tier.
    target_tier = getattr(args, "tier", PAYLOAD_TIER) or PAYLOAD_TIER
    placed, secrets = {"inMemory": True}, None
    if not args.fake:
        if not args.secrets_env:
            sys.exit("a mesh on live CK needs --secrets-env (CROWDY_API_ORIGIN, CROWDY_ORG_TOKEN, CROWDY_ID_PEPPER, CROWDY_CLUSTER_SECRET)")
        try:
            secrets = read_secrets(args.secrets_env)
            placed = place_origin(secrets["origin"], args.secrets_env, args.allow_loopback_origin, bool(mesh.get("local")),
                                  jar_hosts(args.mod_jar), target_tier=target_tier)
        except Refused as e:
            sys.exit(f"payload: REFUSED: {e}")
        for key in SECRET_KEYS:
            if key.decode() not in secrets["keys"]:
                sys.exit(f"{args.secrets_env} has no {key.decode()}")
    if mode == "fleet" and not args.force_session_mode:
        # A jar that does not know the switch ignores it and opens a session for every player on every server: a run
        # that says "fleet" and measured something else.
        if not support["fleetSession"]:
            sys.exit(f"{args.mod_jar} has no cluster.fleetSession in its config: it would run as --session-mode everywhere. "
                     "Build the mod with fleet sessions, ask for --session-mode home or everywhere, or pass --force-session-mode")
        if args.fake and not support["fakeFleetSession"]:
            sys.exit(f"{args.mod_jar}'s in-memory CK does not look like it has fleet sessions (no Fake... class names one): "
                     "--session-mode fleet with --fake is refused. Ask for --session-mode home, or pass --force-session-mode if this jar does support it")
    if support.get("loadAccountsClass"):
        # A field of the class is a name in its bytes: a key this writes that is not there is one the servers ignore.
        unknown = sorted(key for key in accounts if key.encode() not in support["loadAccountsClass"])
        if unknown:
            print(f"payload: this jar's loadAccounts has no {', '.join(unknown)}: the servers will ignore {'it' if len(unknown) == 1 else 'them'}", file=sys.stderr)
    payload = run / "payload"
    if payload.exists():
        shutil.rmtree(payload)
    (payload / "mods").mkdir(parents=True)
    (payload / "config").mkdir()
    shutil.copy(args.mod_jar, payload / "mods" / "crowdycraft-server.jar")
    shutil.copy(args.fabric_api, payload / "mods" / "fabric-api.jar")
    shutil.copy(args.fabric_launch, payload / "fabric-server-launch.jar")
    shutil.copy(run / "cluster.json", payload / "cluster.json")
    (payload / "eula.txt").write_text("eula=true\n")
    names = [f"{args.bot_prefix}{i}" for i in range(1, args.bots + 1)] + [n for n in args.players.split(",") if n]
    (payload / "whitelist.json").write_text(json.dumps([{"uuid": offline_uuid(n), "name": n} for n in names]))
    ops = [n for n in args.ops.split(",") if n]
    (payload / "ops.json").write_text(json.dumps([{"uuid": offline_uuid(n), "name": n, "level": 4, "bypassesPlayerLimit": True} for n in ops]))
    ages = payload / "ages"
    ages.mkdir()
    answered = time.strftime("%Y-%m-%d", time.gmtime())
    for name in names:
        (ages / f"{offline_uuid(name)}.json").write_text(json.dumps({"born": "1990-04", "answered": answered}))
    cluster = {"spawnWhereJoined": True, "presenceBlocks": args.presence, "redstone": True, "blockMirror": True, "relay": True}
    sessions = cluster_sessions(mode)
    if mode != "fleet":
        # As before fleet sessions: a jar without the switch is given a file without it.
        del sessions["fleetSession"]
    cluster.update(sessions)
    # The locator bar (the game's bar of where other players are): CK's own mesh runs with it off (2026-11-30); the
    # mod's switch has no default, so the recipe says it. `rule` writes nothing and the world's own game rule stands.
    # A jar without the switch is given a file without it, and that is said.
    if args.locator_bar != "rule":
        if support["locatorBar"] or support.get("unread"):
            cluster["locatorBar"] = args.locator_bar
        else:
            print(f"payload: this jar has no cluster.locatorBar: --locator-bar {args.locator_bar} is left out and the world's own game rule decides", file=sys.stderr)
    if args.cluster_json:
        # Laid over the cluster's switches last, as --load-accounts-json is over loadAccounts: a run that turns one
        # feature off to see what it costs (redstone, blockMirror, presenceBlocks). run.json keeps what was written.
        text = args.cluster_json
        extra = json.loads(text if text.lstrip().startswith("{") else Path(text).read_text())
        if not isinstance(extra, dict):
            sys.exit("--cluster-json is one JSON object, or a file that holds one")
        for key, value in extra.items():
            if value is None:
                cluster.pop(key, None)
            else:
                cluster[key] = value
    config = {"version": 2, "environment": target_tier, "operatorVetsPlayersOutOfBand": False,
              "viewDistanceBlocks": args.ck_view,
              "cluster": cluster,
              "loadAccounts": accounts,
              "geoip": {"serverCountry": "US"}}
    if target_tier == "test":
        config["testOfflineMode"] = True
    blocks = {}
    if args.fluid_sources_only:
        # blocks.fluidSourcesOnly (cks-minecraft-mod PR 61): a fluid's sources are stored and each server works the
        # flow out again; off in the mod unless said. Every server of a cluster must store fluids the same way, and
        # a jar without the switch ignores it and stores every flowing block: a run that says one and measured the other.
        if not (support["fluidSourcesOnly"] or support.get("unread")):
            sys.exit(f"{args.mod_jar} has no blocks.fluidSourcesOnly in its config: it would store every flowing block. "
                     "Build the mod with sources-only fluid storage, or leave --fluid-sources-only out")
        blocks["fluidSourcesOnly"] = True
    if args.edit_complete_through:
        # blocks.editCompleteThrough (cks-minecraft-mod PR 100): a read of stored edits asks from the mark CK answers
        # with (completeThrough), checked by the server's own rule every half hour; off in the mod unless said. A jar
        # without the switch ignores it and reads by its own rule: a run that says one and measured the other.
        if not (support["editCompleteThrough"] or support.get("unread")):
            sys.exit(f"{args.mod_jar} has no blocks.editCompleteThrough in its config: it would read stored edits by its own rule. "
                     "Build the mod with the switch, or leave --edit-complete-through out")
        blocks["editCompleteThrough"] = True
    if args.edit_server_reads:
        # blocks.editServerReads (cks-minecraft-mod PR 128, MC-51): a server reads its app's stored edits as itself,
        # with the org token that opens its fleet session, so it reads with no player on it and no neighbour reads for
        # it; off in the mod unless said. A jar without the switch ignores it. With no fleet session the mod says the
        # switch does nothing and reads with players' tokens: a run that says one and measured the other.
        if not (support["editServerReads"] or support.get("unread")):
            sys.exit(f"{args.mod_jar} has no blocks.editServerReads in its config: it would read stored edits with its players' tokens. "
                     "Build the mod with the switch, or leave --edit-server-reads out")
        if not cluster.get("fleetSession"):
            sys.exit(f"--edit-server-reads does nothing without a fleet session: a server reads as itself with the org token that opens its fleet "
                     f"session, and this payload's cluster.fleetSession is off (--session-mode {mode}"
                     f"{', or --cluster-json' if mode == 'fleet' else ''}). Ask for --session-mode fleet, or leave --edit-server-reads out")
        blocks["editServerReads"] = True
    tier, unchecked = {}, []
    # The mod's other switches (cluster.refuseTooBigTakes, signIn.*, any key of the config a run wants another way):
    # laid over last, each key checked against the jar. run.json keeps what was asked, by its path.
    overlay = config_overlay(args, None if support.get("unread") else config_fields(args.mod_jar), unchecked)
    for path, value in overlay.items():
        section, _, key = path.rpartition(".")
        (config.setdefault(section, {}) if section else config)[key] = value
    if not args.fake:
        # On live CK a switch may be written for a tier whose API does not take it yet: read the tier, or say it was not.
        for switch, flag in (("editCompleteThrough", "--edit-complete-through"), ("editServerReads", "--edit-server-reads")):
            if blocks.get(switch):
                tier[switch] = switch_api(switch, flag, args.versions_cmd, unchecked)
    if blocks:
        config["blocks"] = blocks
    if args.country_database:
        # CK takes an org-managed player only with their country: the servers look each connection's address up here.
        shutil.copy(args.country_database, payload / "country.mmdb")
        config["geoip"]["countryDatabase"] = "country.mmdb"
    dynamic_jars = {}
    if dynamic:
        (payload / "coordinator").mkdir()
        (payload / "chunkstore").mkdir()
        shutil.copy(args.coordinator_jar, payload / "coordinator" / "crowdycraft-coordinator.jar")
        shutil.copy(args.chunkstore_jar, payload / "chunkstore" / "crowdycraft-chunkstore.jar")
        coord = mesh["coordinator"]
        chunkstores = mesh_chunkstores(mesh)
        cs = chunkstores[0]
        pool = mesh["sim_pool"]
        coord_addr = f"{coord['host']}:{coord['port']}"
        cs_addr = chunkstore_data_spec(chunkstores)

        proxy_config = copy.deepcopy(config)
        proxy_config["cluster"].update({
            "role": "proxy",
            "coordinator": coord_addr,
            "coordinatorId": coord["id"],
            "neighborLinksOnly": True,
            "fleetSession": False,
        })

        sim_config = copy.deepcopy(config)
        sim_config["cluster"].update({
            "role": "sim",
            "coordinator": coord_addr,
            "coordinatorId": coord["id"],
            "chunkStore": cs_addr,
            "chunkStoreId": cs["id"],
            "neighborLinksOnly": True,
            "baseCellShift": pool["base_cell_shift"],
            "maxPlayers": pool["max_players"],
            "maxLoadedChunks": pool["max_loaded_chunks"],
            "targetMspt": pool["target_mspt"],
        })

        (payload / "config" / "crowdedkingdoms-proxy.json").write_text(json.dumps(proxy_config, indent=1))
        (payload / "config" / "crowdedkingdoms-sim.json").write_text(json.dumps(sim_config, indent=1))
        (payload / "config" / "crowdedkingdoms-server.json").write_text(json.dumps(sim_config, indent=1))

        nodes_dir = payload / "config" / "nodes"
        nodes_dir.mkdir()
        for node in mesh.get("proxies") or []:
            node_cfg = copy.deepcopy(proxy_config)
            node_cfg["cluster"].update({
                "serverId": node["id"],
                "publicAddress": f"{node['host']}:{node['port']}",
                "internalAddress": f"{node['host']}:{node['port']}",
                "linkAddress": f"{node['host']}:{node['link']}",
            })
            (nodes_dir / f"{node['id']}.json").write_text(json.dumps(node_cfg, indent=1))
        for node in mesh.get("sims") or []:
            node_cfg = copy.deepcopy(sim_config)
            node_cfg["cluster"].update({
                "serverId": node["id"],
                "poolState": node.get("pool_state", "active"),
                "publicAddress": f"{node['host']}:{node['port']}",
                "internalAddress": f"{node['host']}:{node['port']}",
                "linkAddress": f"{node['host']}:{node['link']}",
            })
            (nodes_dir / f"{node['id']}.json").write_text(json.dumps(node_cfg, indent=1))

        dynamic_jars = {
            "coordinatorJar": {"file": Path(args.coordinator_jar).name, "sha256": sha256_file(args.coordinator_jar),
                               "bytes": Path(args.coordinator_jar).stat().st_size},
            "chunkstoreJar": {"file": Path(args.chunkstore_jar).name, "sha256": sha256_file(args.chunkstore_jar),
                              "bytes": Path(args.chunkstore_jar).stat().st_size},
        }
    else:
        (payload / "config" / "crowdedkingdoms-server.json").write_text(json.dumps(config, indent=1))
    env = payload / "crowdy.env"
    if args.fake:
        # One secret for the life of the run folder: records sealed before a restart still open after it.
        kept = run / "fake-secret"
        if not kept.exists():
            kept.write_text(hashlib.sha256(os.urandom(32)).hexdigest())
            kept.chmod(0o600)
        secret = kept.read_text().strip()
        env.write_text(f"# a local mesh on the in-memory CK: this secret seals records between its own servers only\nCROWDY_CLUSTER_SECRET={secret}\n")
    else:
        # The file as it is, copied and never read here: read_secrets above is the only reading of it.
        env.touch(mode=0o600)
        shutil.copyfile(args.secrets_env, env)
    env.chmod(0o600)
    settings = {"fake": bool(args.fake), "xmx": args.xmx, "viewDistance": args.view_distance, "simulationDistance": args.simulation_distance,
                "difficulty": args.difficulty, "bots": args.bots, "botPrefix": args.bot_prefix, "flags": args.flag or [],
                "sessionMode": mode, "ground": bool(accounts.get("ground")), "flyAtY": accounts.get("flyAtY", 0), "label": args.label or ""}
    if dynamic:
        settings.update(
            dynamic=True,
            coordinatorXmx=args.coordinator_xmx,
            chunkstoreXmx=args.chunkstore_xmx,
            proxyXmx=args.proxy_xmx,
        )
    (run / "settings.json").write_text(json.dumps(settings, indent=1))
    # What this run folder measures from now on, for every result that is read from it. No secret is in it.
    record = {"label": args.label or "", "at": utc(), "sessionMode": mode, "fake": bool(args.fake),
              "modJar": {"file": Path(args.mod_jar).name, "sha256": sha256_file(args.mod_jar), "bytes": Path(args.mod_jar).stat().st_size,
                         "fleetSession": support["fleetSession"], "fakeFleetSession": support["fakeFleetSession"],
                         "locatorBar": support["locatorBar"], "forced": bool(args.force_session_mode)},
              **dynamic_jars,
              "environment": config["environment"], "origin": placed, "cluster": cluster, "blocks": blocks, "config": overlay, "tier": tier, "loadAccounts": accounts,
              "viewDistanceBlocks": args.ck_view,
              "mesh": {"name": mesh["name"], "cols": mesh["cols"], "rows": mesh["rows"], "cell": mesh["cell"], "servers": len(mesh["servers"]),
                       "local": bool(mesh.get("local")),
                       **({"topology": "dynamic", "chunkstores": len(mesh_chunkstores(mesh)),
                           "proxies": len(mesh.get("proxies") or []), "sims": len(mesh.get("sims") or []),
                           "activeSims": len(mesh["sim_pool"]["active"]), "standbySims": len(mesh["sim_pool"]["standby"]),
                           "baseCellShift": mesh["sim_pool"]["base_cell_shift"],
                           "compression": dynamic_compression(mesh)} if dynamic else {})},
              "server": {"xmx": args.xmx, "viewDistance": args.view_distance, "simulationDistance": args.simulation_distance,
                         "difficulty": args.difficulty, "flags": args.flag or []},
              "bots": args.bots, "botPrefix": args.bot_prefix, "tooling": tooling_commit()}
    (run / "run.json").write_text(json.dumps(record, indent=1) + "\n")
    with open(run / "runs.jsonl", "a") as file:
        file.write(json.dumps(record) + "\n")
    subprocess.run(["tar", "-cf", str(run / "payload.tar"), "-C", str(payload), "."], check=True)
    reads_how = "by each server as itself (its org token)" if blocks.get("editServerReads") else "with players' tokens"
    print(f"payload: {len(names)} whitelisted, {len(ops)} operators, {'in-memory CK' if args.fake else 'live CK'}; sessions: {mode}; "
          f"locator bar {cluster.get('locatorBar', 'as the world has it')}; fluids stored {'as sources only' if blocks.get('fluidSourcesOnly') else 'block by block'}; "
          f"stored edits read {'from the mark CK answers with' if blocks.get('editCompleteThrough') else 'by the server rule'}, {reads_how}; "
          f"load accounts {'on the ground' if accounts.get('ground') else 'flying at y ' + str(accounts.get('flyAtY', 0))}"
          f"{', can be hurt' if accounts.get('invulnerable') is False else ''}{', with a kit' if accounts.get('kit') else ''}; "
          f"jar sha256 {record['modJar']['sha256'][:12]}{'; label ' + args.label if args.label else ''}; {run / 'payload.tar'}")
    if not args.fake:
        print(f"payload: the servers talk to the Application API at {placed['host']}, "
              + (f"{placed['tier']}'s, the tier this payload is for" if placed["tier"] else "this machine's own address and no tier's (--allow-loopback-origin)")
              + " (the secrets file's origin, the one value read from it; a file of another tier is refused)")
    if mode == "fleet" and not args.fake:
        print("payload: the org token in the secrets file needs the scope fleet:session (it is not checked here)"
              + ("; with --edit-server-reads the same token reads the app's stored edits, so the app must be one its app list allows" if blocks.get("editServerReads") else ""))
    takes = overlay.get("cluster.refuseTooBigTakes", cluster.get("refuseTooBigTakes"))
    print("payload: " + ("a take that would make a player's record too big is MADE (cluster.refuseTooBigTakes off: a comparison run; the jar's own default, "
                         "the mesh owner's decision of 2026-12-05, is that it is refused)" if takes is False
                         else "a take that would make a player's record too big is refused where the jar has the rule (cluster.refuseTooBigTakes "
                         + ("asked on" if takes is True else "left to the jar's own default") + "; --no-refuse-too-big-takes turns it off for a comparison run)")
          + "; other keys of the server's config laid over the jar's defaults (--config-json): "
          + (", ".join(f"{path}={json.dumps(value)}" for path, value in sorted(overlay.items()) if path != "cluster.refuseTooBigTakes") or "none, so signIn.* run as the jar has them")
          + ". `mesh.py switches` reads each back from the config every server writes as it starts")
    # Last, so that whoever shows only the payload's last lines shows these.
    for line in unchecked:
        print(line, file=sys.stderr)


def properties(mesh, settings, server):
    threshold = compression_threshold(mesh, server)
    return "\n".join([
        f"server-ip={server['bind']}", f"server-port={server['port']}", "online-mode=false", "white-list=true", "enforce-whitelist=true",
        "allow-flight=true", f"view-distance={settings['viewDistance']}", f"simulation-distance={settings['simulationDistance']}",
        "max-players=4000", f"level-seed={SEED}", "level-name=world", f"motd={mesh['name']} {server['id']}", "spawn-protection=0",
        f"network-compression-threshold={threshold}", "sync-chunk-writes=false", "accepts-transfers=true", "prevent-proxy-connections=false",
        "enable-status=true", f"difficulty={settings['difficulty']}", "gamemode=survival", "pvp=true", "pause-when-empty-seconds=-1",
        "enable-rcon=false", "enable-query=false", "player-idle-timeout=0", ""])


def java_args(settings, folder, server):
    args = [f"-Xms{settings['xmx']}", f"-Xmx{settings['xmx']}", "-XX:+UseG1GC", "-XX:MaxGCPauseMillis=40", "-Djava.awt.headless=true",
            "-Dminecraft.api.discovery.host=http://127.0.0.1:9/",
            f"-Dcrowdedkingdoms.server.cluster={folder}/cluster.json", f"-Dcrowdedkingdoms.server.clusterId={server['id']}",
            f"-Dcrowdedkingdoms.env={folder}/crowdy.env", f"-Dcrowdedkingdoms.server.scriptFile={folder}/steps.txt",
            "-Dcrowdedkingdoms.server.meter=true"]
    if settings["fake"]:
        args += ["-Dcrowdedkingdoms.server.fakeCk=true", f"-Dcrowdedkingdoms.server.fakeHubDir={settings.get('fakeHubDir', folder + '/fake-hub')}"]
    args += settings.get("flags", [])
    return args + ["-jar", f"{folder}/fabric-server-launch.jar", "nogui"]


def first_steps(mesh):
    """Console commands every server runs as it starts: the world's edge at the grid's, when the grid is square.
    In dynamic meshing the world expands unboundedly via spiral spawn cells, so do NOT clamp worldborder to the seed box."""
    if is_dynamic(mesh):
        return []
    x0, z0, x1, z1 = bounds(mesh)
    steps = []
    if mesh["cols"] == mesh["rows"]:
        steps += [f"console worldborder center {(x0 + x1 + 1) / 2} {(z0 + z1 + 1) / 2}", f"console worldborder set {x1 - x0 + 1}"]
    return steps


# ----- local servers -----

def local_folder(run, server):
    return Path(run) / "local" / server["id"]


def load_env_file(path):
    """Read KEY=VALUE pairs from a crowdy.env file into a dict for Popen(env=...), without logging any values."""
    env = os.environ.copy()
    path = Path(path)
    if not path.exists():
        return env
    for raw in path.read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            env[key] = val
    return env


def coordinator_java_args(settings, folder, node):
    xmx = settings.get("coordinatorXmx", "1G")
    state_dir = node.get("state_dir") or f"{folder}/state"
    shift = node.get("base_cell_shift", DEFAULT_BASE_CELL_SHIFT)
    args = [f"-Xms{xmx}", f"-Xmx{xmx}", "-XX:+UseG1GC", "-Djava.awt.headless=true"]
    args += settings.get("flags", [])
    args += ["-jar", f"{folder}/coordinator/crowdycraft-coordinator.jar",
             "--bind", f"{node['bind']}:{node['port']}",
             "--id", node["id"],
             "--dynamic",
             "--state-dir", state_dir,
             "--base-shift", str(shift),
             "--telemetry-interval-ms", "5000"]
    if node.get("chunkstore_control"):
        ctrl = node["chunkstore_control"]
        args += ["--chunkstore-control", ctrl]
        if "=" not in ctrl and "," not in ctrl:
            args += ["--chunkstore-id", node.get("chunkstore_id", "chunkstore-1")]
    if node.get("max_players"):
        args += ["--max-players", str(node["max_players"])]
    if node.get("max_loaded_chunks"):
        args += ["--max-loaded-chunks", str(node["max_loaded_chunks"])]
    if node.get("target_mspt"):
        args += ["--target-mspt", f"{node['target_mspt']:g}"]
    if node.get("idle_release_ms") is not None:
        args += ["--idle-release-ms", str(node["idle_release_ms"])]
    if node.get("auto_balance"):
        args.append("--auto-balance")
    if node.get("split_players") is not None:
        args += ["--split-players", str(node["split_players"])]
    if node.get("split_mspt") is not None:
        args += ["--split-mspt", f"{node['split_mspt']:g}"]
    if node.get("split_sustained_ms") is not None:
        args += ["--split-sustained-ms", str(node["split_sustained_ms"])]
    if node.get("min_split_dwell_ms") is not None:
        args += ["--min-split-dwell-ms", str(node["min_split_dwell_ms"])]
    if node.get("merge_sustained_ms") is not None:
        args += ["--merge-sustained-ms", str(node["merge_sustained_ms"])]
    if node.get("max_concurrent_migrations") is not None:
        args += ["--max-concurrent-migrations", str(node["max_concurrent_migrations"])]
    if node.get("max_connections") is not None:
        args += ["--max-connections", str(node["max_connections"])]
    if node.get("max_handshakes") is not None:
        args += ["--max-handshakes", str(node["max_handshakes"])]
    if node.get("outbound_queue") is not None:
        args += ["--outbound-queue", str(node["outbound_queue"])]
    return args


def chunkstore_java_args(settings, folder, node):
    xmx = settings.get("chunkstoreXmx", "2G")
    data_dir = node.get("data_dir") or f"{folder}/data"
    ctrl_port = node.get("control_port") or (node["port"] + 1)
    shift = node.get("base_cell_shift", DEFAULT_BASE_CELL_SHIFT)
    args = [f"-Xms{xmx}", f"-Xmx{xmx}", "-XX:+UseG1GC", "-Djava.awt.headless=true",
            "--enable-native-access=ALL-UNNAMED"]
    args += settings.get("flags", [])
    args += ["-jar", f"{folder}/chunkstore/crowdycraft-chunkstore.jar",
             "--bind", f"{node['bind']}:{node['port']}",
             "--control-bind", f"{node['bind']}:{ctrl_port}",
             "--id", node["id"],
             "--coordinator-id", node.get("coordinator_id", "coord-1"),
             "--base-shift", str(shift),
             "--sync", "normal",
             "--telemetry-interval-ms", "5000",
             "--data-dir", data_dir]
    if node.get("read_pool_size") is not None:
        args += ["--read-pool-size", str(node["read_pool_size"])]
    if node.get("max_connections") is not None:
        args += ["--max-connections", str(node["max_connections"])]
    if node.get("max_handshakes") is not None:
        args += ["--max-handshakes", str(node["max_handshakes"])]
    if node.get("wal_checkpoint_interval_ms") is not None:
        args += ["--wal-checkpoint-interval-ms", str(node["wal_checkpoint_interval_ms"])]
    if node.get("wal_soft_limit_mb") is not None:
        args += ["--wal-soft-limit-mb", str(node["wal_soft_limit_mb"])]
    if node.get("wal_hard_limit_mb") is not None:
        args += ["--wal-hard-limit-mb", str(node["wal_hard_limit_mb"])]
    if node.get("s3_bucket"):
        args += ["--s3-bucket", node["s3_bucket"]]
    return args


def dynamic_server_java_args(mesh, settings, folder, server):
    role = server.get("role", "sim")
    xmx = settings.get("proxyXmx", "1G") if role == "proxy" else settings["xmx"]
    coord = mesh["coordinator"]
    chunkstores = mesh_chunkstores(mesh)
    cs = chunkstores[0]
    cs_addr = chunkstore_data_spec(chunkstores)
    shift = mesh.get("base_cell_shift", DEFAULT_BASE_CELL_SHIFT)
    comp = dynamic_compression(mesh)
    args = [f"-Xms{xmx}", f"-Xmx{xmx}", "-XX:+UseG1GC", "-XX:MaxGCPauseMillis=40", "-Djava.awt.headless=true",
            "-Dminecraft.api.discovery.host=http://127.0.0.1:9/",
            f"-Dcrowdedkingdoms.server.clusterId={server['id']}",
            f"-Dcrowdedkingdoms.server.clusterRole={role}",
            f"-Dcrowdedkingdoms.server.coordinator={coord['host']}:{coord['port']}",
            f"-Dcrowdedkingdoms.server.coordinatorId={coord['id']}",
            "-Dcrowdedkingdoms.server.neighborLinksOnly=true",
            f"-Dcrowdedkingdoms.server.publicAddress={server['host']}:{server['port']}",
            f"-Dcrowdedkingdoms.server.internalAddress={server['host']}:{server['port']}",
            f"-Dcrowdedkingdoms.server.linkAddress={server['host']}:{server['link']}",
            f"-Dcrowdedkingdoms.server.baseCellShift={shift}",
            f"-Dcrowdedkingdoms.env={folder}/crowdy.env",
            f"-Dcrowdedkingdoms.server.scriptFile={folder}/steps.txt",
            "-Dcrowdedkingdoms.server.meter=true"]
    if coord.get("relay_start_limit_ms") is not None:
        args.append(f"-Dcrowdedkingdoms.server.relayStartLimitMs={coord['relay_start_limit_ms']}")
    if role == "proxy":
        args.append("-Dcrowdedkingdoms.server.role=proxy")
        if comp["proxy_level"] is not None:
            args.append(f"-Dcrowdedkingdoms.server.compressionLevel={comp['proxy_level']}")
    else:
        args += [f"-Dcrowdedkingdoms.server.chunkStore={cs_addr}",
                 f"-Dcrowdedkingdoms.server.chunkStoreId={cs['id']}",
                 "-Dcrowdedkingdoms.server.dynamicLeasing=true"]
        if coord.get("idle_release_ms") is not None:
            args.append(f"-Dcrowdedkingdoms.server.idleCellReleaseMs={coord['idle_release_ms']}")
    if not comp["native_compression"]:
        args.append("-Dcrowdedkingdoms.server.nativeCompression=false")
    if settings["fake"]:
        args += ["-Dcrowdedkingdoms.server.fakeCk=true", f"-Dcrowdedkingdoms.server.fakeHubDir={settings.get('fakeHubDir', folder + '/fake-hub')}"]
    args += settings.get("flags", [])
    return args + ["-jar", f"{folder}/fabric-server-launch.jar", "nogui"]


def install_dynamic_node_config(folder, node):
    """Select the role/node-specific config from an unpacked dynamic payload into config/crowdedkingdoms-server.json."""
    cfg_dir = Path(folder) / "config"
    candidates = [
        cfg_dir / "nodes" / f"{node['id']}.json",
        cfg_dir / ("crowdedkingdoms-proxy.json" if node.get("role") == "proxy" else "crowdedkingdoms-sim.json"),
    ]
    for src in candidates:
        if src.exists():
            shutil.copy(src, cfg_dir / "crowdedkingdoms-server.json")
            return src
    return None


def dynamic_local_up(run, mesh, settings, only, args):
    stages = dynamic_start_stages(mesh, only)
    all_nodes = [n for _, nodes in stages for n in nodes]
    already = [f"{n['id']} (pid {running_pid(local_folder(run, n))})" for n in all_nodes if running_pid(local_folder(run, n))]
    if already:
        sys.exit(f"up: still running: {', '.join(already)}. `down` them first")
    settings["fakeHubDir"] = str(run / "fake-hub")
    (run / "fake-hub").mkdir(exist_ok=True)
    template = None
    for stage, nodes in stages:
        starts = {}
        for node in nodes:
            folder = local_folder(run, node)
            if args.fresh and folder.exists():
                shutil.rmtree(folder)
            folder.mkdir(parents=True, exist_ok=True)
            subprocess.run(["tar", "-xf", str(run / "payload.tar"), "-C", str(folder)], check=True)
            if stage == "coordinator":
                state_dir = Path(node.get("state_dir") or (folder / "state"))
                if args.fresh and state_dir.exists():
                    shutil.rmtree(state_dir)
                state_dir.mkdir(parents=True, exist_ok=True)
                cmd = ["java"] + coordinator_java_args(settings, str(folder), node)
                env = load_env_file(folder / "crowdy.env")
            elif stage == "chunkstore":
                data_dir = Path(node.get("data_dir") or (folder / "data"))
                if args.fresh and data_dir.exists():
                    shutil.rmtree(data_dir)
                data_dir.mkdir(parents=True, exist_ok=True)
                cmd = ["java"] + chunkstore_java_args(settings, str(folder), node)
                env = load_env_file(folder / "crowdy.env")
            else:
                install_dynamic_node_config(folder, node)
                ages = folder / "world" / "crowdedkingdoms" / "ages"
                ages.mkdir(parents=True, exist_ok=True)
                for file in (folder / "ages").iterdir():
                    shutil.copy(file, ages / file.name)
                (folder / "server.properties").write_text(properties(mesh, settings, node))
                (folder / "steps.txt").write_text("\n".join(first_steps(mesh)) + "\n")
                if template is None:
                    template = next((local_folder(run, s) for s in mesh["servers"] if (local_folder(run, s) / "libraries").is_dir()), None)
                if template is not None and template != folder and not (folder / "libraries").exists():
                    for part in ("libraries", "versions", ".fabric", "server.jar"):
                        source = template / part
                        if source.is_dir():
                            shutil.copytree(source, folder / part, dirs_exist_ok=True)
                        elif source.exists():
                            shutil.copy(source, folder / part)
                cmd = ["java"] + dynamic_server_java_args(mesh, settings, str(folder), node)
                env = None
            log = open(folder / "server.log", "ab")
            starts[node["id"]] = log.tell()
            process = subprocess.Popen(cmd, cwd=folder, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                                       env=env, start_new_session=True)
            (folder / "pid").write_text(str(process.pid))
            print(f"[{stage}] {node['id']} started, pid {process.pid}, port {node['port']}")
            if stage in ("sim", "proxy") and template is None:
                wait_for(folder / "server.log", r"Done \(", 600, starts[node["id"]])
                template = folder
        # Wait for the stage to become ready before starting dependent stages.
        for node in nodes:
            log = local_folder(run, node) / "server.log"
            if stage == "coordinator":
                if wait_for(log, r"listening on|Coordinator", 60, starts[node["id"]]) is None:
                    print(f"[coordinator] {node['id']} did not announce readiness; see {log}")
            elif stage == "chunkstore":
                if wait_for(log, r"listening on|ChunkStore", 60, starts[node["id"]]) is None:
                    print(f"[chunkstore] {node['id']} did not announce readiness; see {log}")
            else:
                if wait_for(log, r"Done \(", 600, starts[node["id"]]) is None:
                    print(f"[{stage}] {node['id']} did not finish starting; see {log}")
                elif wait_for(log, r"Crowded Kingdoms (?:meter:|proxy)", 40, starts[node["id"]]) is None:
                    print(f"[{stage}] {node['id']} is up but has written no meter/proxy line yet")


def dynamic_remote_up(run, mesh, settings, only, args):
    payload = run / "payload.tar"
    stages = dynamic_start_stages(mesh, only)
    peers = sorted({n["host"] for n in dynamic_nodes(mesh)} | allowed(run))
    allow = " ".join(peers)

    # On --fresh with coordinator in scope, stop existing proxies and sims FIRST so still-running sims from a prior run
    # cannot immediately reconnect to the wiped coordinator and re-seed its GlobalStateStore with a stale whitelist!
    if args.fresh and any(st == "coordinator" for st, _ in stages):
        for stop_stage, stop_nodes in dynamic_stop_stages(mesh, only):
            if stop_stage not in ("proxy", "sim"):
                continue
            each(
                stop_nodes,
                lambda n, uc=True: ssh(
                    n,
                    remote_stop(15, unit=dynamic_unit_name(n), remote_dir=dynamic_remote_dir(n), use_console=uc) + "echo stopped",
                    timeout=60,
                ),
                f"pre-stop:{stop_stage}",
                workers=args.workers,
            )
            print(f"up [--fresh pre-stop {stop_stage}]: {len(stop_nodes)} stopped")

    for stage, nodes in stages:
        def bring(node, _stage=stage):
            rdir = dynamic_remote_dir(node)
            unit_name = dynamic_unit_name(node)
            use_console = _stage in ("sim", "proxy")
            if not args.restart_only:
                with open(payload, "rb") as file:
                    copy_res = subprocess.run(["tailscale", "ssh", f"ubuntu@{node['ssh']}", f"cat > /tmp/mc-mesh-{node['id']}-payload.tar"],
                                              stdin=file, capture_output=True, timeout=600)
                if copy_res.returncode != 0:
                    raise RuntimeError("copy: " + copy_res.stderr.decode(errors="replace").strip()[-200:])
            if _stage == "coordinator":
                exec_args = coordinator_java_args(settings, rdir, node)
                extra_dir = f"mkdir -p {node.get('state_dir') or (rdir + '/state')}"
                env_line = [f"EnvironmentFile={rdir}/crowdy.env"]
                ports = str(node["port"])
                mc_setup = ""
            elif _stage == "chunkstore":
                exec_args = chunkstore_java_args(settings, rdir, node)
                extra_dir = f"mkdir -p {node.get('data_dir') or (rdir + '/data')}"
                env_line = [f"EnvironmentFile={rdir}/crowdy.env"]
                ctrl_port = node.get("control_port") or (node["port"] + 1)
                ports = f"{node['port']},{ctrl_port}"
                mc_setup = ""
            else:
                exec_args = dynamic_server_java_args(mesh, settings, rdir, node)
                extra_dir = "mkdir -p world/crowdedkingdoms/ages\ncp -rn ages/. world/crowdedkingdoms/ages/ 2>/dev/null || true"
                env_line = ["Environment=CK_SEAM_METER=0"]
                ports = f"{node['port']},{node['link']}"
                fallback_cfg = "crowdedkingdoms-proxy.json" if _stage == "proxy" else "crowdedkingdoms-sim.json"
                mc_setup = f"""# Strip control-plane coordinator secret from sim/proxy nodes (least privilege).
grep -v '^CROWDY_COORDINATOR_SECRET=' crowdy.env > crowdy.env.tmp && mv crowdy.env.tmp crowdy.env && chmod 600 crowdy.env
if [ -f config/nodes/{node['id']}.json ]; then
  cp config/nodes/{node['id']}.json config/crowdedkingdoms-server.json
elif [ -f config/{fallback_cfg} ]; then
  cp config/{fallback_cfg} config/crowdedkingdoms-server.json
fi
cat > server.properties <<'PROP'
{properties(mesh, settings, node)}PROP
cat > steps.txt <<'STEPS'
{chr(10).join(first_steps(mesh))}
STEPS"""

            unit = "\n".join([
                "[Unit]", f"Description=CrowdyCraft dynamic {_stage} {node['id']}", "After=network-online.target",
                "[Service]", f"WorkingDirectory={rdir}", "User=ubuntu", "LimitNOFILE=200000",
                *env_line,
                "ExecStart=/usr/bin/java " + " ".join(exec_args),
                "Restart=on-failure", "RestartSec=5",
                f"StandardOutput=append:{rdir}/server.log", f"StandardError=append:{rdir}/server.log",
                "[Install]", "WantedBy=multi-user.target", "",
            ])
            if args.fresh:
                if _stage == "coordinator":
                    st_dir = node.get("state_dir") or f"{rdir}/state"
                    extra_rm = f" {shlex.quote(st_dir)}" if st_dir != f"{rdir}/state" else ""
                    fresh_cmd = f"rm -rf world server.log steps.txt state data{extra_rm}"
                elif _stage == "chunkstore":
                    d_dir = node.get("data_dir") or f"{rdir}/data"
                    extra_rm = f" {shlex.quote(d_dir)}" if d_dir != f"{rdir}/data" else ""
                    fresh_cmd = f"rm -rf world server.log steps.txt state data{extra_rm}"
                else:
                    fresh_cmd = "rm -rf world server.log steps.txt"
            else:
                fresh_cmd = "true"
            script = f"""set -euo pipefail
{QUIET_UPGRADES}if ! command -v java >/dev/null 2>&1; then
  sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 update -qq >/tmp/apt-java.log 2>&1
  sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -qq openjdk-25-jre-headless >>/tmp/apt-java.log 2>&1
fi
{remote_stop(unit=unit_name, remote_dir=rdir, use_console=use_console)}sudo mkdir -p {rdir}
sudo chown -R ubuntu:ubuntu {rdir}
cd {rdir}
{'true' if args.restart_only else f'tar -xf /tmp/mc-mesh-{node["id"]}-payload.tar -C {rdir}'}
{fresh_cmd}
{extra_dir}
chmod 600 crowdy.env
{mc_setup}
sudo tee /etc/systemd/system/{unit_name}.service >/dev/null <<'UNIT'
{unit}UNIT
if [ -n "{allow}" ] && [ "{node['bind']}" = "0.0.0.0" ]; then
  sudo ufw --force disable >/dev/null 2>&1 || true
  {{ echo '*filter'; echo ':MESH - [0:0]'; echo '-F MESH'; echo '-A MESH -i lo -j ACCEPT'
    for ip in {allow}; do echo "-A MESH -s $ip -j ACCEPT"; done
    echo '-A MESH -j DROP'; echo 'COMMIT'; }} | sudo iptables-restore --noflush
  sudo iptables -C INPUT ! -i tailscale0 -p tcp -m multiport --dports {ports} -j MESH 2>/dev/null \\
    || sudo iptables -I INPUT ! -i tailscale0 -p tcp -m multiport --dports {ports} -j MESH
fi
sudo systemctl daemon-reload
sudo systemctl start {unit_name}
echo started
"""
            return ssh(node, "bash -s", timeout=900, input=script).strip().splitlines()[-1]

        done = each(nodes, bring, f"up:{stage}", workers=args.workers)
        started_count = sum(1 for v in done.values() if v == "started")
        print(f"up [{stage}]: {started_count} of {len(nodes)} started")
        if started_count < len(nodes):
            sys.exit(f"up [{stage}]: {len(nodes) - started_count} node(s) failed; stopping before dependent stages")


def dynamic_local_down(run, mesh, only, args):
    stages = dynamic_stop_stages(mesh, only)
    left = 0
    for stage, nodes in stages:
        told = {}
        for node in nodes:
            pid = running_pid(local_folder(run, node))
            if pid is None:
                (local_folder(run, node) / "pid").unlink(missing_ok=True)
                continue
            os.kill(pid, signal.SIGTERM)
            told[node["id"]] = pid
        deadline = time.time() + args.wait
        while told and time.time() < deadline and any(pid_alive(pid) for pid in told.values()):
            time.sleep(0.5)
        for node in nodes:
            pid = told.get(node["id"])
            if pid is None:
                continue
            if pid_alive(pid) and args.kill:
                os.kill(pid, signal.SIGKILL)
                time.sleep(0.5)
            if pid_alive(pid):
                left += 1
                print(f"[{stage}] {node['id']} was told to stop and is still running after {args.wait:g} s (pid {pid}); its pid file is kept")
            else:
                (local_folder(run, node) / "pid").unlink(missing_ok=True)
                print(f"[{stage}] {node['id']} stopped")
    if left:
        sys.exit(1)


def dynamic_remote_down(run, mesh, only, args):
    stages = dynamic_stop_stages(mesh, only)
    total = 0
    stopped = 0
    for stage, nodes in stages:
        use_console = stage in ("proxy", "sim")
        done = each(
            nodes,
            lambda n, uc=use_console: ssh(
                n,
                remote_stop(args.wait, unit=dynamic_unit_name(n), remote_dir=dynamic_remote_dir(n), use_console=uc) + "echo stopped",
                timeout=args.wait + 60,
            ).strip().splitlines(),
            f"down:{stage}",
        )
        for name, lines in sorted(done.items()):
            if len(lines) > 1:
                print(f"[{stage}] {name}: {lines[0]}")
        stage_ok = sum(1 for lines in done.values() if lines and lines[-1] == "stopped")
        print(f"down [{stage}]: {stage_ok} of {len(nodes)} stopped")
        total += len(nodes)
        stopped += stage_ok
    print(f"down: {stopped} of {total} stopped")


def cmd_up(args):
    run = Path(args.run)
    mesh = load(run)
    settings = json.loads((run / "settings.json").read_text())
    only = set(args.only.split(",")) if args.only else None
    if is_dynamic(mesh):
        if mesh["local"]:
            return dynamic_local_up(run, mesh, settings, only, args)
        return dynamic_remote_up(run, mesh, settings, only, args)
    servers = [s for s in mesh["servers"] if only is None or s["id"] in only]
    if not mesh["local"]:
        return remote_up(run, mesh, settings, servers, args)
    settings["fakeHubDir"] = str(run / "fake-hub")
    (run / "fake-hub").mkdir(exist_ok=True)
    template = None
    starts = {}
    already = [f"{s['id']} (pid {running_pid(local_folder(run, s))})" for s in servers if running_pid(local_folder(run, s))]
    if already:
        # A second server on the same folder and port cannot bind, and waits for a "Done" that never comes.
        sys.exit(f"up: still running: {', '.join(already)}. `down` them first")
    for server in servers:
        folder = local_folder(run, server)
        if args.fresh and folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar", "-xf", str(run / "payload.tar"), "-C", str(folder)], check=True)
        ages = folder / "world" / "crowdedkingdoms" / "ages"
        ages.mkdir(parents=True, exist_ok=True)
        for file in (folder / "ages").iterdir():
            shutil.copy(file, ages / file.name)
        (folder / "server.properties").write_text(properties(mesh, settings, server))
        # Written anew at every start, as on a remote server: a server reads its step file from the top when it
        # starts, so what was appended while it ran (a stage, a scenario, a console line) would all play again.
        (folder / "steps.txt").write_text("\n".join(first_steps(mesh)) + "\n")
        # The launcher fetches the game and its libraries on its first run: once, then copied.
        if template is None:
            template = next((local_folder(run, s) for s in mesh["servers"] if (local_folder(run, s) / "libraries").is_dir()), None)
        if template is not None and template != folder and not (folder / "libraries").exists():
            for part in ("libraries", "versions", ".fabric", "server.jar"):
                source = template / part
                if source.is_dir():
                    shutil.copytree(source, folder / part, dirs_exist_ok=True)
                elif source.exists():
                    shutil.copy(source, folder / part)
        log = open(folder / "server.log", "ab")
        starts[server["id"]] = log.tell()
        process = subprocess.Popen(["java"] + java_args(settings, str(folder), server), cwd=folder, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                                   start_new_session=True)
        (folder / "pid").write_text(str(process.pid))
        print(f"{server['id']} started, pid {process.pid}, port {server['port']}")
        if template is None:
            # Let the first one fetch before the rest copy from it.
            wait_for(folder / "server.log", r"Done \(", 600, starts[server["id"]])
            template = folder
    for server in servers:
        log = local_folder(run, server) / "server.log"
        if wait_for(log, r"Done \(", 600, starts[server["id"]]) is None:
            print(f"{server['id']} did not finish starting; see {log}")
        elif wait_for(log, r"Crowded Kingdoms meter:", 40, starts[server["id"]]) is None:
            # The game says Done a moment before the mod takes logins; its first meter line (ten seconds of ticks)
            # says it is running. A bot that joins in between is closed by the server and is not retried.
            print(f"{server['id']} is up but has written no meter line yet; give it a moment before `bots`")


def wait_for(path, pattern, seconds, start=0):
    deadline = time.time() + seconds
    regex = re.compile(pattern)
    while time.time() < deadline:
        if path.exists():
            with open(path, "rb") as file:
                file.seek(start)
                for line in file.read().decode(errors="replace").splitlines():
                    if regex.search(line):
                        return line
        time.sleep(1)
    return None


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def running_pid(folder):
    """The pid a local server's pid file names, if that process is still there."""
    pid_file = folder / "pid"
    try:
        pid = int(pid_file.read_text())
    except (OSError, ValueError):
        return None
    return pid if pid_alive(pid) else None


def cmd_down(args):
    run = Path(args.run)
    mesh = load(run)
    only = set(args.only.split(",")) if args.only else None
    if is_dynamic(mesh):
        if mesh["local"]:
            return dynamic_local_down(run, mesh, only, args)
        return dynamic_remote_down(run, mesh, only, args)
    servers = [s for s in mesh["servers"] if only is None or s["id"] in only]
    if not mesh["local"]:
        # The console's stop first, so the world is saved and the server says so; systemd's stop after it.
        done = each(servers, lambda s: ssh(s, remote_stop(args.wait) + "echo stopped", timeout=args.wait + 60).strip().splitlines(), "down")
        for name, lines in sorted(done.items()):
            if len(lines) > 1:
                print(f"{name}: {lines[0]}")
        print(f"down: {sum(1 for lines in done.values() if lines and lines[-1] == 'stopped')} of {len(servers)} stopped")
        return None
    told = {}
    for server in servers:
        pid = running_pid(local_folder(run, server))
        if pid is None:
            (local_folder(run, server) / "pid").unlink(missing_ok=True)
            continue
        os.kill(pid, signal.SIGTERM)
        told[server["id"]] = pid
    # A server saves its world before it goes, and a busy one takes its time: the pid file stays until the process
    # is gone, so a following `up` does not start a second server beside one that is still stopping.
    deadline = time.time() + args.wait
    while told and time.time() < deadline and any(pid_alive(pid) for pid in told.values()):
        time.sleep(0.5)
    left = 0
    for server in servers:
        pid = told.get(server["id"])
        if pid is None:
            continue
        if pid_alive(pid) and args.kill:
            os.kill(pid, signal.SIGKILL)
            time.sleep(0.5)
        if pid_alive(pid):
            left += 1
            print(f"{server['id']} was told to stop and is still running after {args.wait:g} s (pid {pid}); its pid file is kept. `down` again waits again, --kill ends it")
        else:
            (local_folder(run, server) / "pid").unlink(missing_ok=True)
            print(f"{server['id']} stopped")
    if left:
        sys.exit(1)


# ----- remote servers -----

def ssh(server, command, timeout=120, input=None):
    """Tailscale SSH as ubuntu; the reply's text, or raises with what the far side said."""
    # A log cut at a byte count can end inside a character: decoded leniently, never an error.
    result = subprocess.run(["tailscale", "ssh", f"ubuntu@{server['ssh']}", command], capture_output=True, encoding="utf-8", errors="replace",
                            timeout=timeout, input=input)
    if result.returncode != 0:
        raise RuntimeError(f"{server.get('vm', server['id'])}: {result.stderr.strip()[-300:] or result.stdout.strip()[-300:]}")
    return result.stdout


def allowed(run):
    """The addresses that may reach the game and link ports besides the servers' own: the run's machines (allow.json,
    from `hosts`) and the ones an operator added (allow-extra.json, from `allow`: a camera's, say)."""
    out = set()
    for name in ("allow.json", "allow-extra.json"):
        if (run / name).exists():
            out |= set(json.loads((run / name).read_text()))
    return out


def cmd_allow(args):
    """One more address may reach every server's game port: now, and after any later `up`."""
    import ipaddress
    address = str(ipaddress.ip_address(args.address))
    run = Path(args.run)
    mesh = load(run)
    if mesh.get("local"):
        sys.exit("allow: a local mesh has no firewall")
    extra = run / "allow-extra.json"
    known = set(json.loads(extra.read_text())) if extra.exists() else set()
    extra.write_text(json.dumps(sorted(known | {address})))
    rule = f"-s {address}/32 -j ACCEPT"
    done = each(mesh["servers"], lambda server: ssh(server, f"sudo iptables -C MESH {rule} 2>/dev/null || sudo iptables -I MESH 2 {rule}", timeout=60), "allow")
    print(f"allow: {address} on {len(done)} of {len(mesh['servers'])} servers")


def each(servers, work, what, workers=24):
    """Runs work(server) for every server at once; prints who failed; returns {id: result}."""
    results = {}
    failed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, server): server for server in servers}
        for future in concurrent.futures.as_completed(futures):
            server = futures[future]
            try:
                results[server["id"]] = future.result()
            except Exception as e:  # noqa: BLE001 - every failure is reported by name
                failed.append(f"{server['id']}: {e}")
    if failed:
        print(f"{what}: {len(failed)} of {len(servers)} failed", file=sys.stderr)
        for line in sorted(failed)[:20]:
            print("  " + line, file=sys.stderr)
    return results


def remote_up(run, mesh, settings, servers, args):
    payload = run / "payload.tar"
    peers = sorted({s["host"] for s in mesh["servers"]} | allowed(run))

    def bring(server):
        if not args.restart_only:
            with open(payload, "rb") as file:
                copy = subprocess.run(["tailscale", "ssh", f"ubuntu@{server['ssh']}", "cat > /tmp/mc-mesh-payload.tar"], stdin=file, capture_output=True,
                                      timeout=600)
            if copy.returncode != 0:
                raise RuntimeError("copy: " + copy.stderr.decode(errors="replace").strip()[-200:])
        unit = "\n".join([
            "[Unit]", f"Description=CrowdyCraft mesh {server['id']}", "After=network-online.target", "[Service]", f"WorkingDirectory={REMOTE_DIR}",
            "User=ubuntu", "LimitNOFILE=200000", "ExecStart=/usr/bin/java " + " ".join(java_args(settings, REMOTE_DIR, server)), "Restart=on-failure",
            "RestartSec=5", f"StandardOutput=append:{REMOTE_DIR}/server.log", f"StandardError=append:{REMOTE_DIR}/server.log", "[Install]",
            "WantedBy=multi-user.target", ""])
        allow = " ".join(peers)
        script = f"""set -euo pipefail
{QUIET_UPGRADES}if ! command -v java >/dev/null 2>&1; then
  sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 update -qq >/tmp/apt-java.log 2>&1
  sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -qq openjdk-25-jre-headless >>/tmp/apt-java.log 2>&1
fi
{remote_stop()}sudo mkdir -p {REMOTE_DIR}
sudo chown -R ubuntu:ubuntu {REMOTE_DIR}
cd {REMOTE_DIR}
{'true' if args.restart_only else 'tar -xf /tmp/mc-mesh-payload.tar -C ' + REMOTE_DIR}
{'rm -rf world server.log steps.txt' if args.fresh else 'true'}
mkdir -p world/crowdedkingdoms/ages
cp -rn ages/. world/crowdedkingdoms/ages/ 2>/dev/null || true
chmod 600 crowdy.env
cat > server.properties <<'PROP'
{properties(mesh, settings, server)}PROP
# Written anew at every start: a server reads its step file from the top when it starts, so steps a test appended
# while it ran (a scenario's, a console line) would otherwise all play again.
cat > steps.txt <<'STEPS'
{chr(10).join(first_steps(mesh))}
STEPS
sudo tee /etc/systemd/system/mc-mesh.service >/dev/null <<'UNIT'
{unit}UNIT
# The game and link ports answer only this mesh's own machines (and the tailnet); the server is in offline mode.
# One iptables chain, loaded in one go: ufw takes two seconds a rule, which is four minutes for a hundred machines.
if [ -n "{allow}" ] && [ "{server['bind']}" = "0.0.0.0" ]; then
  sudo ufw --force disable >/dev/null 2>&1 || true
  {{ echo '*filter'; echo ':MESH - [0:0]'; echo '-F MESH'; echo '-A MESH -i lo -j ACCEPT'
    for ip in {allow}; do echo "-A MESH -s $ip -j ACCEPT"; done
    echo '-A MESH -j DROP'; echo 'COMMIT'; }} | sudo iptables-restore --noflush
  sudo iptables -C INPUT ! -i tailscale0 -p tcp -m multiport --dports {GAME_PORT},{LINK_PORT} -j MESH 2>/dev/null \
    || sudo iptables -I INPUT ! -i tailscale0 -p tcp -m multiport --dports {GAME_PORT},{LINK_PORT} -j MESH
fi
sudo systemctl daemon-reload
sudo systemctl start mc-mesh
echo started
"""
        return ssh(server, "bash -s", timeout=900, input=script).strip().splitlines()[-1]

    done = each(servers, bring, "up", workers=args.workers)
    print(f"up: {sum(1 for v in done.values() if v == 'started')} of {len(servers)} started")


# ----- watching -----

# The mod's meter line, one every ten seconds: a fixed head, then groups name[...] in any number. parts, sent, link
# and signin are the ones of 2026-11-25; fleet[...] (the fleet session) and feat[...], feat2[...], feat3[...] (what
# the game's features cost across lines) come after, and any later group is read the same way, so a new group or key
# needs no change here. An old jar has fewer.
METER = re.compile(r"Crowded Kingdoms meter: tps=(\S+) msptAvg=(\S+) msptP95=(\S+) msptMax=(\S+) players=(\d+) links=(\d+) heapMB=(\d+)(.*)")
GROUP = re.compile(r"(\w+)\[([^\]]*)\]")
PAIR = re.compile(r"(?:^|\s)([^\s=\[\]]+)=(-?\d+(?:\.\d+)?)(?=\s|$)")
# Groups whose numbers are of one meter interval (since the last line), not since the server started: the feature
# meter's. Every line of them counts, so the lines between two readings are added up. The other groups (signin,
# fleet) count since the server started, and the last line says it all.
PER_LINE = re.compile(r"^feat\d*$")
# The feature meter's groups this version of the tooling has read the mod's docs/mesh-feature-meter.md for: feat to
# feat12 (cks-minecraft-mod at d7dbf23e, 2026-12-07). A group beside these is one the mod added since: its keys are
# still read and added up as any group's are, and `watch` and holdlog.py show it under its own name as unknown, so
# that a new group is seen on the day it is first run and not found missing afterwards.
KNOWN_GROUPS = frozenset(["feat"] + [f"feat{n}" for n in range(2, 13)])
# In the other groups, a key that is a reading rather than a count: a percentile, a most, a mean.
READING = re.compile(r"(P\d+|Max|Avg|Mean)$")
# In the other groups, counts that are "now", not "since the start": added up over servers, never subtracted over time.
# The fleet session's: the players it carries, the players here whose session is this server's to hold, those of them
# not carried just now, those of the uncarried CK let go for idleness, and whether the session is up. (`left` beside
# them counts carries let go because a player left the game, since the server started.)
NOW = {"fleet": {"carried", "here", "uncarried", "idle", "up"}}
# A server whose log has had no meter line for this long is not reporting.
SILENT_AFTER = 45.0
# The status an API instance that takes players has, in the line a versions command prints for it (`api-instance`).
READY = "ReadyForClients"
# A meter line is written every so many ticks, however long they took: ten seconds on a server that keeps up, longer
# on one that is behind. A time added up over lines is divided by this for the time a tick.
METER_TICKS = 200
# A meter line under this pace is one to explain (the ladder's line: 19.5 ticks a second).
SLOW_TPS = 19.5
# A single piece of work on the server thread this long is a tick's whole time gone: named as what made a line slow.
SLOW_PIECE_US = 50_000
# The mod's line as a server starts, with cluster.autosaveApart: the second of every five minutes it saves the world in.
SAVE_SLOT = re.compile(r"saves the world (\d+) s into every (\d+) s")
# A read of the app's stored edits that brought news (cks-minecraft-mod PR 51), and the line before it (one a cell).
# From the jar that reads the columns a server runs (2026-12-02) the area is named four ways: the whole area (a14,4), this
# server's columns of it (a15,3:1f1f...), an area read for a server that cannot read (a16,2@east) and columns of it read
# for that server (a15,2@east:e0e0...).
EDIT_READ = re.compile(r"Loaded (\d+) block edits in area (a-?\d+,-?\d+(?:@[A-Za-z0-9_-]+)?(?::[0-9a-f]+)?) \((whole|since the last read)\): (\d+) new to this server, "
                       r"(\d+) put in, (\d+) waiting for their chunks, (\d+) sent to the servers that run them")
EDIT_READ_OLD = re.compile(r"Loaded (\d+) block edits around cell (\S+)")
# The seam's own line for one neighbour, written every ten seconds or so: whether this server's ticks wait for that
# neighbour now (held=1: the two are in step; 0: it was let go), the ticks it must keep up for to be taken back
# (need), and the slips counted since the server started.
# Jars from 2026-12-01 end the line with stepTicks=, freeTicks= and letGos=, totals since the server started: the ticks
# with something timed crossing that neighbour's line that waited for it, and those that did not.
SEAM_PEER = re.compile(r"redstone seam: (\S+) tick=\d+ .*?\bslips=(\d+) .*?\bheld=(\d+) kept=\d+ need=(\d+)(?:[^\n]*?\bstepTicks=(\d+) freeTicks=(\d+) letGos=(\d+))?")
# A server that ended by itself, and one that finished starting.
CRASHED = re.compile(r"Exception in server tick loop|This crash report has been saved to|A single server tick took|Encountered an unexpected exception")
STOPPING = re.compile(r"\]: Stopping server")
STARTED = re.compile(r"\]: Done \(\d")


def kind(group, key):
    """How one key of a meter group is read, over time and over servers:

    count  since the server started: over time the difference of two readings, over servers the sum
    tally  of one meter interval, a count or a time (a key ending Us or Ms): added up over lines and over servers
    now    what is there now: the last reading, added up over servers
    most   a longest or a percentile: over time the worst, over servers the median and the worst

    The feature meter's groups say it in the key (docs/mesh-feature-meter.md in the mod): ...Now, ...MaxUs, anything
    else a tally. In the others it is said here (NOW, READING)."""
    if PER_LINE.match(group):
        if key.endswith("Now"):
            return "now"
        return "most" if key.endswith(("MaxUs", "MaxMs")) else "tally"
    if key in NOW.get(group, ()):
        return "now"
    return "most" if READING.search(key) else "count"


def number(text):
    return float(text) if "." in text else int(text)


def show(value, thousands=False):
    """A number as it is written out: whole ones in full (a count in the millions is not rounded), others to a tenth
    or a hundredth."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if float(value).is_integer():
        return f"{int(value):,}" if thousands else str(int(value))
    text = f"{value:,.2f}" if thousands else f"{value:.2f}"
    return text.rstrip("0").rstrip(".")


def numbers(text):
    """key=number pairs of one group's text, in order; a value that is not one number (a range, a list) is left out."""
    return {key: number(value) for key, value in PAIR.findall(text or "")}


def parse_meter(line):
    """One meter line as a dict: the head's numbers, each group's text (text) and its numbers (groups). None if it is not one."""
    match = METER.search(line)
    if not match:
        return None
    text = {name: body for name, body in GROUP.findall(match.group(8))}
    # The time of day the server wrote it at, when the line still has its head: [HH:MM:SS].
    at = re.match(r"\s*\[(\d\d):(\d\d):(\d\d)\]", line)
    return {"tps": float(match.group(1)), "avg": float(match.group(2)), "p95": float(match.group(3)), "max": float(match.group(4)),
            "players": int(match.group(5)), "links": int(match.group(6)), "heap": int(match.group(7)), "text": text,
            "groups": {name: numbers(body) for name, body in text.items()},
            "at": f"{at.group(1)}:{at.group(2)}:{at.group(3)}" if at else None}


def save_slot(text):
    """(second, of every so many) a server says it saves the world in, from the last such line of a piece of log; None
    when it has none (a jar without cluster.autosaveApart, or the switch off: the game's own count of ticks then)."""
    found = SAVE_SLOT.findall(text or "")
    return (int(found[-1][0]), int(found[-1][1])) if found else None


def saved_in(line, slot):
    """Whether the ten seconds a meter line covers hold the second a server saves in: the line's own time back to
    200 ticks before it, at the pace it reports."""
    if not slot or not line.get("at") or not slot[1]:
        return False
    hours, minutes, seconds = (int(v) for v in line["at"].split(":"))
    end = hours * 3600 + minutes * 60 + seconds
    span = int(METER_TICKS / max(line["tps"], 1.0)) + 1
    return any((second - slot[0]) % slot[1] == 0 for second in range(end - span, end + 1))


def causes(line, slot=None, near=None):
    """What a meter line itself says could have made it slow, as [(cause, words)], the cause one of: cache write (the
    block cache's longest hand-over on the server thread, feat7 cacheOnMaxUs), edit read (stored edits put in,
    feat7 editApplyMaxUs, or a whole read in the line), kept write (feat5 keptWriteMaxUs), save (this server's save
    slot falls in the line), neighbour's save (a neighbour's does: `near` is {id: slot}), let-go (the seam let a
    neighbour go, feat6 seamLetGos), seam wait (one wait at the seam of a tick's length or more, feat2
    seamWaitMaxUs). Empty when the line names none of them."""
    groups = line.get("groups") or {}

    def of(group, key):
        return (groups.get(group) or {}).get(key, 0)

    out = []
    if of("feat7", "cacheOnMaxUs") >= SLOW_PIECE_US:
        out.append(("cache write", f"cache write {show(round(of('feat7', 'cacheOnMaxUs') / 1000, 1))} ms"))
    if of("feat7", "editApplyMaxUs") >= SLOW_PIECE_US:
        out.append(("edit read", f"edit read {show(round(of('feat7', 'editApplyMaxUs') / 1000, 1))} ms"))
    elif of("feat7", "editWhole"):
        out.append(("edit read", f"whole edit read ({show(of('feat7', 'editRows'))} rows, {show(of('feat7', 'editSet'))} set)"))
    if of("feat5", "keptWriteMaxUs") >= SLOW_PIECE_US:
        out.append(("kept write", f"kept write {show(round(of('feat5', 'keptWriteMaxUs') / 1000, 1))} ms"))
    if saved_in(line, slot):
        out.append(("save", "own save"))
    saving = sorted(sid for sid, other in (near or {}).items() if saved_in(line, other))
    if saving:
        out.append(("neighbour's save", f"{', '.join(saving)} save{'s' if len(saving) == 1 else ''}"))
    if of("feat6", "seamLetGos"):
        out.append(("let-go", f"{show(of('feat6', 'seamLetGos'))} let-go(s)"))
    if of("feat2", "seamWaitMaxUs") >= SLOW_PIECE_US:
        out.append(("seam wait", f"seam wait {show(round(of('feat2', 'seamWaitMaxUs') / 1000, 1))} ms"))
    return out


def slow_lines(lines, slot=None, near=None, under=SLOW_TPS):
    """The meter lines under the pace, each with what it can be put down to: [{at, tps, p95, max, causes, why}].
    A line that names nothing is `unattributed`, with its longest tick."""
    out = []
    for line in lines:
        if line["tps"] >= under:
            continue
        found = causes(line, slot, near)
        out.append({"at": line.get("at"), "tps": line["tps"], "p95": line["p95"], "max": line["max"],
                    "causes": [cause for cause, _ in found] or ["unattributed"],
                    "why": "; ".join(words for _, words in found) or f"unattributed (longest tick {show(line['max'])} ms)"})
    return out


def seam_peers(text):
    """{neighbour: {lines, held, needMost, slips}} from the seam's per-neighbour lines of a piece of log: how many
    there were, in how many this server's ticks waited for that neighbour (the pair in step), the most ticks it
    was asked to keep up for, and the slips counted since the server started as the last line has them. A jar that
    writes them adds stepTicks, freeTicks and letGos, since the server started, as the first and the last line of
    the piece have them (stepFirst, stepLast and so on): the share of the ticks in step is what was added between."""
    out = {}
    for peer, slips, held, need, step, free, let_gos in SEAM_PEER.findall(text or ""):
        into = out.setdefault(peer, {"lines": 0, "held": 0, "needMost": 0, "slips": 0})
        into["lines"] += 1
        into["held"] += int(held)
        into["needMost"] = max(into["needMost"], int(need))
        into["slips"] = int(slips)
        if step:
            for key, value in (("step", step), ("free", free), ("letGos", let_gos)):
                into.setdefault(key + "First", int(value))
                into[key + "Last"] = int(value)
    return out


def edit_reads(text):
    """The reads of stored edits a piece of log names: how many, how many of them whole, and the rows, the news, what
    was put in, what waits for its chunks and what went to the servers that run it, added up. The line of jars before
    PR 51 (one a cell) counts as a read with its rows. None when the piece has none."""
    new = EDIT_READ.findall(text or "")
    old = EDIT_READ_OLD.findall(text or "")
    if not new and not old:
        return None
    out = {"reads": len(new) + len(old), "whole": sum(1 for row in new if row[2] == "whole"), "rows": sum(int(row[0]) for row in new) + sum(int(row[0]) for row in old)}
    if new:
        out.update(new=sum(int(row[3]) for row in new), putIn=sum(int(row[4]) for row in new), waiting=sum(int(row[5]) for row in new),
                   sent=sum(int(row[6]) for row in new))
        # Reads made for another server, which had no player to read with: the area's name carries that server's id.
        other = [row for row in new if "@" in row[1]]
        if other:
            out.update(forOthers=len(other), forOthersRows=sum(int(row[0]) for row in other))
    if old:
        out["oldLines"] = len(old)
    return out


def meter_lines(text):
    """Every meter line of a piece of log, parsed, in order."""
    return [meter for meter in (parse_meter(line) for line in text.splitlines() if "Crowded Kingdoms meter:" in line) if meter]


def last_meter(text):
    lines = meter_lines(text)
    return lines[-1] if lines else None


def fold(lines):
    """What a run of meter lines says together: how many, the lowest pace and the longest ticks of any of them, and
    the per-interval groups (the feature meter's) with each key added up, or its most, or its last, by its kind."""
    out = {"lines": len(lines), "groups": {}}
    if not lines:
        return out
    out.update(tpsMin=min(line["tps"] for line in lines), p95Max=max(line["p95"] for line in lines), msptMax=max(line["max"] for line in lines),
               avg=round(sum(line["avg"] for line in lines) / len(lines), 3))
    for line in lines:
        for name, values in line["groups"].items():
            if not PER_LINE.match(name):
                continue
            into = out["groups"].setdefault(name, {})
            for key, value in values.items():
                how = kind(name, key)
                into[key] = value if how == "now" or key not in into else max(into[key], value) if how == "most" else into[key] + value
    # The server thread's whole work a tick: the tick itself, the players' packets handled before it and the tasks run
    # between ticks. The last two are not in msptAvg, and with players on the ground they are a quarter of the work
    # (feat5[packetUs taskUs], the mod's docs/mesh-feature-meter.md). An older jar has neither: no `busy` then.
    outside = [line["groups"].get("feat5") for line in lines]
    if all(group is not None and "packetUs" in group for group in outside):
        ticks = METER_TICKS * len(lines)
        packets = sum(group["packetUs"] for group in outside) / 1000.0 / ticks
        tasks = sum(group.get("taskUs", 0) for group in outside) / 1000.0 / ticks
        out.update(packetMs=round(packets, 3), taskMs=round(tasks, 3), busy=round(out["avg"] + packets + tasks, 3))
    return out


def server_row(server, text, lines=None, meter=None, context=None):
    """What `watch` knows of one server from a piece of its log: the last meter line's numbers (the columns), and
    `interval`, what the meter lines of that piece say together. `lines` are the meter lines that count toward the
    interval when they are not all of the text's; `meter` stands in when the text has no meter line. `context` is
    what the mesh knows of the server beside its log: its place in the grid, its save slot and its neighbours'."""
    found = meter_lines(text)
    lines = found if lines is None else lines
    meter = (found[-1] if found else meter) or {}
    context = context or {}
    interval = fold(lines)
    slow = slow_lines(lines, context.get("slot"), context.get("near"))
    if slow:
        interval["slow"] = slow
    # Of the log itself, when it is this reading's own piece and not the end of a log read for the first time.
    if context.get("counted", True):
        reads = edit_reads(text)
        if reads:
            interval["editReads"] = reads
        ended = {"crashed": len(CRASHED.findall(text)), "stopping": len(STOPPING.findall(text)), "started": len(STARTED.findall(text))}
        if any(ended.values()):
            interval["ended"] = ended
        peers = seam_peers(text)
        if peers:
            interval["seam"] = peers
    load_avg = re.search(r"LOAD (\S+)", text)
    seam = [float(v) for v in re.findall(r"redstone seam: \S+ tick=.* tps=(\S+)", text)[-8:]]
    groups = meter.get("text", {})
    return {"id": server["id"], "tps": meter.get("tps"), "avg": meter.get("avg"), "p95": meter.get("p95"), "max": meter.get("max"),
            "players": meter.get("players"), "links": meter.get("links"), "heap": meter.get("heap"), "parts": groups.get("parts", ""),
            "sent": groups.get("sent", ""), "link": groups.get("link", ""), "load": load_avg.group(1) if load_avg else "",
            "behind": len(re.findall(r"Can't keep up", text)), "seamTps": min(seam) if seam else None, "signin": groups.get("signin", ""),
            "groups": meter.get("groups", {}), "interval": interval, "place": "default" if server.get("default") else context.get("place"),
            # Ticks of 100 ms or more in this piece of the log: the meter writes a line for each (the mod's PR 67).
            "longTicks": len(re.findall(r"Crowded Kingdoms long tick: \d+ took", text))}


# ----- dynamic meshing telemetry -----

DYNAMIC_TS = re.compile(r"(?:\[(\d\d:\d\d:\d\d)\]|\b\d{4}-\d{2}-\d{2}[T ](\d\d:\d\d:\d\d))")
DYN_ACTIVE_CELLS = re.compile(r"\b(?:activeCells|active_cells)=(\d+)\b")
DYN_STANDBY_SIMS = re.compile(r"\b(?:standbySims|standby_sims|standby)=(\d+)\b")
DYN_LOADED_CHUNKS = re.compile(r"\b(?:loadedChunks|loaded_chunks|chunksLoaded|chunksNow)=(\d+)\b")
DYN_MIGRATIONS = re.compile(r"\b(?:cellMigrations|cell_migrations|migrations)=(\d+)\b")
DYN_MIGRATION_EVENT = re.compile(r"(?:cell migration[^\n]*(?:completed|done|finished|cutover)|migrated cell\b|cutover (?:completed|finished|took)\b)", re.I)
DYN_CUTOVER_MS = re.compile(
    r"(?:\b(?:cutoverMs|cutover_ms|cutover)=(\d+(?:\.\d+)?)(?:ms)?\b|"
    r"\bcutover\s+(?:took|in)\s+(\d+(?:\.\d+)?)\s*ms\b|"
    r"\bmigrated cell[^\n]*?\bin\s+(\d+(?:\.\d+)?)\s*ms\b)",
    re.I,
)
DYN_COMMIT_P99_MS = re.compile(r"\b(?:chunkStoreCommitP99Ms|commitP99Ms|commit_p99_ms|commitMsP99)=(\d+(?:\.\d+)?)\b")
DYN_COMMIT_SINGLE_MS = re.compile(
    r"(?:\b(?:chunkStoreCommitMs|commitMs|commit_ms)=(\d+(?:\.\d+)?)\b|"
    r"\bchunkstore[^\n]*commit(?:ted)?\s+(?:took|in)\s+(\d+(?:\.\d+)?)\s*ms\b)",
    re.I,
)
DYN_STALE_COUNTER = re.compile(r"\b(?:staleEpochCount|stale_epoch_count|staleEpochs|staleEpoch)=(\d+)\b")
DYN_STALE_EVENT = re.compile(r"(?:\bSTALE_EPOCH\b|PutStatus\.STALE_EPOCH|rejected[^\n]*stale[ _]epoch)", re.I)
DYN_PROXY_CLIENTS = re.compile(r"\b(?:connectedClients|connected_clients|proxyClients|heldPlayers|clients)=(\d+)\b")
DYN_WAL_BYTES = re.compile(r"\b(?:walBytes|wal_bytes)=(\d+)\b")
DYN_WAL_CHECKPOINTS = re.compile(r"\b(?:walCheckpoints|wal_checkpoints)=(\d+)\b")
DYN_WAL_ESCALATIONS = re.compile(r"\b(?:walEscalations|wal_escalations)=(\d+)\b")


def line_timestamp(line):
    """Extract HH:MM:SS from a Minecraft ([HH:MM:SS]) or ISO (YYYY-MM-DDTHH:MM:SS) log line, or None."""
    found = DYNAMIC_TS.search(line)
    return (found.group(1) or found.group(2)) if found else None


def _percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def parse_dynamic_log(text, role="sim", start="00:00:00", end="99:99:99"):
    """Extract dynamic meshing telemetry from a coordinator, chunkstore, sim, or proxy log piece within [start, end]."""
    out = {
        "activeCells": None,
        "activeCellsMax": None,
        "standbySims": None,
        "standbySimsMin": None,
        "loadedChunks": None,
        "loadedChunksMax": None,
        "cellMigrations": 0,
        "cutoverMs": [],
        "commitP99Samples": [],
        "commitSingleSamples": [],
        "chunkStoreCommitP99Ms": None,
        "staleEpochCount": 0,
        "staleEpochLines": [],
        "walBytes": None,
        "walBytesMax": None,
        "walCheckpoints": None,
        "walEscalations": None,
        "proxyConnectedClients": None,
        "linesInWindow": 0,
    }
    mig_counter_first = None
    mig_counter_last = None
    mig_events = 0
    stale_counter_max = 0
    stale_events = 0
    last_ts = None
    full_window = start <= "00:00:00" and end >= "99:99:99"

    for line in (text or "").splitlines():
        ts = line_timestamp(line)
        if ts is not None:
            last_ts = ts
        effective_ts = ts if ts is not None else last_ts
        if not full_window:
            if effective_ts is None or not (start <= effective_ts <= end):
                continue
        out["linesInWindow"] += 1

        m = DYN_ACTIVE_CELLS.search(line)
        if m:
            v = int(m.group(1))
            out["activeCells"] = v
            out["activeCellsMax"] = v if out["activeCellsMax"] is None else max(out["activeCellsMax"], v)

        m = DYN_STANDBY_SIMS.search(line)
        if m:
            v = int(m.group(1))
            out["standbySims"] = v
            out["standbySimsMin"] = v if out["standbySimsMin"] is None else min(out["standbySimsMin"], v)

        m = DYN_LOADED_CHUNKS.search(line)
        if m:
            v = int(m.group(1))
            out["loadedChunks"] = v
            out["loadedChunksMax"] = v if out["loadedChunksMax"] is None else max(out["loadedChunksMax"], v)

        m = DYN_MIGRATIONS.search(line)
        if m:
            v = int(m.group(1))
            if mig_counter_first is None:
                mig_counter_first = v
            mig_counter_last = v
        if DYN_MIGRATION_EVENT.search(line):
            mig_events += 1

        for cm in DYN_CUTOVER_MS.finditer(line):
            raw = cm.group(1) or cm.group(2) or cm.group(3)
            if raw is not None:
                out["cutoverMs"].append(float(raw))

        m = DYN_COMMIT_P99_MS.search(line)
        if m:
            out["commitP99Samples"].append(float(m.group(1)))
        for sm in DYN_COMMIT_SINGLE_MS.finditer(line):
            raw = sm.group(1) or sm.group(2)
            if raw is not None:
                out["commitSingleSamples"].append(float(raw))

        m = DYN_WAL_BYTES.search(line)
        if m:
            v = int(m.group(1))
            out["walBytes"] = v
            out["walBytesMax"] = v if out["walBytesMax"] is None else max(out["walBytesMax"], v)

        m = DYN_WAL_CHECKPOINTS.search(line)
        if m:
            v = int(m.group(1))
            out["walCheckpoints"] = v if out["walCheckpoints"] is None else max(out["walCheckpoints"], v)

        m = DYN_WAL_ESCALATIONS.search(line)
        if m:
            v = int(m.group(1))
            out["walEscalations"] = v if out["walEscalations"] is None else max(out["walEscalations"], v)

        stale_cnt = DYN_STALE_COUNTER.search(line)
        if stale_cnt:
            v = int(stale_cnt.group(1))
            if v > stale_counter_max:
                stale_counter_max = v
            if v > 0 and len(out["staleEpochLines"]) < 50:
                out["staleEpochLines"].append(line.strip()[:240])
        if DYN_STALE_EVENT.search(line):
            stale_events += 1
            if len(out["staleEpochLines"]) < 50 and line.strip()[:240] not in out["staleEpochLines"]:
                out["staleEpochLines"].append(line.strip()[:240])

        if role == "proxy":
            meter = parse_meter(line)
            if meter is not None:
                out["proxyConnectedClients"] = meter["players"]
            else:
                pm = DYN_PROXY_CLIENTS.search(line)
                if pm:
                    out["proxyConnectedClients"] = int(pm.group(1))

    # A single reading with a non-zero counter is kept as-is; multiple cumulative readings take the counter value
    # (or delta if a window started mid-run with >0), never double-counting beside event lines.
    mig_counter = (mig_counter_last - mig_counter_first) if (mig_counter_first is not None and mig_counter_last is not None and mig_counter_first > 0 and mig_counter_last > mig_counter_first) else (mig_counter_last or 0)
    out["cellMigrations"] = max(mig_events, mig_counter, len(out["cutoverMs"]) if not mig_events and not mig_counter else 0)
    if out["commitP99Samples"]:
        out["chunkStoreCommitP99Ms"] = round(max(out["commitP99Samples"]), 2)
    elif out["commitSingleSamples"]:
        out["chunkStoreCommitP99Ms"] = round(_percentile(out["commitSingleSamples"], 0.99), 2)
    out["staleEpochCount"] = max(stale_events, stale_counter_max)
    return out


def summarize_dynamic(mesh, rows, service_texts=None, server_texts=None):
    """Aggregate dynamic mesh telemetry across coordinator, all chunkstore shards, sim pool, and proxies for `watch`."""
    service_texts = service_texts or {}
    server_texts = server_texts or {}
    coord = mesh.get("coordinator") or {}
    coord_id = coord.get("id", "coord-1")
    chunkstores = mesh_chunkstores(mesh)
    if not chunkstores:
        chunkstores = [{"id": "chunkstore-1"}]
    cs_id = chunkstores[0].get("id", "chunkstore-1")

    coord_parsed = parse_dynamic_log(service_texts.get(coord_id, ""), role="coordinator")

    rows_by_id = {r["id"]: r for r in rows}
    per_sim_chunks = {}
    per_proxy_clients = {}
    stale_count = coord_parsed["staleEpochCount"]
    stale_lines = list(coord_parsed["staleEpochLines"])
    migrations = coord_parsed["cellMigrations"]
    cutovers = list(coord_parsed["cutoverMs"])

    cs_commit_p99s = []
    wal_bytes_max = None
    wal_checkpoints_total = 0
    wal_escalations_total = 0
    chunkstore_statuses = []
    for cs in chunkstores:
        sid = cs.get("id", "chunkstore-1")
        text = service_texts.get(sid, "")
        parsed = parse_dynamic_log(text, role="chunkstore")
        stale_count += parsed["staleEpochCount"]
        stale_lines.extend(parsed["staleEpochLines"])
        if parsed["chunkStoreCommitP99Ms"] is not None:
            cs_commit_p99s.append(parsed["chunkStoreCommitP99Ms"])
        if parsed["walBytesMax"] is not None:
            wal_bytes_max = parsed["walBytesMax"] if wal_bytes_max is None else max(wal_bytes_max, parsed["walBytesMax"])
        if parsed["walCheckpoints"] is not None:
            wal_checkpoints_total += parsed["walCheckpoints"]
        if parsed["walEscalations"] is not None:
            wal_escalations_total += parsed["walEscalations"]
        shard_status = {
            "id": sid,
            "reporting": bool(text),
            "chunkStoreCommitP99Ms": parsed["chunkStoreCommitP99Ms"],
            "staleEpochCount": parsed["staleEpochCount"],
        }
        if parsed["walBytesMax"] is not None:
            shard_status["walBytesMax"] = parsed["walBytesMax"]
        if parsed["walCheckpoints"] is not None:
            shard_status["walCheckpoints"] = parsed["walCheckpoints"]
        if parsed["walEscalations"] is not None:
            shard_status["walEscalations"] = parsed["walEscalations"]
        chunkstore_statuses.append(shard_status)

    commit_p99 = round(max(cs_commit_p99s), 2) if cs_commit_p99s else None
    sim_commit_p99s = []

    for sim in mesh.get("sims") or []:
        sid = sim["id"]
        sp = parse_dynamic_log(server_texts.get(sid, ""), role="sim")
        chunks = sp["loadedChunks"]
        if chunks is None:
            row = rows_by_id.get(sid) or {}
            chunks = ((row.get("groups") or {}).get("feat5") or {}).get("chunksNow")
            if chunks is None:
                chunks = ((row.get("groups") or {}).get("dyn") or {}).get("loadedChunks")
        if chunks is not None:
            per_sim_chunks[sid] = int(chunks)
        stale_count += sp["staleEpochCount"]
        stale_lines.extend(sp["staleEpochLines"])
        if sp["cutoverMs"]:
            cutovers.extend(sp["cutoverMs"])
        if migrations == 0 and sp["cellMigrations"] > 0:
            migrations += sp["cellMigrations"]
        if sp["chunkStoreCommitP99Ms"] is not None:
            sim_commit_p99s.append(sp["chunkStoreCommitP99Ms"])

    if commit_p99 is None and sim_commit_p99s:
        commit_p99 = round(max(sim_commit_p99s), 2)

    for proxy in mesh.get("proxies") or []:
        pid = proxy["id"]
        pp = parse_dynamic_log(server_texts.get(pid, ""), role="proxy")
        clients = pp["proxyConnectedClients"]
        if clients is None:
            row = rows_by_id.get(pid) or {}
            if row.get("players") is not None:
                clients = int(row["players"])
        if clients is not None:
            per_proxy_clients[pid] = int(clients)
        stale_count += pp["staleEpochCount"]
        stale_lines.extend(pp["staleEpochLines"])

    active_sims = len((mesh.get("sim_pool") or {}).get("active") or [])
    standby_plan = len((mesh.get("sim_pool") or {}).get("standby") or [])
    active_cells = coord_parsed["activeCells"] if coord_parsed["activeCells"] is not None else active_sims
    standby_sims = coord_parsed["standbySims"] if coord_parsed["standbySims"] is not None else standby_plan
    max_chunks_pair = max(per_sim_chunks.items(), key=lambda kv: kv[1]) if per_sim_chunks else (None, 0)

    return {
        "activeCells": active_cells,
        "standbySims": standby_sims,
        "activeSims": active_sims,
        "loadedChunks": {
            "total": sum(per_sim_chunks.values()),
            "perSim": per_sim_chunks,
            "max": max_chunks_pair[1],
            "maxSim": max_chunks_pair[0],
        },
        "chunkStoreCommitP99Ms": commit_p99,
        "staleEpochCount": stale_count,
        "staleEpochLines": stale_lines[:20],
        "walBytesMax": wal_bytes_max,
        "walCheckpointsTotal": wal_checkpoints_total,
        "walEscalationsTotal": wal_escalations_total,
        "cellMigrations": migrations,
        "cutoverMsMax": round(max(cutovers), 2) if cutovers else None,
        "proxyConnectedClients": {
            "total": sum(per_proxy_clients.values()),
            "perProxy": per_proxy_clients,
        },
        "coordinator": {"id": coord_id, "reporting": bool(service_texts.get(coord_id))},
        "chunkstore": {"id": cs_id, "reporting": bool(service_texts.get(cs_id))},
        "chunkstores": chunkstore_statuses,
    }


aggregate_dynamic_telemetry = summarize_dynamic


class Sampler:
    """Reads the whole mesh again and again, each server's log from where the reading before ended, so that no meter
    line between two readings is missed: the feature meter's numbers are of one interval each, and a server that
    dips for ten seconds between two readings is still seen. The first reading has no "before": it takes the end of
    each log and counts its last meter line only."""

    def __init__(self, run, mesh):
        self.run, self.mesh = Path(run), mesh
        self.at, self.known, self.heard = {}, {}, {}
        # The second each server saves the world in (it says so once, as it starts), and who is beside whom: what a
        # slow meter line is put down to besides its own numbers.
        self.slots = {}
        self.near = neighbours(mesh)
        self.last_texts = {}

    def piece(self, server):
        """(the log's text since the last reading, whether this is the first reading of it)"""
        before = self.at.get(server["id"])
        if self.mesh["local"]:
            path = local_folder(self.run, server) / "server.log"
            size = path.stat().st_size if path.exists() else 0
            first = before is None or before > size
            start = max(0, size - 200_000) if first else before
            text = ""
            if size > start:
                with open(path, "rb") as file:
                    file.seek(start)
                    text = file.read(size - start).decode(errors="replace")
            self.at[server["id"]] = size
            if first and path.exists():
                # Said once, as the server started: looked for in the whole log, the first time it is read.
                slot = None
                with open(path, "rb") as file:
                    for raw in file:
                        if b"saves the world" in raw:
                            slot = save_slot(raw.decode(errors="replace")) or slot
                self.slots[server["id"]] = slot
            return text, first
        log = f"{dynamic_remote_dir(server)}/server.log" if is_dynamic(self.mesh) else f"{REMOTE_DIR}/server.log"
        # The size first, then exactly the bytes up to it: what is written meanwhile belongs to the next reading.
        script = (f"s=$(stat -c %s {log} 2>/dev/null || echo 0); a={-1 if before is None else before}; first=0; "
                  f"if [ \"$a\" -lt 0 ] || [ \"$a\" -gt \"$s\" ]; then first=1; a=$((s - 60000)); if [ \"$a\" -lt 0 ]; then a=0; fi; fi; "
                  f"echo \"AT $s $first\"; tail -c +$((a + 1)) {log} 2>/dev/null | head -c $((s - a)) | tail -c 2000000; echo; "
                  # Said once, as the server started: looked for in the whole log, the first time it is read.
                  f"if [ $first = 1 ]; then echo \"SLOT $(grep -a 'saves the world' {log} 2>/dev/null | tail -1)\"; fi; "
                  f"echo LOAD $(cut -d' ' -f1 /proc/loadavg)")
        text = ssh(server, script, timeout=40)
        head, _, rest = text.partition("\n")
        found = re.match(r"AT (\d+) ([01])", head)
        if not found:
            return text, before is None
        self.at[server["id"]] = int(found.group(1))
        if found.group(2) == "1":
            said = re.search(r"^SLOT (.*)$", rest, re.M)
            self.slots[server["id"]] = save_slot(said.group(1)) if said else None
            rest = re.sub(r"^SLOT .*\n?", "", rest, flags=re.M)
        return rest, found.group(2) == "1"

    def rows(self):
        servers = self.mesh["servers"]
        pieces = each(servers, self.piece, "watch", workers=32)
        self.last_texts = {sid: pair[0] for sid, pair in pieces.items()}
        now = time.time()
        rows = []
        for server in servers:
            text, first = pieces.get(server["id"], ("", True))
            if not first and save_slot(text):
                # A server that started again while it was watched says its slot again.
                self.slots[server["id"]] = save_slot(text)
        for server in servers:
            text, first = pieces.get(server["id"], ("", True))
            lines = meter_lines(text)
            if lines:
                self.known[server["id"]], self.heard[server["id"]] = lines[-1], now
            # Between two meter lines a server has nothing new to say: its last line stands, for a while.
            standing = self.known.get(server["id"]) if now - self.heard.get(server["id"], 0) <= SILENT_AFTER else None
            beside = self.near.get(server["id"]) or {}
            around = [beside.get(side) for side, _, _ in SIDES] + list(beside.get("corners", []))
            place = beside.get("place") or (server.get("role") if is_dynamic(self.mesh) else None)
            context = {"place": place, "slot": self.slots.get(server["id"]), "counted": not first,
                       "near": {sid: self.slots[sid] for sid in around if sid and self.slots.get(sid)}}
            rows.append(server_row(server, text, lines[-1:] if first else lines, None if server["id"] not in pieces else standing, context))
        return rows

    def sample(self, with_bots=False):
        """One reading of the whole mesh: when, every server's row, the sums, and the bots' if asked."""
        rows = self.rows()
        out = {"t": utc(), "label": run_record(self.run).get("label", ""), "servers": rows, "summary": summarize(rows), "bots": None}
        if is_dynamic(self.mesh):
            services = [n for n in ([self.mesh.get("coordinator")] + mesh_chunkstores(self.mesh)) if n]
            svc_pieces = each(services, self.piece, "watch:services", workers=max(1, len(services)))
            svc_texts = {sid: pair[0] for sid, pair in svc_pieces.items()}
            out["dynamic"] = summarize_dynamic(self.mesh, rows, svc_texts, self.last_texts)
        if with_bots:
            try:
                out["bots"] = bot_stats(self.run, self.mesh)
            except (OSError, RuntimeError) as e:
                out["bots"] = {"error": str(e)[:200]}
        return out


def read_servers(run, mesh):
    """One row a server, from the end of every server's log."""
    return Sampler(run, mesh).rows()


def sample(run, mesh, with_bots=False):
    """One reading with nothing before it (see Sampler)."""
    return Sampler(run, mesh).sample(with_bots)


def median(values):
    values = sorted(values)
    return values[len(values) // 2] if values else None


def group_totals(rows, name):
    """One group's keys over the servers that report it, in the order first met, each by its kind: a count or a
    tally as its sum and the server with the most; what is there now as its sum; a reading (a percentile, a longest)
    as its median over the servers where it is above 0 and its worst. A per-interval group (the feature meter's) is
    read from the meter lines since the reading before; the others from the last line."""
    per_line = bool(PER_LINE.match(name))

    def values(row):
        return ((row.get("interval") or {}).get("groups") or {}).get(name, {}) if per_line else (row.get("groups") or {}).get(name, {})

    keys = []
    for row in rows:
        for key in values(row):
            if key not in keys:
                keys.append(key)
    out = {}
    for key in keys:
        have = [(values(row)[key], row["id"]) for row in rows if key in values(row)]
        worst = max(have)
        how = kind(name, key)
        if how == "most":
            above = [value for value, _ in have if value > 0]
            out[key] = {"median": median(above) if above else 0, "worst": worst[0], "worstServer": worst[1], "servers": len(have)}
        elif how == "now":
            out[key] = {"now": sum(value for value, _ in have), "worst": worst[0], "worstServer": worst[1], "servers": len(have)}
        else:
            out[key] = {"sum": sum(value for value, _ in have), "worst": worst[0], "worstServer": worst[1], "servers": len(have)}
    return out


def summarize(rows):
    live = [r for r in rows if r["tps"] is not None]
    out = {"servers": len(rows), "reporting": len(live)}
    if not live:
        return out
    tps = sorted(r["tps"] for r in live)
    p95 = sorted(r["p95"] for r in live)
    slowest = min(live, key=lambda r: r["tps"])
    longest = max(live, key=lambda r: r["p95"])
    out.update(players=sum(r["players"] for r in live), tpsMin=tps[0], tpsMinServer=slowest["id"], tpsMedian=tps[len(tps) // 2],
               p95Median=p95[len(p95) // 2], p95Worst=p95[-1], p95WorstServer=longest["id"], under19_5=sum(1 for t in tps if t < 19.5),
               over50=sum(1 for p in p95 if p > 50), signin=sign_ins(live))
    # Every meter line since the reading before, not only the last: the lowest pace and the longest p95 of any.
    between = [r["interval"] for r in live if (r.get("interval") or {}).get("lines")]
    if between:
        out.update(meterLines=max(i["lines"] for i in between), tpsMinAnyLine=min(i["tpsMin"] for i in between), p95WorstAnyLine=max(i["p95Max"] for i in between))
    features, unknown = {}, {}
    for name in sorted({name for r in live for name in r.get("groups") or {}} - {"parts", "sent", "link", "signin"}):
        if PER_LINE.match(name):
            # feat, feat2, feat3 are one list of keys cut in three for the line's length.
            totals = group_totals(live, name)
            features.update(totals)
            if name not in KNOWN_GROUPS:
                unknown[name] = totals
        else:
            out[name] = group_totals(live, name)
    if features:
        out["feat"] = features
    if unknown:
        # A group of the feature meter this version of the tooling has no line for: kept under its own name too.
        out["featUnknown"] = unknown
    # The centre apart from the edges and the corners: a server with four lines against those with three and two.
    by_place = {}
    for place in PLACES:
        some = [r for r in live if r.get("place") == place]
        if some:
            low = min(some, key=lambda r: r["tps"])
            long_ = max(some, key=lambda r: r["p95"])
            by_place[place] = {"servers": [r["id"] for r in some], "players": sum(r["players"] for r in some), "tpsMin": low["tps"], "tpsMinServer": low["id"],
                               "avgMean": round(sum(r["avg"] for r in some) / len(some), 2), "p95Worst": long_["p95"], "p95WorstServer": long_["id"]}
            busy = [r["interval"]["busy"] for r in some if "busy" in (r.get("interval") or {})]
            if len(busy) == len(some):
                by_place[place]["busyMean"] = round(sum(busy) / len(busy), 2)
    if by_place:
        out["places"] = by_place
    # What the lines since the reading before were slow for, where a line or the log says.
    slow = [dict(line, server=r["id"]) for r in live for line in (r.get("interval") or {}).get("slow", [])]
    if slow:
        out["slow"] = slow
    reads = [r["interval"]["editReads"] for r in live if (r.get("interval") or {}).get("editReads")]
    if reads:
        out["editReads"] = {key: sum(one.get(key, 0) for one in reads) for key in sorted({key for one in reads for key in one})}
    ended = {r["id"]: r["interval"]["ended"] for r in rows if (r.get("interval") or {}).get("ended")}
    if ended:
        out["ended"] = ended
    return out


def bot_stats(run, mesh):
    """Every load client's `stats` added up (a key that ends _max: the most), and how many answered."""
    gens = generators(run, mesh)

    def ask(gen):
        return control(gen["ssh"], gen["port"], ["stats"])[0]

    replies = each(gens, ask, "bots", workers=max(1, len(gens)))
    totals = sum_stats(replies.values())
    totals["generators"] = len(replies)
    return totals


def sum_stats(replies):
    """key=number of every reply added up, whatever the keys are (a new counter needs no change here); _max keys keep the most."""
    totals = {}
    for reply in replies:
        for key, value in re.findall(r"(\w+)=(-?\d+(?:\.\d+)?)(?![\w.])", reply):
            value = number(value)
            totals[key] = max(totals.get(key, 0), value) if key.endswith("_max") else totals.get(key, 0) + value
    return totals


def append_jsonl(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as file:
        file.write(json.dumps(value, separators=(",", ":")) + "\n")


def totals_line(totals):
    """A group's sums on one line: counts as key=sum, what is there now the same, readings as key median/worst."""
    counts = " ".join(f"{key}={show(value.get('sum', value.get('now')))}" for key, value in totals.items() if "sum" in value or "now" in value)
    readings = "; ".join(f"{key} median {show(value['median'])} worst {show(value['worst'])} ({value['worstServer']})" for key, value in totals.items() if "median" in value)
    return counts + ("; " + readings if readings else "")


def features_line(totals, most=16):
    """The feature meter's keys that moved, the largest first: counts as key=sum(server with the most:its share),
    times as key=ms, a longest as key=most(server). No more than `most` of them."""
    moved = [(key, value) for key, value in totals.items() if value.get("sum") or value.get("now") or value.get("worst")]
    moved.sort(key=lambda item: -(item[1].get("sum") or item[1].get("now") or item[1].get("worst") or 0))
    parts = []
    for key, value in moved[:most]:
        if "median" in value:
            parts.append(f"{key}={show(value['worst'])}({value['worstServer']})")
        elif "now" in value:
            parts.append(f"{key}={show(value['now'])}")
        elif key.endswith("Us"):
            parts.append(f"{key}={show(round(value['sum'] / 1000, 1))}ms({value['worstServer']}:{show(round(value['worst'] / 1000, 1))})")
        else:
            parts.append(f"{key}={show(value['sum'])}({value['worstServer']}:{show(value['worst'])})")
    return " ".join(parts) + (f" ... and {len(moved) - most} more (--json, --out)" if len(moved) > most else "")


def held_line(totals):
    """The feature meter's eleventh group on one line, from a summary's feat totals: the rows reads left alone after an
    own edit and after a heard one, the heard edits noted, and how many edits of each kind the fullest server
    remembers now against the most it may (HELD_CAP). "" when no server reports the group (a jar from before
    2026-12-06)."""
    if "editHeardKeptNow" not in totals and "editReplacedKeptNow" not in totals:
        return ""

    def count(key):
        return show((totals.get(key) or {}).get("sum", 0))

    def kept(key):
        one = totals.get(key) or {}
        worst = one.get("worst", 0)
        return f"{show(one.get('now', 0))} (most on one server {show(worst)} of {HELD_CAP:,}, {100 * worst / HELD_CAP:.1f}%{', ' + one['worstServer'] if worst else ''})"

    return (f"rows a read left alone after an edit (feat11), in the meter lines since the reading before: after an own edit {count('editReplacedLeft')}, "
            f"after a heard one {count('editHeardLeft')}; heard edits noted {count('editHeardNoted')}; remembered now: own {kept('editReplacedKeptNow')}, "
            f"heard {kept('editHeardKeptNow')}")


def unsaved_line(totals):
    """The feature meter's twelfth group on one line, from a summary's feat totals: the gate of a record that cannot
    be saved (cks-minecraft-mod PR 122). What was stopped, what came back, the swaps not made and the records
    encoded, which all read 0 while every record is saved and no player carries much; then what the asking cost.
    "" when no server reports the group (a jar from before 2026-12-07)."""
    if "unsavedGates" not in totals:
        return ""

    def count(key):
        return (totals.get(key) or {}).get("sum", 0)

    def asked(times, micros):
        return show(count(times), True) + (f" at {count(micros) / count(times):.0f} millionths of a second each" if count(times) else "")

    stops = totals.get("unsavedStops") or {}
    return (f"a record that cannot be saved (feat12), in the meter lines since the reading before: things stopped {show(count('unsavedStops'), True)}"
            + (f" (most on {stops['worstServer']}: {show(stops['worst'], True)})" if stops.get("worst") else "")
            + f", items that came back out of containers {show(count('unsavedCameBack'), True)}, swaps not made {show(count('unsavedSwaps'), True)}, "
            f"records encoded to learn whether they fit {asked('unsavedMeasures', 'unsavedMeasureUs')} (these four read 0 while every record is saved and no "
            f"player carries much); packets that can take or give asked {asked('unsavedGates', 'unsavedGateUs')}, pick-ups asked about "
            f"{asked('unsavedTakeAsks', 'unsavedTakeAskUs')}, stacks weighed {show(count('unsavedWeighings'), True)}")


def unknown_lines(unknown):
    """A line for each feature-meter group this version of the tooling has no line for ({name: its keys' totals}):
    every key as the meter wrote it, added up over the servers that wrote it, also those that read 0."""
    return [f"{name}[...]: a group this version of the tooling does not know (read the mod's docs/mesh-feature-meter.md for it); its keys as the meter "
            f"wrote them, added up over the servers that write it: {totals_line(totals) or 'no key'}" for name, totals in sorted(unknown.items())]


def print_watch(one, args):
    rows, summary = one["servers"], one["summary"]
    live = [r for r in rows if r["tps"] is not None]
    if args.every:
        print(one["t"])
    print(f"{'id':8} {'tps':>5} {'avg':>6} {'p95':>6} {'max':>7} {'plyrs':>5} {'links':>5} {'heap':>5} {'load':>5} {'late':>4}  parts")
    shown = rows if args.all else sorted(live, key=lambda r: (r["tps"], -r["p95"]))[:args.worst]
    for r in shown:
        if r["tps"] is None:
            print(f"{r['id']:8}   no meter line")
            continue
        print(f"{r['id']:8} {r['tps']:5.1f} {r['avg']:6.1f} {r['p95']:6.1f} {r['max']:7.1f} {r['players']:5d} {r['links']:5d} {r['heap']:5d} {r['load']:>5} "
              f"{r['behind']:4d}  {r['parts']} | {r['sent']} | {r['link']}")
    if live:
        print(f"-- {len(live)} of {len(rows)} servers reporting; players {summary['players']}; tps min {summary['tpsMin']:.1f} median {summary['tpsMedian']:.1f}; "
              f"mspt p95 median {summary['p95Median']:.1f} worst {summary['p95Worst']:.1f}; servers under 19.5 tps: {summary['under19_5']}; "
              f"over 50 ms p95: {summary['over50']}")
        if summary.get("meterLines", 0) > 1:
            print(f"-- in every meter line since the reading before (up to {summary['meterLines']} a server): tps min {summary['tpsMinAnyLine']:.1f}; "
                  f"mspt p95 worst {summary['p95WorstAnyLine']:.1f}")
        if summary["signin"]:
            print("-- sign-ins since the servers started: " + summary["signin"])
        if summary.get("fleet"):
            print("-- fleet sessions since the servers started: " + totals_line(summary["fleet"]))
        if summary.get("feat"):
            print(f"-- features, in the last {summary.get('meterLines', 1)} meter line(s) a server, sum(server with the most): " + (features_line(summary["feat"]) or "all 0"))
        held = held_line(summary.get("feat") or {})
        if held:
            print("-- " + held)
        unsaved = unsaved_line(summary.get("feat") or {})
        if unsaved:
            print("-- " + unsaved)
        for line in unknown_lines(summary.get("featUnknown") or {}):
            print("-- " + line)
        for name in sorted(set(summary) - {"fleet", "feat", "featUnknown", "places", "editReads", "ended"}):
            if isinstance(summary[name], dict):
                print(f"-- {name}[...] since the servers started: " + totals_line(summary[name]))
        if len(summary.get("places", {})) > 1:
            print("-- by place: " + " | ".join(
                f"{place} ({', '.join(one['servers']) if len(one['servers']) == 1 else len(one['servers'])}): tps min {one['tpsMin']:.1f}"
                f"{' (' + one['tpsMinServer'] + ')' if len(one['servers']) > 1 else ''}, tick mean {one['avgMean']:.1f}"
                + (f", busy {one['busyMean']:.1f}" if "busyMean" in one else "") + f", p95 worst {one['p95Worst']:.1f}, players {one['players']}"
                for place, one in summary["places"].items()))
        for line in summary.get("slow", [])[:12]:
            print(f"-- under {SLOW_TPS:g}: {line['server']} {line['at'] or ''} {line['tps']:.1f} tps, p95 {line['p95']:.1f}, longest {line['max']:.1f} ms: {line['why']}")
        if summary.get("editReads"):
            reads = summary["editReads"]
            print(f"-- stored-edit reads the logs name since the reading before: {reads['reads']} ({reads['whole']} whole), {show(reads['rows'], True)} rows"
                  + (f", {show(reads['new'], True)} new, {show(reads['putIn'], True)} put in, {show(reads['waiting'], True)} waiting, {show(reads['sent'], True)} sent on" if "new" in reads else ""))
        for sid, ended in (summary.get("ended") or {}).items():
            print(f"-- {sid}: " + ", ".join(f"{words} {count}" for words, count in (("crash lines", ended["crashed"]), ("`Stopping server`", ended["stopping"]),
                                                                              ("started (`Done`)", ended["started"])) if count))
    if one.get("dynamic"):
        dyn = one["dynamic"]
        chunks = dyn["loadedChunks"]
        per_sim = ", ".join(f"{sid}={cnt}" for sid, cnt in sorted(chunks["perSim"].items())) or "none"
        proxies = dyn["proxyConnectedClients"]
        per_proxy = ", ".join(f"{pid}={cnt}" for pid, cnt in sorted(proxies["perProxy"].items())) or "none"
        commit_s = f"{show(dyn['chunkStoreCommitP99Ms'])} ms" if dyn["chunkStoreCommitP99Ms"] is not None else "n/a"
        stale_s = f"{dyn['staleEpochCount']}" + (" [FAILURE: STALE_EPOCH > 0]" if dyn["staleEpochCount"] > 0 else "")
        cs_list = dyn.get("chunkstores") or ([dyn["chunkstore"]] if dyn.get("chunkstore") else [])
        shards_s = f" shards={sum(1 for c in cs_list if c.get('reporting'))}/{len(cs_list)}" if len(cs_list) > 1 else ""
        wal_s = (f" walMax={dyn['walBytesMax']}B walCkpt={dyn.get('walCheckpointsTotal', 0)} walEsc={dyn.get('walEscalationsTotal', 0)}"
                 if dyn.get("walBytesMax") is not None else "")
        print(f"-- dynamic mesh: activeCells={dyn['activeCells']} standbySims={dyn['standbySims']} "
              f"proxyClients={proxies['total']} ({per_proxy}) loadedChunks={chunks['total']} ({per_sim})")
        print(f"-- chunk store: commitP99={commit_s} STALE_EPOCH={stale_s}{shards_s}{wal_s}"
              + (f" cellMigrations={dyn['cellMigrations']}" if dyn["cellMigrations"] else "")
              + (f" cutoverMax={show(dyn['cutoverMsMax'])}ms" if dyn.get("cutoverMsMax") is not None else ""))
    if one["bots"] is not None:
        print("-- bots: " + " ".join(f"{k}={show(v)}" for k, v in one["bots"].items()))
        if told_line(one["bots"]):
            print("-- bots turned away with words: " + told_line(one["bots"]))
        if unsaved_bots_line(one["bots"]):
            print("-- bots told of a record that is not saved: " + unsaved_bots_line(one["bots"]))
        if rejoin_line(one["bots"]):
            print("-- bots that " + rejoin_line(one["bots"]))


def read_versions(command):
    """What a versions command says, cut down to what should not change during a run: on each line the first two
    words, every version-like word and every "since <time>". A service that started again has a new time."""
    result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=600)
    kept = []
    for line in result.stdout.splitlines():
        found = re.findall(r"\bv?\d+\.\d+\.\d+\b", line)
        since = re.findall(r"since [A-Za-z]{3} \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", line)
        if found or since:
            kept.append(" ".join(line.split()[:2] + found + since))
    return {"at": utc(), "exit": result.returncode, "lines": kept, "text": result.stdout[-6000:]}


def same_versions(a, b):
    return bool(a and b) and a["exit"] == 0 and b["exit"] == 0 and a["lines"] == b["lines"]


def cmd_watch(args):
    run = Path(args.run)
    mesh = load(run)
    sampler = Sampler(run, mesh)
    taken, versions, read_at = 0, None, 0.0
    try:
        while True:
            started = time.time()
            one = sampler.sample(with_bots=args.with_bots)
            if args.versions_cmd and (versions is None or started - read_at >= args.versions_every):
                # The platform may be rolled under a run: what it was on is read again as the run goes.
                now = read_versions(args.versions_cmd)
                one["versions"] = {"at": now["at"], "exit": now["exit"], "lines": now["lines"], "changed": versions is not None and not same_versions(versions, now)}
                if one["versions"]["changed"]:
                    print(f"watch: the platform's versions changed between {versions['at']} and {now['at']}", file=sys.stderr)
                versions, read_at = now, started
            if args.out:
                # One line a sample, added to the file: a run's record is this file, not what scrolled past.
                append_jsonl(args.out, one)
            if args.json:
                print(json.dumps(one["servers"]), flush=True)
            else:
                print_watch(one, args)
                sys.stdout.flush()
            taken += 1
            if not args.every or (args.samples and taken >= args.samples):
                return
            time.sleep(max(0.0, args.every - (time.time() - started)))
    except KeyboardInterrupt:
        print(f"watch: stopped after {taken} sample(s)", file=sys.stderr)


API_INSTANCE = re.compile(r"^api-instance (\S+) (\S+)", re.M)


def api_instances(text):
    """{name: status} of the tier's API instances, from what a versions command prints: one line an instance,
    `api-instance <name> <status> ...` (every instance the tier has, whatever it is doing: one that is made and
    taken back while a load runs gives players an address that then goes away, 2026-12-01)."""
    return dict(API_INSTANCE.findall(text or ""))


API_INSTANCE_VERSION = re.compile(r"^api-instance (\S+) (\S+).*?\bv?(\d+)\.(\d+)\.(\d+)\b", re.M)


def api_versions(text):
    """{name: (status, (major, minor, patch) or None)} of the tier's API instances, from the same lines `api_instances`
    reads: `api-instance <name> <status> ... v<version>`. None where a line names no version."""
    out = {name: (status, None) for name, status in API_INSTANCE.findall(text or "")}
    for name, status, major, minor, patch in API_INSTANCE_VERSION.findall(text or ""):
        out[name] = (status, (int(major), int(minor), int(patch)))
    return out


# ----- what a server's log says of the two stored-edit switches (the mod's CkServer, ServerReads, EditLog, ServerEditLoader) -----

# The most edits of a kind a server remembers for the row a read leaves alone after an edit (the mod's
# ReplacedEdits.LIMIT): what editReplacedKeptNow and editHeardKeptNow are read against.
HELD_CAP = 65_536
# A server's log begins anew with this line at every start.
STARTING = "Loading Minecraft"
# What a server says, by a name for it: the mark is on; CK does not answer the mark (an API before v2.97.0); the
# server reads as itself; the switch is on and does nothing (no fleet session); CK refused its read as itself; CK
# takes it again; a server whose ground the map bounds read it as it started.
SWITCH_SAID = (("mark", "reads of stored edits ask from"), ("markUnanswered", "does not say how far a read of stored edits is complete here"),
               ("reads", "reads stored block edits as itself"), ("readsNoFleet", "editServerReads is on and does nothing without a fleet session"),
               ("readsRefused", "does not let this server read them as itself here"), ("readsAgain", "lets this server read them as itself now"),
               ("startRead", "reads its own ground as it starts, as itself"))
REFUSED_CODE = re.compile(r"as itself here \((\w+);")
START_AREAS = re.compile(r"as it starts, as itself: (\d+) areas")


def since_start(text):
    """A server's log from its last start on (the whole of it when it names none)."""
    text = text or ""
    at = text.rfind(STARTING)
    return text if at < 0 else text[at:]


def switch_said(text):
    """What a piece of a server's log says of the stored-edit switches: how many lines of each kind (SWITCH_SAID's
    names), the areas it read as it started, and CK's codes for a read it refused the server."""
    out = {name: 0 for name, _ in SWITCH_SAID}
    out.update(startAreas=0, refusedCodes={})
    for line in (text or "").splitlines():
        for name, words in SWITCH_SAID:
            if words not in line:
                continue
            out[name] += 1
            if name == "startRead":
                found = START_AREAS.search(line)
                out["startAreas"] += int(found.group(1)) if found else 0
            elif name == "readsRefused":
                found = REFUSED_CODE.search(line)
                code = found.group(1) if found else "?"
                out["refusedCodes"][code] = out["refusedCodes"].get(code, 0) + 1
    return out


# Switches of the mod a mesh may set beside the stored-edit ones, by their path in the server's config: the JVM
# property that wins over the file (after crowdedkingdoms.server.), and what a server's log says of it as it starts,
# as (the value the line means, the line's words), where the jar says anything. Read back from the config each
# server wrote as it started: the mod writes its config again with every key its jar knows, so a key that is not
# there is one that jar does not have.
CONFIG_SWITCHES = (("cluster.refuseTooBigTakes", "refuseTooBigTakes", None),
                   ("signIn.early", "signInEarly", (False, "signIn.early is off")),
                   ("signIn.lineMessage", "signInLineMessage", None),
                   ("signIn.queueTicket", "signInQueueTicket", (True, "(signIn.queueTicket)")))
# The words of a server's log that `switches` reads, for a far server's grep.
SWITCH_WORDS = tuple(words for _, words in SWITCH_SAID) + tuple(said[1] for _, _, said in CONFIG_SWITCHES if said) + ("identities from",)
CONFIG_BEGINS = "CONFIG-AS-THE-SERVER-WROTE-IT"


def config_said(text):
    """A server's config as it wrote it back at its start, by path ({"cluster.refuseTooBigTakes": True, ...}), with
    "written": whether the server has written it (the mod's file names every environment; a payload's does not).
    None when the text is not the file."""
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    out = {path: inner for path, inner in flat({key: inner for key, inner in value.items() if key != "environments"}).items() if not isinstance(inner, (dict, list))}
    out["written"] = isinstance(value.get("environments"), dict)
    return out


def flag_overrides(flags):
    """{path: on or off} of the config switches a run's JVM flags set: such a property wins over the file."""
    out = {}
    for path, name, _ in CONFIG_SWITCHES:
        for flag in flags or []:
            found = re.fullmatch(rf"-Dcrowdedkingdoms\.server\.{name}=(\w+)", flag.strip())
            if found:
                out[path] = found.group(1).lower() == "true"
    return out


def on_off(value):
    return "on" if value is True else "off" if value is False else json.dumps(value)


def config_findings(asked, configs, logs, flags=None, environment="dev"):
    """What the config every server wrote as it started says of the mod's other switches, against what the payload
    asked (`asked`: {path: value}, run.json's config; `configs`: {id: config_said(...) or None}; `logs`: {id: a
    server's log since its start, or None}). (lines to print, problems): a problem is a server that does not run a
    key as asked, a mesh whose servers do not agree, a log that says another thing than the config, or a server
    that runs another environment than the payload wrote, which is one that could not read its config."""
    lines, problems = [], []
    read = {sid: one for sid, one in configs.items() if one is not None and one["written"]}
    for sid in sorted(set(configs) - set(read)):
        problems.append(f"{sid}: " + ("its config was not read" if configs[sid] is None else "has not written its config back: not started since the payload was laid"))
    if not read:
        return lines, problems
    elsewhere = sorted(f"{sid} ({one.get('environment')})" for sid, one in read.items() if one.get("environment") != environment)
    lines.append(f"environment: {len(read) - len(elsewhere)} of {len(read)} servers run `{environment}`, as the payload wrote")
    for one in elsewhere:
        problems.append(f"{one}: runs another environment than the payload wrote: it could not read its config and started on the mod's defaults, or its config is another payload's")
    overrides = flag_overrides(flags)
    watched = {path: (name, said) for path, name, said in CONFIG_SWITCHES}
    for path in list(watched) + sorted(set(asked) - set(watched)):
        name, said = watched.get(path, (None, None))
        runs = {sid: overrides[path] if path in overrides else one.get(path) for sid, one in read.items()}
        by_value = {}
        for sid, value in runs.items():
            by_value.setdefault(json.dumps(value), []).append(sid)
        missing = by_value.pop("null", [])
        words = "; ".join(f"{on_off(json.loads(value))} on {len(sids)}" for value, sids in sorted(by_value.items(), key=lambda item: -len(item[1])))
        how = "asked " + on_off(asked[path]) if path in asked else "not asked (the jar's own default)"
        lines.append(f"{path} {how}: of {len(read)} servers, {words or 'none says it'}"
                     + (f"; {len(missing)} have no such key (a jar without the switch)" if missing else "")
                     + (f"; -Dcrowdedkingdoms.server.{name}={str(overrides[path]).lower()} in the payload's flags wins over the file" if path in overrides else "")
                     + ("" if said or path not in watched else "; a server's log says nothing of it, so this is its config alone"))
        if path in asked:
            for sid in sorted(runs):
                if runs[sid] is None:
                    problems.append(f"{sid}: has no {path} in the config it wrote (a jar without the switch): it ignores what the payload asked")
                elif runs[sid] != asked[path]:
                    problems.append(f"{sid}: runs {path} {on_off(runs[sid])}, and the payload asked {on_off(asked[path])}"
                                    + (" (a JVM flag of the payload wins over its file)" if path in overrides else ""))
        elif len(by_value) + bool(missing) > 1:
            problems.append(f"the servers do not agree on {path}, which the payload did not ask: "
                            + "; ".join(f"{on_off(json.loads(value))} on {', '.join(sorted(sids)[:8])}" for value, sids in sorted(by_value.items()))
                            + (f"; no such key on {', '.join(sorted(missing)[:8])}" if missing else ""))
        if said:
            means, phrase = said
            for sid in sorted(runs):
                if runs[sid] is None or logs.get(sid) is None:
                    continue
                logged = means if phrase in logs[sid] else not means
                if logged != runs[sid]:
                    problems.append(f"{sid}: its log says {path} is {on_off(logged)} and its config says {on_off(runs[sid])}")
    return lines, problems


# The mod's line as a server takes part in the shared world: the app, the API's origin and where its players'
# identities come from. On the in-memory CK the origin named is the config's own and nothing is sent to it.
ORIGIN_SAID = re.compile(r"Crowded Kingdoms server: app \S* at (\S+), identities from ([^\n]*)")
IN_MEMORY_IDENTITY = "the in-memory test identity"


def origin_findings(record, logs):
    """What every server's log says, since its start, of the API it talks to, against the payload (`record`:
    run.json; `logs`: {id: its log since its start, or None}). (lines to print, problems): a problem is a server
    whose log names the API of another tier or an address that cannot be placed, on a payload for live CK; a server
    of a payload for the in-memory CK that says its identities are from anywhere else; and, on a payload whose
    origin run.json names, a server whose log names another host or none."""
    lines, problems = [], []
    said = {}
    for sid, text in logs.items():
        found = ORIGIN_SAID.findall(text or "")
        said[sid] = (found[-1][0].rstrip(","), found[-1][1].strip()) if found else None
    named = {sid: one for sid, one in said.items() if one}
    if not named and not record.get("origin"):
        return lines, problems
    if record.get("fake"):
        memory = sorted(sid for sid, (_, identities) in named.items() if identities.startswith(IN_MEMORY_IDENTITY))
        lines.append(f"API origin: the payload is for the in-memory CK, which is on no tier: {len(memory)} of {len(logs)} servers say their identities are the "
                     "in-memory CK's (the address their logs name is their config's own, and nothing is sent to it)")
        for sid in sorted(set(named) - set(memory)):
            problems.append(f"{sid}: the payload is for the in-memory CK, and its log says its identities are from {named[sid][1][:60]} at "
                            f"{origin_host(named[sid][0]) or 'an address that cannot be read'}")
        return lines, problems
    asked = (record.get("origin") or {}).get("host")
    hosts = {}
    for sid, (origin, identities) in named.items():
        host = origin_host(origin)
        hosts.setdefault(host, []).append(sid)
        tier = TIER_HOSTS.get(host)
        if identities.startswith(IN_MEMORY_IDENTITY):
            problems.append(f"{sid}: says its identities are the in-memory CK's, and the payload is for live CK")
        elif host is None:
            problems.append(f"{sid}: its log names the API at an address that cannot be read")
        elif asked and host != asked:
            problems.append(f"{sid}: its log names the API at {host}" + (f", {tier}'s" if tier else "") + f", and the payload was built for {asked}")
        elif not asked and tier != PAYLOAD_TIER:
            problems.append(f"{sid}: its log names the API at {host}, " + (f"which is {tier}'s" if tier else "which cannot be placed on a tier")
                            + f": this tooling builds a mesh for {PAYLOAD_TIER} only")
    lines.append("API origin, as the servers' logs name it: "
                 + "; ".join(f"{host or 'unreadable'} ({TIER_HOSTS.get(host) or 'no tier known'}) on {len(sids)}" for host, sids in sorted(hosts.items(), key=lambda item: -len(item[1])))
                 + f", of {len(logs)} servers" + (f"; the payload was built for {asked}" if asked else ""))
    if asked:
        for sid in sorted(sid for sid, one in said.items() if one is None and logs.get(sid) is not None):
            problems.append(f"{sid}: its log does not name the API it talks to: it has not taken part in the shared world since its start")
    return lines, problems


def switch_findings(blocks, said):
    """What the servers' logs say against what the payload asked (`blocks` of run.json; `said`: {id: switch_said(...)
    or None for a server whose log was not read}). (lines to print, problems): a problem is a server on which a switch
    that was asked does nothing, or one that says a switch is on that was not asked."""
    lines, problems = [], []
    read = {sid: one for sid, one in said.items() if one is not None}
    for sid in sorted(sid for sid, one in said.items() if one is None):
        problems.append(f"{sid}: its log was not read")
    asked = bool(blocks.get("editCompleteThrough"))
    on = sorted(sid for sid, one in read.items() if one["mark"])
    unanswered = sorted(sid for sid, one in read.items() if one["markUnanswered"])
    lines.append(f"blocks.editCompleteThrough {'asked' if asked else 'not asked'}: {len(on)} of {len(read)} servers say they read stored edits from CK's mark"
                 + (f"; CK does not answer the mark on {len(unanswered)}" if unanswered else ""))
    for sid in sorted(read):
        if asked and sid not in on:
            problems.append(f"{sid}: says nothing of blocks.editCompleteThrough (a jar without the switch, or a config of another payload): it reads by its own rule")
        elif not asked and sid in on:
            problems.append(f"{sid}: says it reads from CK's mark, which this payload did not ask for")
        if sid in unanswered:
            problems.append(f"{sid}: CK does not answer the mark here (an Application API before v2.97.0): it reads by its own rule")
    asked = bool(blocks.get("editServerReads"))
    on = sorted(sid for sid, one in read.items() if one["reads"])
    started = [one for one in read.values() if one["startRead"]]
    refused = sorted(sid for sid, one in read.items() if one["readsRefused"])
    lines.append(f"blocks.editServerReads {'asked' if asked else 'not asked'}: {len(on)} of {len(read)} servers say they read stored edits as themselves; "
                 f"{len(started)} read their own ground as they started ({sum(one['startAreas'] for one in started)} areas; a server whose ground has no "
                 f"bound, as the default server's, reads none then); CK refused the read on {len(refused)}")
    for sid in sorted(read):
        one = read[sid]
        if one["readsNoFleet"]:
            problems.append(f"{sid}: blocks.editServerReads is on and does nothing: it has no fleet session, and reads with its players' tokens")
        elif asked and sid not in on:
            problems.append(f"{sid}: says nothing of blocks.editServerReads (a jar without the switch, or a config of another payload): it reads with its players' tokens")
        elif not asked and sid in on:
            problems.append(f"{sid}: says it reads as itself, which this payload did not ask for")
        if one["readsRefused"]:
            codes = ", ".join(f"{code} {count}" for code, count in sorted(one["refusedCodes"].items()))
            if one["readsRefused"] > one["readsAgain"]:
                problems.append(f"{sid}: CK refused its read as itself ({codes}; an Application API before v2.101.0, or a token without fleet:session or "
                                f"without this app): it reads with its players' tokens, and asks as itself again every 30 minutes")
            else:
                lines.append(f"{sid}: CK refused its read as itself ({codes}) and has taken it again since")
    return lines, problems


def cmd_switches(args):
    """What every server says, since its last start, of the switches the payload asked for. The stored-edit ones
    (run.json's blocks: the mark and a server's own reads) from its log; the others (run.json's config:
    cluster.refuseTooBigTakes, signIn.*, any key --config-json laid over) from the config it wrote back as it
    started, and from its log where the jar says anything. A switch that was asked and does nothing on a server (a
    jar or config without it, no fleet session, an API that does not take it), servers that do not agree, a server
    on another environment than the payload wrote, and a server whose log names the API of another tier than the
    payload was built for are named, and the exit is 1."""
    run = Path(args.run)
    mesh = load(run)
    record = run_record(run)
    blocks = record.get("blocks") or {}
    asked = dict(record.get("config") or {})
    for path, _, _ in CONFIG_SWITCHES:
        # A cluster key laid over with --cluster-json is asked too.
        section, _, key = path.rpartition(".")
        if section == "cluster" and path not in asked and key in (record.get("cluster") or {}):
            asked[path] = record["cluster"][key]
    settings = run / "settings.json"
    flags = json.loads(settings.read_text()).get("flags", []) if settings.exists() else []

    def read(server):
        """(the log since the server's last start, or the lines of it that say a switch; its config as it wrote it)"""
        if mesh["local"]:
            log, config = local_folder(run, server) / "server.log", local_folder(run, server) / "config" / "crowdedkingdoms-server.json"
            return (since_start(log.read_text(errors="replace")) if log.exists() else None, config.read_text(errors="replace") if config.exists() else None)
        log = f"{REMOTE_DIR}/server.log"
        words = " ".join(f"-e '{words}'" for words in SWITCH_WORDS)
        # The config holds no secret (the mod keeps its org token and pepper in the environment file): it is read
        # whole and only the keys named here are kept.
        text = ssh(server, f"n=$(grep -an '{STARTING}' {log} | tail -1 | cut -d: -f1); tail -n +${{n:-1}} {log} | grep -a -F {words} | cut -c1-400 | tail -n 2000; echo READ; "
                           f"echo {CONFIG_BEGINS}; cat {REMOTE_DIR}/config/crowdedkingdoms-server.json 2>/dev/null", timeout=60)
        said, _, config = text.partition(CONFIG_BEGINS)
        return (said if "READ" in said else None, config.strip() or None)

    got = each(mesh["servers"], read, "switches", workers=32)
    logs = {server["id"]: (got.get(server["id"]) or (None, None))[0] for server in mesh["servers"]}
    configs = {server["id"]: config_said((got.get(server["id"]) or (None, None))[1]) for server in mesh["servers"]}
    said = {sid: switch_said(text) if text is not None else None for sid, text in logs.items()}
    lines, problems = switch_findings(blocks, said)
    more, wrong = config_findings(asked, configs, logs, flags, record.get("environment", "dev"))
    lines, problems = lines + more, problems + wrong
    more, wrong = origin_findings(record, logs)
    lines, problems = lines + more, problems + wrong
    for line in lines:
        print("switches: " + line)
    for line in problems[:60]:
        print("switches: NOT AS ASKED: " + line)
    if len(problems) > 60:
        print(f"switches: ... and {len(problems) - 60} more")
    if args.json:
        kept = {path for path, _, _ in CONFIG_SWITCHES} | set(asked) | {"environment", "written"}
        print(json.dumps({"blocks": blocks, "config": asked, "apiOrigin": record.get("origin"), "said": said, "problems": problems,
                          "configs": {sid: one and {path: value for path, value in one.items() if path in kept} for sid, one in configs.items()}}))
    if problems:
        sys.exit(1)
    print("switches: every server says what the payload asked")


def look_lines(now, before):
    """What a look says, as lines, from this reading and the one kept from the first look and the last (`before`:
    {"first": ..., "last": ...}, either missing). A reading is {t, seconds, players: {server: n}, bots: {...},
    api: {name: status} or None, fluids: {...}, longTicks: n}."""
    lines = []
    bots = now.get("bots") or {}
    first, last = before.get("first"), before.get("last")
    if bots and "error" not in bots:
        lines.append(f"players: {show(bots.get('play', 0), True)} in play of {show(bots.get('total', 0), True)} added, {show(bots.get('closed', 0))} closed, "
                     f"{show(bots.get('rejoins', 0))} rejoin(s), {show(bots.get('stuck_now', 0))} stuck now")
        if told_line(bots):
            # Bots a server turned away with words are waiting or were told, and are not among the failed.
            lines.append(told_line(bots))
        if unsaved_bots_line(bots):
            lines.append("a record that is not saved, as the bots were told: " + unsaved_bots_line(bots))
        if rejoin_line(bots):
            lines.append("leaving and joining again: bots " + rejoin_line(bots))
    counts = sorted(now["players"].items(), key=lambda item: item[1])
    if counts:
        values = [count for _, count in counts]
        even = sum(values) / len(values)
        far = [f"{sid} {count}" for sid, count in counts if count > 1.5 * even or count < 0.5 * even]
        lines.append(f"spread: {len(values)} game servers, {show(round(even, 1))} a server on average; least {counts[0][1]} ({counts[0][0]}), middle {median(values):g}, "
                     f"most {counts[-1][1]} ({counts[-1][0]}); {len(far)} more than half again over or under the average"
                     + (": " + ", ".join(far[:12]) + (", ..." if len(far) > 12 else "") if far else ""))
    since = last or first
    minutes = (now["seconds"] - since["seconds"]) / 60 if since else None
    if bots and "error" not in bots:
        for role in ROLES:
            sent, ok = bots.get(f"act_{role}_sent"), bots.get(f"act_{role}_ok")
            if sent is None:
                continue
            text = f"{role}: {show(sent, True)} sent, {show(ok, True)} took"
            if since and since.get("bots") and minutes and minutes > 0:
                more = sent - (since["bots"].get(f"act_{role}_sent") or 0)
                text += f"; {show(more, True)} sent in the {minutes:.1f} min since the last look"
                acted = sum(bots.get(f"act_{other}_sent", 0) - (since["bots"].get(f"act_{other}_sent") or 0) for other in ROLES)
                if more == 0 and acted > 0 and minutes >= 1:
                    text += f" (NONE: no {role} bot acted while others did)"
            elif sent == 0 and any(bots.get(f"act_{other}_sent") for other in ROLES):
                text += f" (NONE: no {role} bot has acted while others have)"
            lines.append(text)
        walked = [f"{kind} {show(bots[f'haz_avoided_{kind}'], True)}" for kind in ("drop", "rise", "water", "lava") if bots.get(f"haz_avoided_{kind}")]
        if walked:
            lines.append("the walk kept off: " + ", ".join(walked) + f"; turns with nothing to act on {show(bots.get('act_skipped_no_target', 0), True)}")
    if now.get("api") is not None:
        ready = sorted(name for name, status in now["api"].items() if status == READY)
        text = f"API instances: {len(ready)} ready ({', '.join(ready) or 'none'}), {len(now['api']) - len(ready)} not"
        if first and first.get("api") is not None:
            was = sorted(name for name, status in first["api"].items() if status == READY)
            if was == ready:
                text += f"; the same as at the first look ({first['t']})"
            else:
                come, gone = [name for name in ready if name not in was], [name for name in was if name not in ready]
                text += (f"; CHANGED since the first look ({first['t']}): " + "; ".join(part for part in ("came: " + ", ".join(come) if come else "", "went: " + ", ".join(gone) if gone else "") if part)
                         + ". A player's token names the instance its calls go to")
        lines.append(text)
    fluids = now.get("fluids") or {}
    if fluids:
        lines.append("stored a minute now (each server's last ten seconds, times six): "
                     + ", ".join(f"{key} {show(value * 6, True)}" for key, value in fluids.items()))
    if now.get("longTicks"):
        lines.append(f"ticks of 100 ms or more in the log read: {now['longTicks']}")
    return lines


def cmd_look(args):
    """One look at a mesh under load, short: how many play and how evenly they stand, what each role did since the
    last look (a role that did nothing is said), how many API instances the tier has and whether that changed since
    the first look, what is being stored. The first look of a run folder is kept (`looks.json`); `--first` starts
    again."""
    run = Path(args.run)
    mesh = load(run)
    one = Sampler(run, mesh).sample(with_bots=True)
    grid = {server["id"] for server in grid_servers(mesh)}
    now = {"t": one["t"], "seconds": time.time(), "bots": one["bots"],
           "players": {row["id"]: row["players"] for row in one["servers"] if row["id"] in grid and row["players"] is not None},
           "api": None, "fluids": {}, "longTicks": 0}
    for row in one["servers"]:
        groups = row.get("groups") or {}
        for group, key, name in (("feat", "voxOut", "edits sent to CK"), ("feat9", "fluidSources", "fluid sources"), ("feat9", "fluidConsequences", "what flows made"),
                                 ("feat9", "fluidFlows", "flowing blocks not stored")):
            if key in (groups.get(group) or {}):
                now["fluids"][name] = now["fluids"].get(name, 0) + groups[group][key]
    now["longTicks"] = sum(row.get("longTicks", 0) for row in one["servers"])
    if args.versions_cmd:
        result = subprocess.run(args.versions_cmd, shell=True, capture_output=True, text=True, timeout=600)
        now["api"] = api_instances(result.stdout)
        if not now["api"]:
            print("look: the versions command printed no `api-instance <name> <status>` line: the API's instances are not counted", file=sys.stderr)
            now["api"] = None
    kept_path = run / "looks.json"
    kept = {} if args.first else read_json(kept_path, {})
    lines = look_lines(now, kept)
    print(f"look {now['t']}" + (f" ({args.name})" if args.name else ""))
    for line in lines:
        print("  " + line)
    if args.json:
        print(json.dumps(now))
    kept = {"first": kept.get("first") or now, "last": now}
    kept_path.write_text(json.dumps(kept) + "\n")
    if args.out:
        append_jsonl(args.out, now | {"name": args.name or "", "lines": lines})


def sign_ins(rows):
    """Every server's sign-in counters (the meter's signin[...], since each started) added up: sent, ok, told to wait,
    retried to success, given up, sessions that did not open, the waits CK named and refusals by code. "" on a jar
    that has none."""
    totals, codes, low, high, any_ = {}, {}, None, 0, False
    for row in rows:
        text = row.get("signin") or ""
        if not text:
            continue
        any_ = True
        for key, value in re.findall(r"(\w+)=(\S+)", text):
            if key == "afterMs":
                a, _, b = value.partition("-")
                if int(b) > 0:
                    low = int(a) if low is None else min(low, int(a))
                    high = max(high, int(b))
            elif key == "codes":
                for pair in value.split(","):
                    name, _, count = pair.partition(":")
                    if count:
                        codes[name] = codes.get(name, 0) + int(count)
            else:
                totals[key] = totals.get(key, 0) + int(value)
    if not any_:
        return ""
    by = ",".join(f"{k}:{v}" for k, v in sorted(codes.items())) or "-"
    return " ".join(f"{k}={v}" for k, v in totals.items()) + f" afterMs={low or 0}-{high} codes={by}"


def tell_steps(run, mesh, server, text):
    """Adds lines to a server's step file, which it reads as it grows."""
    if mesh["local"]:
        with open(local_folder(run, server) / "steps.txt", "a") as file:
            file.write(text)
        return "ok"
    return ssh(server, f"cat >> {REMOTE_DIR}/steps.txt", input=text)


def cmd_say(args):
    run = Path(args.run)
    mesh = load(run)
    only = set(args.only.split(",")) if args.only else None
    servers = [s for s in mesh["servers"] if only is None or s["id"] in only]
    line = "console " + args.command if not args.raw else args.command

    done = each(servers, lambda server: tell_steps(run, mesh, server, line + "\n"), "say")
    print(f"say: {len(done)} of {len(servers)} servers took: {line}")


def cmd_pregen(args):
    """Has every server make its own chunks and those within sight of them now, before anyone plays.

    A chunk made for the first time sets off block updates, scheduled ticks and edits across a line (the game's own
    finishing of new terrain), which keep the two servers there in step and waiting for each other. Made ahead, a line
    is quiet when the players come. --remove lets the chunks go again once they are made (they load from disk after).
    """
    run = Path(args.run)
    mesh = load(run)
    servers = mesh["servers"]

    def strips(cx0, cz0, cx1, cz1):
        """forceload commands for the chunks cx0..cx1 by cz0..cz1: the game forces at most 256 chunks a command."""
        out = []
        columns = max(1, min(cx1 - cx0 + 1, 256))
        for x in range(cx0, cx1 + 1, columns):
            wide = min(x + columns - 1, cx1) - x + 1
            rows = max(1, 256 // wide)
            for z in range(cz0, cz1 + 1, rows):
                out.append(f"console forceload add {x * 16} {z * 16} {min(x + columns - 1, cx1) * 16 + 15} {min(z + rows - 1, cz1) * 16 + 15}")
        return out

    def lines(server):
        if args.remove:
            return ["console forceload remove all"]
        if not server.get("default"):
            return strips(server["minChunkX"] - args.margin, server["minChunkZ"] - args.margin, server["maxChunkX"] + args.margin,
                          server["maxChunkZ"] + args.margin)
        # The default runs what lies around the grid: the ring of it within sight of the grid's edge.
        ring = args.margin + 2
        gx0, gz0 = mesh["originChunkX"], mesh["originChunkZ"]
        gx1, gz1 = gx0 + mesh["cols"] * mesh["cell"] - 1, gz0 + mesh["rows"] * mesh["cell"] - 1
        return (strips(gx0 - ring, gz0 - ring, gx1 + ring, gz0 - 1) + strips(gx0 - ring, gz1 + 1, gx1 + ring, gz1 + ring)
                + strips(gx0 - ring, gz0, gx0 - 1, gz1) + strips(gx1 + 1, gz0, gx1 + ring, gz1))

    done = each(servers, lambda server: tell_steps(run, mesh, server, "\n".join(lines(server)) + "\n"), "pregen")
    print(f"pregen: {len(done)} of {len(servers)} servers told to {'let their chunks go' if args.remove else 'make their chunks'}")


# ----- stages -----

# What `stage --remove` leaves when a stage has no removal steps of its own: the floor.
FLOOR = re.compile(r"^minecraft:(air|cave_air|stone|smooth_stone|dirt|grass_block|cobblestone|bedrock|sandstone|deepslate)$")
# Blocks a bot's action can be aimed at, by the role whose `activity-points` they are. --points adds or replaces.
POINTS = {"redstone": r"^minecraft:(lever|\w+_button)$"}


def mod_folder(name):
    """A folder of the mod's checkout beside this one (or CK_MOD_REPO), wherever this checkout or worktree sits."""
    if os.environ.get("CK_MOD_REPO"):
        return Path(os.environ["CK_MOD_REPO"]) / name
    here = Path(__file__).resolve()
    for up in (3, 4, 5):
        if len(here.parents) > up and (here.parents[up] / "cks-minecraft-mod").is_dir():
            return here.parents[up] / "cks-minecraft-mod" / name
    return here.parents[3] / "cks-minecraft-mod" / name


def line_pairs(mesh):
    """Every two servers with a north-south line between them, west one first, row by row."""
    by = {(s["col"], s["row"]): s for s in grid_servers(mesh)}
    return [(by[(col, row)], by[(col + 1, row)]) for row in range(mesh["rows"]) for col in range(mesh["cols"] - 1)]


def spread_pairs(mesh, count):
    """So many pairs spread over the grid's rows and columns, no server in two of them while there are enough."""
    import math
    pairs = line_pairs(mesh)
    apart = [pair for pair in pairs if pair[0]["col"] % 2 == 0]
    pool = apart if len(apart) >= count else pairs
    if count >= len(pool):
        return pool
    rows = sorted({pair[0]["row"] for pair in pool})
    by_row = {row: [pair for pair in pool if pair[0]["row"] == row] for row in rows}
    width = len(by_row[rows[0]])
    stride = next((s for s in range(max(1, round(width * 0.618)), width + 1) if math.gcd(s, width) == 1), 1)
    chosen = []
    for i in range(10 * len(pool)):
        row = rows[int((i + 0.5) * len(rows) / count)] if count <= len(rows) and i < count else rows[i % len(rows)]
        pair = by_row[row][(i * stride) % width]
        if pair not in chosen:
            chosen.append(pair)
        if len(chosen) == count:
            return chosen
    return (chosen + [pair for pair in pool if pair not in chosen])[:count]


def stage_header(path):
    """What a stage file says of itself in its first comment lines (the mod's tools/mesh-stages): `# box: x1,y1,z1
    x2,y2,z2`, the room it takes at the reference line, and `# points: x,y,z;x,y,z`, the blocks a player's use is
    aimed at (empty when it has none). A key that is not there is None."""
    out = {"box": None, "points": None}
    for line in path.read_text().splitlines():
        if not line.startswith("#"):
            break
        found = re.match(r"#\s*box:\s*(-?\d+),(-?\d+),(-?\d+)\s+(-?\d+),(-?\d+),(-?\d+)\s*$", line)
        if found:
            out["box"] = [int(v) for v in found.groups()]
        found = re.match(r"#\s*points:\s*(.*)$", line)
        if found:
            out["points"] = [spot for spot in found.group(1).strip().split(";") if re.fullmatch(r"-?\d+,-?\d+,-?\d+", spot)]
    return out


def stage_box(lines):
    """The room a stage's steps take, [x1, y1, z1, x2, y2, z2], from the places they name; None when they name none."""
    import scenario
    xs, ys, zs = [], [], []
    for line in lines:
        words = line.split(" ")
        for first, last in scenario.coordinate_groups(words)[0]:
            xs.append(float(words[first]))
            zs.append(float(words[last]))
            if last - first == 2:
                ys.append(float(words[first + 1]))
    if not xs:
        return None
    ys = ys or [70]
    return [int(min(xs)), int(min(ys)), int(min(zs)), int(max(xs)), int(max(ys)), int(max(zs))]


def guard_points(box, level=None):
    """Places eight blocks apart over a stage's floor, at the height it is built at: named to the load client, they
    keep every bot's digging, building and pouring six blocks away, so the stage is not taken apart."""
    x1, y1, z1, x2, y2, z2 = box
    y = (y1 + y2) // 2 if level is None else level
    return [f"{x},{y},{z}" for x in range(min(x1, x2) + 4, max(x1, x2) + 4, 8) for z in range(min(z1, z2) + 4, max(z1, z2) + 4, 8)]


def stage_extent(lines):
    """The least and most z a stage's steps name, or None when they name no place."""
    import scenario
    zs = []
    for line in lines:
        words = line.split(" ")
        zs += [float(words[last]) for _, last in scenario.coordinate_groups(words)[0]]
    return (min(zs), max(zs)) if zs else None


def stage_points(lines, patterns):
    """{role: ["x,y,z", ...]}: where the blocks a role's actions are aimed at stand, from the steps that set them."""
    out = {role: [] for role in patterns}
    for line in lines:
        words = line.split()
        if len(words) < 6 or words[0] != "console" or words[1] not in ("setblock", "fill"):
            continue
        try:
            if words[1] == "setblock":
                corners, block = [int(float(v)) for v in words[2:5]] * 2, words[5]
            else:
                corners, block = [int(float(v)) for v in words[2:8]], words[8]
        except (ValueError, IndexError):
            continue
        block = block.split("[")[0].split("{")[0]
        for role, pattern in patterns.items():
            if not re.search(pattern, block):
                continue
            (x0, x1), (y0, y1), (z0, z1) = (sorted((corners[i], corners[i + 3])) for i in range(3))
            if (x1 - x0 + 1) * (y1 - y0 + 1) * (z1 - z0 + 1) > 256:
                continue
            for x in range(x0, x1 + 1):
                for y in range(y0, y1 + 1):
                    for z in range(z0, z1 + 1):
                        if f"{x},{y},{z}" not in out[role]:
                            out[role].append(f"{x},{y},{z}")
    return {role: spots for role, spots in out.items() if spots}


# The heightmap a stage's ground is read from: the highest block that stops a player or holds a fluid, trees' leaves
# left out (a lake's surface is its ground, a treetop is not).
GROUND_MAP = "motion_blocking_no_leaves"
GROUND_ANSWER = re.compile(r"has the following entity data: \[(-?\d+(?:\.\d+)?)d, (-?\d+(?:\.\d+)?)d, (-?\d+(?:\.\d+)?)d\]")


def ground_spots(room, side, line_at, turned):
    """Nine columns over one side's half of a stage's room, as (x, z): where its ground is asked. `room` is the room
    where the stage is laid, [x1, y1, z1, x2, y2, z2]; `line_at` the pair's line (an x, or a z when turned)."""
    x1, _, z1, x2, _, z2 = room
    (x1, x2), (z1, z2) = sorted((x1, x2)), sorted((z1, z2))
    if turned:
        z1, z2 = (z1, line_at - 1) if side == "west" else (line_at, z2)
    else:
        x1, x2 = (x1, line_at - 1) if side == "west" else (line_at, x2)

    def three(low, high):
        return sorted({low + (high - low) // 6, (low + high) // 2, high - (high - low) // 6})

    return [(x, z) for x in three(x1, x2) for z in three(z1, z2)]


def ground_steps(spots, token):
    """The steps that make a server say how high its ground is at those columns: their chunks loaded, a marker
    summoned on top of each column (`execute positioned over`, the game's own heightmap), every marker's place
    printed (the console's answer goes to the log), the markers taken away. A marker stands one block over the
    highest block: where a player's feet are, and where a stage's air begins."""
    xs, zs = [x for x, _ in spots], [z for _, z in spots]
    return ([f"console forceload add {min(xs)} {min(zs)} {max(xs)} {max(zs)}", "wait 3"]
            + [f'console execute positioned {x}.5 0 {z}.5 positioned over {GROUND_MAP} run summon minecraft:marker ~ ~ ~ {{Tags:["{token}"]}}' for x, z in spots]
            + [f"console execute as @e[type=minecraft:marker,tag={token}] run data get entity @s Pos",
               f"console kill @e[type=minecraft:marker,tag={token}]", f"note ground {token}"])


def ground_heights(text, token):
    """The heights the markers of that token stood at, from a piece of a server's log: the answers that follow the
    step that asked for them, up to the next step."""
    asked = text.find(f"tag={token}] run data get")
    if asked < 0:
        return []
    piece = text[asked:]
    piece = piece[piece.find("\n") + 1:]
    end = piece.find("Server script:")
    return [float(y) for _, y, _ in GROUND_ANSWER.findall(piece if end < 0 else piece[:end])]


def open_sky_step(room, side, line_at, turned, top):
    """The step that clears what stands over one side's half of a stage's room, from the room's own top up to `top`:
    laid at the middle height of sloping ground, a stage has higher ground over part of it, and a bot the server puts
    on the surface there would stand on that roof and not on the stage. None when nothing is higher than the room."""
    x1, y1, z1, x2, y2, z2 = room
    (x1, x2), (z1, z2) = sorted((x1, x2)), sorted((z1, z2))
    if top <= max(y1, y2):
        return None
    if turned:
        z1, z2 = (z1, line_at - 1) if side == "west" else (line_at, z2)
    else:
        x1, x2 = (x1, line_at - 1) if side == "west" else (line_at, x2)
    return f"console fill {x1} {max(y1, y2) + 1} {z1} {x2} {top} {z2} minecraft:air"


def stage_watches(stage, one, steps):
    """What `stage --watch` tells the servers to log, [{name, at, server}]: every place the stage's own steps wait
    on (a clock's lamp on each side of its line, the place the other side's piston pushes its block to), each on
    the server that owns the block, named <stage>.<west>-<east>.<owner> (and .2, .3 when a side has more than
    one). The mod's script step `watch <name> x y z 0` makes that server log each change of the block with the
    tick the cluster counts together (`Redstone watch <name> tick=...`), which the mod's tools/seam-rounds.py
    counts into rounds. `steps` are the pair's own steps, moved to where it is laid."""
    line_at = one["lineZ"] if one["turned"] else one["lineX"]
    seen, out, count = [], [], {}
    for side in ("west", "east"):
        for line in steps[side]:
            words = line.split()
            if words[0] != "?state" or len(words) < 5:
                continue
            try:
                x, y, z = (int(float(v)) for v in words[1:4])
            except ValueError:
                continue
            if (x, y, z) in seen:
                continue
            seen.append((x, y, z))
            owner = one["west"] if (z if one["turned"] else x) < line_at else one["east"]
            count[owner] = count.get(owner, 0) + 1
            name = f"{stage}.{one['west']}-{one['east']}.{owner}" + (f".{count[owner]}" if count[owner] > 1 else "")
            out.append({"name": name, "at": f"{x},{y},{z}", "server": owner})
    return out


def stage_half(entry, server_id, inside=1):
    """The half of a laid stage's room that is in that server's cell, as a bot's box (minX, minZ, maxX, maxZ), kept
    `inside` blocks from the room's edges and from the line: a bot in it stands on the stage's floor, crosses no
    line, and has its side's levers in reach. None when the record has no room for the pair (laid by an older
    tool) or the server is not one of its two."""
    room = entry.get("room")
    if not room or server_id not in (entry["west"], entry["east"]):
        return None
    x1, _, z1, x2, _, z2 = room
    (x1, x2), (z1, z2) = sorted((x1, x2)), sorted((z1, z2))
    west = server_id == entry["west"]
    if entry.get("turned"):
        z1, z2 = (z1, entry["lineZ"] - 1) if west else (entry["lineZ"], z2)
    else:
        x1, x2 = (x1, entry["lineX"] - 1) if west else (entry["lineX"], x2)
    return (x1 + inside, z1 + inside, x2 + 1 - inside, z2 + 1 - inside)


def box_steps(box, side, block):
    """The steps that close one side's half of a stage's room in a box of `block` (glass): the wall along each of its
    two long sides, the wall at its far end and a roof three blocks over the floor it is built on, each on the room's
    own outermost blocks, so the chunks are the stage's and every block is this side's server's; then the air inside
    once more, for whatever ran in before the walls stood. Written for the reference line, like the stage's own
    steps, and moved and turned with them. Nothing a bot pours outside flows in, and no bot walks in."""
    x1, y1, z1, x2, y2, z2 = box
    (x1, x2), (y1, y2), (z1, z2) = sorted((x1, x2)), sorted((y1, y2)), sorted((z1, z2))
    import scenario
    level, line = (y1 + y2) // 2, scenario.REFERENCE_LINE_X
    top = level + 3
    near, far, end = (x1, line - 1, x1) if side == "west" else (line, x2, x2)
    inside = (near + 1, far) if side == "west" else (near, far - 1)
    return [f"console fill {near} {level} {z1} {far} {top} {z1} {block}",
            f"console fill {near} {level} {z2} {far} {top} {z2} {block}",
            f"console fill {end} {level} {z1} {end} {top} {z2} {block}",
            f"console fill {near} {top} {z1} {far} {top} {z2} {block}",
            f"console fill {inside[0]} {level} {z1 + 1} {inside[1]} {top - 1} {z2 - 1} minecraft:air"]


def boxed(lines, box, side, block):
    """A side's steps with its half of the box built once the floor is laid and the room cleared, before anything
    of the stage itself is set."""
    at = 0
    for at, line in enumerate(lines):
        words = line.split()
        ground = (words[:2] == ["console", "fill"] and len(words) > 8 and FLOOR.search(words[8].split("[")[0])) or words[:2] == ["console", "forceload"] \
            or words[0] == "?seam"
        if not ground:
            break
    else:
        at = len(lines)
    return lines[:at] + box_steps(box, side, block) + lines[at:]


def removal_steps(lines):
    """Steps that take back what a stage's steps built, where the step language can say it: every block set or filled
    that is not floor is set to air, last built first, with the stage's chunks loaded meanwhile. What cannot be taken
    back this way (something summoned, a block a machine moved) is returned too."""
    out, left, loads = [], [], []
    for line in lines:
        words = line.split()
        if len(words) < 2 or words[0] != "console":
            continue
        if words[1] == "forceload" and len(words) > 3 and words[2] == "add":
            loads.append(words[3:])
        elif words[1] in ("setblock", "fill"):
            at = 5 if words[1] == "setblock" else 8
            if len(words) > at and not FLOOR.search(words[at].split("[")[0].split("{")[0]):
                step = " ".join(words[:at] + ["minecraft:air"])
                if step not in out:
                    out.append(step)
        elif words[1] in ("summon", "clone"):
            left.append(line)
    out.reverse()
    loads = [area for i, area in enumerate(loads) if area not in loads[:i]]
    return ([f"console forceload add {' '.join(area)}" for area in loads] + out + ["wait 3"]
            + [f"console forceload remove {' '.join(area)}" for area in loads]), left


def cmd_stage(args):
    """Lays a stage (the mod's tools/mesh-stages/<name>.west and .east: script steps, written for the line at block
    x = 2000) across the line between two neighbouring servers: the steps moved to that pair's own line and row, sent
    to both, and no pass or fail waited for. --pairs N lays it on N pairs spread over the grid."""
    import scenario
    run = Path(args.run)
    mesh = load(run)
    stages = Path(args.stages) if args.stages else mod_folder("tools/mesh-stages")
    if args.list:
        names = sorted({path.name[:-5] for path in stages.glob("*.west") if ".remove." not in path.name}
                       & {path.name[:-5] for path in stages.glob("*.east") if ".remove." not in path.name}) if stages.is_dir() else []
        print(f"{stages}: " + (", ".join(names) or "no stages"))
        return
    if not args.stage:
        sys.exit("stage: name one with --stage (see --list)")
    files = {side: stages / f"{args.stage}.{side}" for side in ("west", "east")}
    for path in files.values():
        if not path.exists():
            sys.exit(f"stage: no {path}")
    by_id = {s["id"]: s for s in mesh["servers"]}
    record_path = run / "stages" / f"{args.stage}.json"
    record = read_json(record_path, {"stage": args.stage, "pairs": []})
    # A pair is its two servers and whether the stage is turned: laid across a line that runs east-west, between a
    # server and the one south of it, with the first of the two (the stage's west side) to the north.
    if args.west or args.east:
        if not (args.west and args.east) or args.west not in by_id or args.east not in by_id:
            sys.exit("stage: --west and --east name the two servers of one pair, by id")
        pairs = [(by_id[args.west], by_id[args.east], False)]
    elif args.north or args.south:
        if not (args.north and args.south) or args.north not in by_id or args.south not in by_id:
            sys.exit("stage: --north and --south name the two servers of one pair, by id")
        pairs = [(by_id[args.north], by_id[args.south], True)]
    elif args.around:
        # Every line of one server: the centre of a 3 x 3 has four.
        pairs = []
        for centre in args.around.split(","):
            beside = neighbours(mesh).get(centre)
            if beside is None:
                sys.exit(f"stage: --around names servers of the grid, by id; {centre} is not one")
            pairs += [pair for pair in ((beside["west"], centre, False), (centre, beside["east"], False), (beside["north"], centre, True),
                                        (centre, beside["south"], True)) if pair[0] and pair[1] and pair not in pairs]
        pairs = [(by_id[first], by_id[second], turned) for first, second, turned in pairs]
    elif args.pairs:
        pairs = [(west, east, False) for west, east in spread_pairs(mesh, args.pairs)]
        if len(pairs) < args.pairs:
            print(f"stage: this grid has {len(pairs)} pair(s) with a north-south line", file=sys.stderr)
    elif (args.check or args.watch_only) and record["pairs"]:
        # Every pair the stage is laid on, as the record has them.
        pairs = [(by_id[entry["west"]], by_id[entry["east"]], bool(entry.get("turned"))) for entry in record["pairs"] if entry["west"] in by_id and entry["east"] in by_id]
    else:
        sys.exit("stage: name a pair (--west and --east, or --north and --south), a server whose every line gets it (--around) or how many pairs (--pairs)"
                 + ("; --check or --watch-only alone takes every pair the stage is laid on, and it is laid on none" if args.check or args.watch_only else ""))
    token = time.strftime("s%H%M%S")
    raw = {side: [line for line in scenario.steps_of(files[side], token) if line.split()[0] != "note"] for side in files}
    if args.box:
        # A closed box around the stage (the bots' water and lava ran over open rings on 2026-12-01): each side builds its own half.
        room = stage_header(files["west"])["box"] or stage_box(raw["west"] + raw["east"])
        if room is None:
            sys.exit(f"stage: --box needs the room {args.stage} takes, and its steps name no place")
        raw = {side: boxed(lines, room, side, args.box if ":" in args.box else "minecraft:" + args.box) for side, lines in raw.items()}
    # The stage's own way down: <name>.remove.west and .east, as the mod names them.
    removal = {side: next((path for path in (stages / f"{args.stage}.remove.{side}", stages / f"{args.stage}.{side}-remove") if path.exists()), None)
               for side in files}
    own_removal = all(removal.values())
    header = stage_header(files["west"])
    # Where the stage is, north to south: its box when it says one, else the places its steps name.
    extent = (min(header["box"][2], header["box"][5]), max(header["box"][2], header["box"][5])) if header["box"] else stage_extent(raw["west"] + raw["east"])
    # The blocks a bot's use is aimed at: the stage's own list when it has one, else the levers and buttons its steps set.
    patterns = {} if header["points"] is not None else dict(POINTS)
    for item in args.points or []:
        role, _, pattern = item.partition("=")
        patterns[role] = pattern
    reach = scenario.Reach(run, mesh)
    others = [entry for path in sorted((run / "stages").glob("*.json")) if path != record_path for entry in read_json(path, {}).get("pairs", [])]
    done, word = [], "checked" if args.check else "unstaged" if args.remove else "watched" if args.watch_only else "staged"
    if args.ground and (args.check or args.remove or args.watch_only):
        sys.exit("stage: --ground is for laying: a stage that is laid is checked, watched and removed where its record says it stands")

    def place(west, east, z0, z1, turned=False):
        """How far the stage moves along the pair's line (its z; on a turned pair, what becomes its x): where it
        already is, else the free place nearest the middle of the pair's row (a turned pair's column), in whole
        chunks, clear of the row's own lines and of the other stages laid on the pair."""
        if args.shift_z is not None or extent is None:
            return args.shift_z or 0
        for entry in record["pairs"]:
            if entry["west"] == west["id"] and entry["east"] == east["id"]:
                return entry["dz"]
        along = "x" if turned else "z"
        taken = [entry[along] for entry in others if entry["west"] == west["id"] and entry["east"] == east["id"] and entry.get(along)]
        step = -(-int(extent[1] - extent[0] + 1) // 16) * 16
        middle = round(((z0 + z1 + 1) / 2 - (extent[0] + extent[1] + 1) / 2) / 16) * 16
        edge = 16 if z1 - z0 + 1 >= step + 64 else 0
        for k in range(0, 2 * ((z1 - z0) // step + 2)):
            dz = middle + step * ((k + 1) // 2) * (1 if k % 2 else -1)
            low, high = extent[0] + dz, extent[1] + dz
            if z0 + edge <= low and high <= z1 - edge and not any(low <= other[1] and other[0] <= high for other in taken):
                return dz
        sys.exit(f"stage: no room left for {args.stage} in {west['id']}'s {'column (x' if turned else 'row (z'} {z0} to {z1}): {len(taken)} stage(s) are laid there")

    def plan(west, east, turned=False):
        if turned:
            # `west` is the server north of the line and takes the stage's west side; the line is at a z.
            if west.get("default") or east.get("default") or west["col"] != east["col"] or east["row"] != west["row"] + 1:
                sys.exit(f"stage: {west['id']} and {east['id']} are not neighbours with {west['id']} to the north")
            line_at = (west["maxChunkZ"] + 1) * 16
            z0, z1 = west["minChunkX"] * 16, west["maxChunkX"] * 16 + 15
        else:
            if west.get("default") or east.get("default") or west["row"] != east["row"] or east["col"] != west["col"] + 1:
                sys.exit(f"stage: {west['id']} and {east['id']} are not neighbours with {west['id']} to the west")
            line_at = (west["maxChunkX"] + 1) * 16
            z0, z1 = west["minChunkZ"] * 16, west["maxChunkZ"] * 16 + 15
        # In the stage's own terms: dx is how far its line is from the reference line, dz how far along the line it sits.
        dx = line_at - scenario.REFERENCE_LINE_X
        dz = place(west, east, z0, z1, turned)
        if extent is not None and not (z0 <= extent[0] + dz and extent[1] + dz <= z1):
            sys.exit(f"stage: {args.stage} spans {'x' if turned else 'z'} {extent[0] + dz:g} to {extent[1] + dz:g} there, and {west['id']}'s "
                     f"{'column is x' if turned else 'row is z'} {z0} to {z1}")
        box = header["box"] or stage_box(raw["west"] + raw["east"])
        # How far up or down the stage is laid from the height it is written for: where it already stands, its
        # record says; laid anew with --ground, as far as the ground there is from the stage's own floor.
        laid = next((entry for entry in record["pairs"] if entry["west"] == west["id"] and entry["east"] == east["id"]), None)
        dy, ground = (laid.get("dy", 0), laid.get("ground")) if laid else (0, None)
        if args.ground and not laid and not args.dry_run:
            if box is None:
                sys.exit(f"stage: --ground needs the room {args.stage} takes, and its steps name no place")
            there = [box[2] + dz, box[1], box[0] + dx, box[5] + dz, box[4], box[3] + dx] if turned else [box[0] + dx, box[1], box[2] + dz, box[3] + dx, box[4], box[5] + dz]
            ground = ask_ground(west, east, there, line_at, turned)
            dy = ground["level"] - (box[1] + box[4]) // 2
        unshifted = []
        steps = {side: [scenario.shift(line, dx, dz, unshifted, turned, dy) for line in raw[side]] for side in raw}
        if ground and not laid:
            # Ground higher than the stage's room stands over part of it: cleared, each side its own half, once its own air is filled.
            there = [box[2] + dz, box[1] + dy, box[0] + dx, box[5] + dz, box[4] + dy, box[3] + dx] if turned else [box[0] + dx, box[1] + dy, box[2] + dz, box[3] + dx, box[4] + dy, box[5] + dz]
            for side in steps:
                more = open_sky_step(there, side, line_at, turned, ground["most"] + 1)
                if more:
                    at = next((i for i, line in enumerate(steps[side]) if line.split()[0] == "wait"), len(steps[side]))
                    steps[side].insert(at, more)
        watches = stage_watches(args.stage, {"west": west["id"], "east": east["id"], "turned": turned, "lineX": None if turned else line_at,
                                             "lineZ": line_at if turned else None}, steps)
        points = stage_points(steps["west"] + steps["east"], patterns)
        if header["points"]:
            moved = []
            for spot in header["points"]:
                x, y, z = (int(v) for v in spot.split(","))
                y += dy
                moved.append(f"{z + dz},{y},{x + dx}" if turned else f"{x + dx},{y},{z + dz}")
            points[args.points_role] = moved + [spot for spot in points.get(args.points_role, []) if spot not in moved]
        left = []
        if args.check:
            # The stage's own proof that it runs: the states its steps wait for (a lamp lit, then dark; a block
            # pushed over the line, then pulled back), asked for again, each within --check-seconds.
            steps = {side: [line for line in lines if line.startswith("?state ")] for side, lines in steps.items()}
            steps = {side: ([f"waitlimit {int(args.check_seconds)}"] + lines + ["waitlimit 120"] if lines else []) for side, lines in steps.items()}
        elif args.watch_only:
            steps = {"west": [], "east": []}
        elif args.remove:
            if own_removal:
                steps = {side: [scenario.shift(line, dx, dz, unshifted, turned, dy) for line in scenario.steps_of(removal[side], token) if line.split()[0] != "note"]
                         for side in removal}
            else:
                for side in steps:
                    steps[side], kept = removal_steps(steps[side])
                    left += kept
        if box is not None:
            box = ([box[2] + dz, box[1] + dy, box[0] + dx, box[5] + dz, box[4] + dy, box[3] + dx] if turned
                   else [box[0] + dx, box[1] + dy, box[2] + dz, box[3] + dx, box[4] + dy, box[5] + dz])
        guard = [] if box is None else guard_points(box)
        span = None if extent is None else [int(extent[0] + dz), int(extent[1] + dz)]
        lays = not (args.check or args.remove or args.watch_only)
        return ({"west": west["id"], "east": east["id"], "turned": turned, "lineX": None if turned else line_at, "lineZ": line_at if turned else None, "dx": dx, "dz": dz,
                 "dy": dy, "z": None if turned else span, "x": span if turned else None, "steps": steps, "points": points,
                 "guard": guard, "unshifted": unshifted, "left": left, "watch": watches if (args.watch or args.watch_only) else (laid or {}).get("watch", [])}
                | ({"room": box} if box is not None and lays else {}) | ({"box": args.box} if args.box and lays else {})
                | ({"ground": ground} if ground else {}))

    def ask_ground(west, east, room, line_at, turned):
        """How high the ground is where a stage is to be laid: each server asked for its own half (nine columns),
        and the middle one of all the answers taken, so that a tree's trunk or a hole does not decide it."""
        asked = {}
        for side, server in (("west", west), ("east", east)):
            mark = f"g{token[1:]}.{west['id']}.{east['id']}.{side}"
            asked[side] = (server, mark, reach.log_size(server))
            reach.append(server, "\n".join(ground_steps(ground_spots(room, side, line_at, turned), mark)) + "\n")
        heights = []
        for side, (server, mark, offset) in asked.items():
            if scenario.follow(reach, server, offset, f"note ground {mark}", args.seconds) is None:
                sys.exit(f"stage: {server['id']} did not say how high its ground is in {args.seconds} s ({west['id']}|{east['id']}): is it up?")
            found = ground_heights(reach.log_from(server, offset, 8_000_000).decode(errors="replace"), mark)
            if not found:
                sys.exit(f"stage: {server['id']} played the steps and its log has no height ({west['id']}|{east['id']}): "
                         "does its console know `execute positioned over`?")
            heights += found
        heights.sort()
        return {"level": int(heights[len(heights) // 2]), "least": int(heights[0]), "most": int(heights[-1]), "asked": len(heights)}

    if args.ground and not args.dry_run and len(pairs) > 1:
        # A pair's ground is asked of its two servers and waited for: many pairs at once.
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(pairs))) as pool:
            plans = list(pool.map(lambda pair: plan(*pair), pairs))
    else:
        plans = [plan(west, east, turned) for west, east, turned in pairs]

    for one in plans:
        where = (f"line at z {one['lineZ']}, {one['west']} to the north (turned: moved {one['dx']:+d} across, {one['dz']:+d} along)" if one["turned"]
                 else f"line at x {one['lineX']} (moved {one['dx']:+d} x, {one['dz']:+d} z)")
        level = "" if not one.get("ground") else (f", at the ground's height: {one['dy']:+d} y, its floor at y {one['ground']['level'] - 1} "
                                                  f"(a player stands at {one['ground']['least']} to {one['ground']['most']} there, {one['ground']['asked']} columns asked)")
        print(f"{one['west']}|{one['east']}: {where}{level}, "
              f"{len(one['steps']['west'])} + {len(one['steps']['east'])} steps to {'check' if args.check else 'remove' if args.remove else 'watch' if args.watch_only else 'lay'} {args.stage}")
        for line in one["unshifted"][:5]:
            print(f"  not moved{' or not turned' if one['turned'] else ''} (a place or a block state this does not know how to read): {line}")
        for line in one["left"][:5]:
            print(f"  not taken back (the step language has no undo for it): {line}")
        if args.dry_run:
            for side in ("west", "east"):
                print(f"--- {one[side]} ({side})")
                print("\n".join(one["steps"][side]))

    def lay(one):
        servers = {"west": by_id[one["west"]], "east": by_id[one["east"]]}
        offsets = {side: reach.log_size(server) for side, server in servers.items()}
        watching = (args.watch or args.watch_only) and not (args.check or args.remove)
        for side, server in servers.items():
            # A watched block is told to the server that owns it, after that server's own steps: from then on it
            # logs each change of the block with the tick the cluster counts together.
            watch = [f"watch {w['name']} {w['at'].replace(',', ' ')} 0" for w in one["watch"] if w["server"] == server["id"]] if watching else []
            reach.append(server, "\n".join(one["steps"][side] + watch + [f"note {word} {args.stage} {token}"]) + "\n")
        result = {"laid": None, "failed": []}
        if args.no_wait:
            return result
        for side, server in servers.items():
            seen = scenario.follow(reach, server, offsets[side], f"note {word} {args.stage} {token}", args.seconds)
            result["laid"] = (result["laid"] is not False) and seen is not None
            text = reach.log_from(server, offsets[side], 8_000_000).decode(errors="replace")
            # A server on several of the pairs (the centre of a 3 x 3 is on four) plays every pair's steps one after
            # the other, and this pair's piece of its log holds the others' too: a step that failed is this pair's
            # when the line names one of its own steps, or names no step of any pair.
            own = [step for step in one["steps"][side] if len(step) > 8]
            foreign = [step for other in plans if other is not one for part in ("west", "east") if other[part] == server["id"]
                       for step in other["steps"][part] if len(step) > 8 and step not in own]
            # A check counts only its own waits: the log may still hold another stage's check, played just before.
            result["failed"] += [f"{side}: {line[-200:]}" for line in text.splitlines() if scenario.classify(line)
                                 and (any(step in line for step in own) or not (args.check or any(step in line for step in foreign)))]
        return result

    if args.check:
        # Nothing is laid and the record stands: each pair's stage is asked whether it still runs.
        if not any(one["steps"]["west"] or one["steps"]["east"] for one in plans):
            sys.exit(f"stage: {args.stage} has no `?state` step: nothing says whether it runs")
        if args.dry_run or args.no_wait:
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(16, len(plans)))) as pool:
            results = list(pool.map(lay, plans))
        running = 0
        for one, result in zip(plans, results):
            still = [text for text in result["failed"] if "not met after" in text]
            if result["laid"] and not result["failed"]:
                running += 1
                state = "runs"
            elif still:
                state = f"STANDS STILL ({still[0][-150:]})"
            else:
                state = f"NOT checked: {result['failed'][0] if result['failed'] else 'the servers did not play the steps in ' + str(args.seconds) + ' s'}"
            print(f"{one['west']}|{one['east']} {args.stage}: {state}")
        print(f"stage: {args.stage} runs on {running} of {len(plans)} pair(s)")
        if running < len(plans):
            sys.exit(1)
        return
    if not args.dry_run:
        # A server on several of the pairs plays their steps one after the other, and a ring's two halves must be built
        # together (a half built minutes after the other never starts: seen on 2026-12-01, the centre of a 3 x 3). So
        # the pairs are laid in rounds: a round holds pairs that share no server and is laid at once, and a pair that
        # shares a server with one of a round waits for the next. Four lines of one server are four rounds; the four
        # lines of nine servers that are not neighbours are four rounds too.
        rounds = []
        for one in plans:
            for group in rounds:
                if not any({one["west"], one["east"]} & {other["west"], other["east"]} for other in group):
                    group.append(one)
                    break
            else:
                rounds.append([one])
        if args.no_wait:
            rounds = [plans]
        by_plan = {}
        for group in rounds:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(16, len(group)))) as pool:
                for one, result in zip(group, pool.map(lay, group)):
                    by_plan[id(one)] = result
        results = [by_plan[id(one)] for one in plans]
        for one, result in zip(plans, results):
            one.update(result)
            state = "sent" if result["laid"] is None else ("done" if result["laid"] else f"NOT seen done in {args.seconds} s")
            print(f"{one['west']}|{one['east']}: {state}" + (f"; {len(result['failed'])} step(s) failed or ran out: {result['failed'][0]}" if result["failed"] else ""))
            done.append(one)
        key = lambda entry: (entry["west"], entry["east"])  # noqa: E731
        if args.watch_only:
            # Nothing was laid: the record keeps each pair as it is and gains what is watched.
            told = {key(one): one["watch"] for one in done if one.get("laid") is not False}
            for entry in record["pairs"]:
                if key(entry) in told:
                    entry["watch"] = told[key(entry)]
            record_path.write_text(json.dumps(record, indent=1) + "\n")
            watched = sum(len(watch) for watch in told.values())
            print(f"stage: {watched} block(s) of {len(told)} pair(s) of {args.stage} are watched (`Redstone watch <name> tick=...` in their servers' logs); "
                  "a server that starts again forgets them")
            if len(told) < len(done):
                sys.exit(1)
            return
        kept = [entry for entry in record["pairs"] if key(entry) not in {key(one) for one in done}]
        if not args.remove:
            kept += [{k: v for k, v in one.items() if k != "steps"} | {"at": utc(), "steps": {side: len(lines) for side, lines in one["steps"].items()}}
                     for one in done]
        record["pairs"] = kept
        record["points"] = {}
        for entry in kept:
            for role, spots in entry.get("points", {}).items():
                record["points"].setdefault(role, [])
                record["points"][role] += [spot for spot in spots if spot not in record["points"][role]]
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_text(json.dumps(record, indent=1) + "\n")
    if args.watch and not args.dry_run and not (args.check or args.remove):
        print(f"stage: {sum(len(one['watch']) for one in plans)} block(s) of {len(plans)} pair(s) are watched (`Redstone watch <name> tick=...` in their servers' logs); "
              "a server that starts again forgets them (`stage --watch-only` tells them again)")
    # What a bot's actions can be aimed at, pair by pair, as the load client's control line takes it.
    if not args.remove and not args.watch_only:
        for one in plans:
            for role, spots in one["points"].items():
                print(f"{one['west']}|{one['east']}: activity-points {role} {';'.join(spots)}")
        merged = {}
        for one in plans:
            for role, spots in one["points"].items():
                merged.setdefault(role, [])
                merged[role] += [spot for spot in spots if spot not in merged[role]]
        for role, spots in merged.items():
            print(f"to the bots: python3 {Path(__file__).name} botctl --run {run} 'activity-points {role} {';'.join(spots)}'")
        if not args.dry_run and (merged or any(one["guard"] for one in plans)):
            print(f"for the bots and the ladder: --activity-points-file {record_path} (the points above, and {sum(len(one['guard']) for one in plans)} "
                  f"guard points over the stage's floor that keep the bots' digging, building and pouring six blocks away)")
    bad = [one for one in done if one.get("laid") is False or one.get("failed")]
    if bad:
        sys.exit(1)


# ----- bots -----

def control(host, port, lines, timeout=30):
    """Sends control lines to one load client and returns its reply lines, one for each."""
    replies = []
    with socket.create_connection((host, port), timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(("\n".join(lines) + "\n").encode())
        buffer = b""
        while len(replies) < len(lines):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                replies.append(line.decode(errors="replace"))
    return replies


def generators(run, mesh):
    """Where the load clients run: this machine for a local mesh, else generators.txt (name, address the control is reached by)."""
    if mesh["local"]:
        # One load client, or CK_MC_LOCAL_CLIENTS of them on the control ports that follow (a role kept apart needs two).
        return [{"id": "local" if k == 0 else f"local-{k}", "ssh": "127.0.0.1", "port": CONTROL_PORT + k,
                 "journal": "bots.journal" if k == 0 else f"bots-{CONTROL_PORT + k}.journal"}
                for k in range(max(1, int(os.environ.get("CK_MC_LOCAL_CLIENTS", "1"))))]
    rows = [line.split() for line in (Path(run) / "generators.txt").read_text().splitlines() if line.strip() and not line.startswith("#")]
    out = []
    for row in rows:
        # The last word is the address this machine reaches the client by, with `:port` when the machine runs
        # several clients (hosts --clients): the port is then in the service's and the journal's names too.
        host, _, port = row[-1].partition(":")
        port = int(port) if port else CONTROL_PORT
        own = port != CONTROL_PORT or ":" in row[-1]
        out.append({"id": row[0], "ssh": host, "vm": row[0], "port": port, "unit": f"ck-mc-load-{port}" if own else "ck-mc-load",
                    "journal": f"bots-{port}.journal" if own else "bots.journal"})
    return out


def tell_bots(run, mesh, lines, what="bots"):
    """Sends control lines to every load client; returns what each line was answered, as {line: {reply: generators}}.
    A reply that is not ok is printed with the generator's name: an older load client answers `err unknown` to a
    command it does not have."""
    gens = generators(run, mesh)
    if not lines:
        return {}
    replies = each(gens, lambda gen: control(gen["ssh"], gen["port"], lines), what, workers=max(1, len(gens)))
    out = {line: {} for line in lines}
    for gen in gens:
        got = replies.get(gen["id"])
        if got is None:
            continue
        for i, line in enumerate(lines):
            reply = got[i] if i < len(got) else "no reply"
            out[line].setdefault(reply, []).append(gen["id"])
    for line, by_reply in out.items():
        for reply, names in by_reply.items():
            if not reply.startswith("ok"):
                print(f"{what}: `{line[:80]}` was answered `{reply}` by {len(names)} generator(s) ({', '.join(names[:3])}{', ...' if len(names) > 3 else ''})",
                      file=sys.stderr)
    return out


def refused(answers):
    """The lines of tell_bots' answer that any generator did not take, or that none answered."""
    return [line for line, by_reply in answers.items() if not by_reply or any(not reply.startswith("ok") for reply in by_reply)]


# The load client's roles, in its own order. A role's `activity-points` are what its bots click (redstone) and,
# for every role, places no bot digs, builds or pours within six blocks of: so a stage's whole floor is named too,
# under a role that clicks nothing.
ROLES = ("blocks", "fluids", "redstone", "mobs", "items")
GUARD_ROLE = "blocks"
# The load client takes a control line of 64 KB at most.
LINE_ROOM = 60_000


def activity_lines(activity=None, rate=None, points=None, flow=None):
    """The control lines that set what the bots do besides moving: `activity-points <role> <x,y,z;...>` for each
    role's places, `activity-rate <n per bot per minute>`, `activity-flow <share of pours left to flow>`, and last
    `activity <role=share,...>` or `activity off`."""
    lines = []
    for role, spots in (points or {}).items():
        if spots:
            lines.append(f"activity-points {role} " + ";".join(spots if isinstance(spots[0], str) else [",".join(str(int(v)) for v in spot) for spot in spots]))
    if rate is not None:
        lines.append(f"activity-rate {rate:g}")
    if flow is not None:
        lines.append(f"activity-flow {flow:g}")
    if activity is not None:
        lines.append(f"activity {activity}")
    return lines


def live_bots(run, mesh):
    """{load client: the bots it holds that are not closed (in play, or on their way in)}; None for a client that
    did not answer."""
    gens = generators(run, mesh)
    replies = each(gens, lambda gen: control(gen["ssh"], gen["port"], ["stats"])[0], "bots", workers=max(1, len(gens)))
    out = {}
    for gen in gens:
        totals = sum_stats([replies[gen["id"]]]) if gen["id"] in replies else None
        out[gen["id"]] = None if totals is None else int(totals.get("total", 0) - totals.get("closed", 0))
    return out


def apart_clients(gens, share):
    """The load clients that hold a role kept apart: its share of them, spread evenly over the list (so over the
    machines), one at least."""
    count = max(1, round(share * len(gens)))
    return [gens[int(k * len(gens) / count)]["id"] for k in range(count)]


def activity_shares(activity):
    return {name: float(value) for name, _, value in (item.partition("=") for item in activity.split(","))}


def apart_sets(gens, activity, roles):
    """{role: [load clients]} for the roles kept apart, in the order given: the first takes its share of the load
    clients spread evenly over the list (`apart_clients`), the next its share spread evenly over those left, and so
    on, no client twice and one at least left for the other roles."""
    shares = activity_shares(activity)
    left, out = list(gens), {}
    for role in roles:
        if role not in shares:
            sys.exit(f"activity: {role} is kept apart and is not among the roles ({activity})")
        count = min(max(1, round(shares[role] * len(gens))), len(left) - 1)
        if count < 1:
            sys.exit(f"activity: {len(roles)} role(s) apart need more load clients than there are ({len(gens)})")
        out[role] = [left[int(k * len(left) / count)]["id"] for k in range(count)]
        left = [gen for gen in left if gen["id"] not in out[role]]
    return out


def activity_by_client(gens, activity, rate, flow, points, apart):
    """{load client: its control lines} when a role has a rate, or a place, of its own. The load client has one
    rate for all its bots, so the role is kept apart: its share of the clients (`apart_sets`) give every bot of
    theirs that role alone, at the role's rate, and the other clients share the other roles out among their bots,
    each role's share made larger by as much as the roles apart leave, at the general rate. `apart` is (role,
    rate), or {role: rate} for several; a rate of None is the general rate (a role kept apart for its bots' box)."""
    aparts = dict([apart]) if isinstance(apart, tuple) else dict(apart)
    shares = activity_shares(activity)
    if len(gens) < 2:
        sys.exit(f"activity: a role apart needs two load clients at least, and there is {len(gens)}")
    own = apart_sets(gens, activity, list(aparts))
    role_of = {client: role for role, clients in own.items() for client in clients}
    # Among the other clients' bots each other role keeps its share of the bots that are not the roles' apart.
    rest = max(1e-9, 1 - sum(shares[role] for role in aparts))
    others = ",".join(f"{name}={min(1.0, value / rest):.4g}" for name, value in shares.items() if name not in aparts)
    return {gen["id"]: (activity_lines(f"{role_of[gen['id']]}=1", rate if aparts[role_of[gen["id"]]] is None else aparts[role_of[gen["id"]]], points, flow)
                        if gen["id"] in role_of else activity_lines(others or "off", rate, points, flow)) for gen in gens}


def tell_bots_each(run, mesh, by_client, what="bots"):
    """Sends each load client its own control lines; returns what was not taken, as `client: line: reply`."""
    gens = [gen for gen in generators(run, mesh) if by_client.get(gen["id"])]
    replies = each(gens, lambda gen: control(gen["ssh"], gen["port"], by_client[gen["id"]]), what, workers=max(1, len(gens)))
    bad = []
    for gen in gens:
        got = replies.get(gen["id"])
        for i, line in enumerate(by_client[gen["id"]]):
            reply = "no reply" if got is None or i >= len(got) else got[i]
            if not reply.startswith("ok"):
                bad.append(f"{gen['id']}: {line[:60]}: {reply}")
    return bad


def apart_of(texts):
    """--activity-apart ROLE=RATE (or ROLE alone: apart at the general rate), as often as given, as {role: rate or
    None} in the order given; None when there is none."""
    if not texts:
        return None
    out = {}
    for text in [texts] if isinstance(texts, str) else texts:
        role, _, rate = text.partition("=")
        if role not in ROLES or (rate and not re.fullmatch(r"\d+(\.\d+)?", rate)):
            sys.exit(f"--activity-apart {text}: wanted role=rate (or the role alone), a role of {', '.join(ROLES)} and its actions a bot a minute")
        out[role] = float(rate) if rate else None
    return out


def points_of(args_points, files, guards=True):
    """{role: ["x,y,z", ...]} from --activity-points role=x,y,z;x,y,z (as often as needed) and the files `stage`
    writes: a stage's points by role, and its guard points (its floor, so that no bot takes it apart), which go
    under a role that clicks nothing, and on to the next role when one line would be too long."""
    points, guard = {}, []
    for path in files or []:
        record = json.loads(Path(path).read_text())
        for role, spots in (record.get("points") or {}).items():
            points.setdefault(role, [])
            points[role] += [spot for spot in spots if spot not in points[role]]
        for entry in record.get("pairs") or []:
            guard += [spot for spot in entry.get("guard") or [] if spot not in guard]
    for item in args_points or []:
        role, _, spots = item.partition("=")
        if not spots or not all(re.fullmatch(r"-?\d+,-?\d+,-?\d+", spot) for spot in spots.split(";")):
            sys.exit(f"--activity-points {item}: wanted role=x,y,z;x,y,z")
        points.setdefault(role, [])
        points[role] += [spot for spot in spots.split(";") if spot not in points[role]]
    if guards and guard:
        for role in (GUARD_ROLE,) + tuple(r for r in ROLES if r not in (GUARD_ROLE, "redstone")):
            room = LINE_ROOM - sum(len(spot) + 1 for spot in points.get(role, []))
            take = []
            while guard and room > len(guard[0]) + 1:
                room -= len(guard[0]) + 1
                take.append(guard.pop(0))
            if take:
                points[role] = points.get(role, []) + take
        if guard:
            print(f"points: {len(guard)} guard points do not fit the load client's control lines and are left out: those stages are not kept from the bots", file=sys.stderr)
    return points


# The reason the load client gives for a bot that stopped because a server told it the shared world is full.
TOLD_FULL = "told the shared world is full"


def told_line(bots):
    """What the load clients' `stats` say of bots a server turned away with words, on one line: CK's sign-in line
    (waiting now, times told, how many got in after waiting and how long that took), the world busy, the world
    full. "" for load clients from before 2026-12-06, which counted every such bot as a connect retry."""
    if "line_told" not in bots:
        return ""
    got_in = bots.get("line_in", 0)
    return (f"CK's sign-in line: {show(bots.get('line_waiting', 0))} waiting now, told to wait {show(bots['line_told'])} time(s); {show(got_in)} got in after waiting"
            + (f", {show(round(bots.get('line_waited_s', 0) / got_in, 1))} s on average and {show(bots.get('line_waited_s_max', 0))} s at the longest" if got_in else "")
            + f"; told the world is busy {show(bots.get('busy_told', 0))} time(s); told the world is full {show(bots.get('full_told', 0))} time(s) "
            f"({show(bots.get('full_stopped', 0))} stopped, {show(bots.get('full_waiting', 0))} waiting to try again)"
            # In play (the load client of 2026-12-07): a bot whose own traffic went over what a server holds for a
            # player it is moving to the next server is disconnected with words, and joins again as a player would.
            + (f"; told in play that their game sent more than a server holds for a player it is moving on {show(bots['told_too_much_waiting'])} time(s) (each joins again)"
               if "told_too_much_waiting" in bots else "")
            # At a join (the load client of 2026-12-07, the mod's PRs 141 and 144): a bot that joined again before the
            # server was done with its last connection is told so, and joins again after a moment.
            + (f"; told at a join that a game of theirs from before was still being saved {show(bots['told_earlier_saving'])} time(s), "
               f"that another was still joining {show(bots.get('told_still_joining', 0))} time(s) (each joins again)"
               if "told_earlier_saving" in bots else ""))


def unsaved_bots_line(bots):
    """What the load clients' `stats` say of bots a server told in play that their record is not saved, on one line
    (cks-minecraft-mod PR 122): told the record is too big, told something was stopped (for carrying too much, for
    want of a save), told a pick-up was left lying, told saved again, and how many of the refused actions the rule
    stopped. "" for load clients from before 2026-12-07, which did not read the words."""
    if "told_unsaved" not in bots:
        return ""
    refused = sum(value for key, value in bots.items() if re.fullmatch(r"act_[a-z]+_refused", key))
    return (f"told their record is too big to save {show(bots.get('told_too_big', 0))} time(s); told something was stopped because they carry too much "
            f"{show(bots.get('told_too_much', 0))}, because their things could not be saved just now {show(bots['told_unsaved'])}; told a pick-up was left lying "
            f"{show(bots.get('told_take_refused', 0))}; told their things are saved again {show(bots.get('told_saved_again', 0))}; actions the rule stopped "
            f"{show(bots.get('act_refused_told', 0))} of {show(refused)} refused (all 0 while the bots carry little and CK takes their saves)"
            # A bot a server had taken on and not yet claimed in CK was stopped in something (the mod's PR 135): it
            # crossed and acted in the same half second, as the bots do; the action is refused once and made again.
            + (f"; told they were still crossing, so nothing moved {show(bots['told_still_crossing'])}" if "told_still_crossing" in bots else "")
            # The server's build box for load accounts refused a block, a bucket or a dig (too far from the ground, or
            # outside the cluster's ranges): the payload's own rule, and it thins what the bots do where it bites.
            + (f"; told the build box for load accounts refused it {show(bots['told_outside_box'])}" if "told_outside_box" in bots else "")
            # A stop said in words the load client was not taught is counted, so that a new line of the mod's is seen.
            + ((f"; TOLD SOMETHING WAS STOPPED IN WORDS THE LOAD CLIENT DOES NOT KNOW {show(bots['told_stop_unknown'])} time(s): a new line of the mod's, teach the client "
                "(`readToldInPlay`); its journal has the words" if bots["told_stop_unknown"] else "; told of a stop in words the load client does not know 0")
               if "told_stop_unknown" in bots else ""))


def rejoin_line(bots):
    """What the load clients' `stats` say of bots that left and joined again (`rejoin-rate`) and of second windows
    of an account whose game plays (`second-rate`), on one line. "" for load clients from before 2026-12-08, and
    when no bot ever left and no window was opened."""
    asked, windows = bots.get("rejoin_asked", 0), bots.get("second_asked", 0)
    if "rejoin_asked" not in bots or not (asked or windows or bots.get("told_other_login") or bots.get("told_away_other")):
        return ""
    back = bots.get("rejoin_in", 0)
    half, seen, within = (back + 1) // 2, 0, "more than 30 s"
    for key, words in (("le_1s", "1 s"), ("le_2s", "2 s"), ("le_5s", "5 s"), ("le_15s", "15 s"), ("le_30s", "30 s")):
        seen += bots.get(f"rejoin_join_{key}", 0)
        if back and seen >= half:
            within = words
            break
    line = (f"left and joined again {show(asked)} time(s) ({show(bots.get('rejoin_standing', 0))} standing, {show(bots.get('rejoin_after_crossing', 0))} within a second "
            f"of a crossing, {show(bots.get('rejoin_after_set_down', 0))} in the tick after setting something down); back in play {show(back)}, away now "
            f"{show(bots.get('rejoin_away', 0))}, "
            + (f"NEVER GOT BACK {show(bots['rejoin_failed'])} (a failure: each one's last line is in the load client's journal)" if bots.get("rejoin_failed") else "never got back 0")
            + f"; turned away with words on the way {show(bots.get('rejoin_told', 0))} time(s)"
            + (f"; from the close to play {show(round(bots.get('rejoin_back_ms', 0) / back / 1000, 2))} s on average and {show(round(bots.get('rejoin_back_ms_max', 0) / 1000, 2))} s "
               f"at the longest (the time a bot chose to stay away is in it); the join itself {show(round(bots.get('rejoin_join_ms', 0) / back / 1000, 2))} s on average, "
               f"half of them within {within}, {show(round(bots.get('rejoin_join_ms_max', 0) / 1000, 2))} s at the longest" if back else "")
            # A join given up before the world, and what each bot carried across its leave (the load client of
            # 2026-12-08, second change): a difference that is not what the bot had under way is a thing lost or gained.
            + (f"; joins given up before the world {show(bots['rejoin_given_up'])}" if bots.get("rejoin_given_up") else "")
            + ((f"; carried across a leave: the same {show(bots.get('carried_same', 0))}, differing only by what was under way {show(bots.get('carried_under_way', 0))}, "
                + (f"DIFFERING OTHERWISE {show(bots['carried_differs'])} (each one's items and counts are in the load client's journal: `carries otherwise than when it left`)"
                   if bots.get("carried_differs") else "differing otherwise 0")
                + f", not compared {show(bots.get('carried_unread', 0))}") if "carried_same" in bots else "")
            + f"; a game told its player logged in from another place {show(bots.get('told_other_login', 0))} time(s)"
            + (f"; DISCONNECTED WITH WORDS THE LOAD CLIENT DOES NOT KNOW {show(bots['told_away_other'])} time(s) (its journal has them)" if bots.get("told_away_other")
               else "; disconnected with words the load client does not know 0"))
    if windows:
        line += (f". Second windows of an account whose game plays {show(windows)}: in the world {show(bots.get('second_played', 0))}; turned away because a game from before "
                 f"was still being saved {show(bots.get('second_told_earlier_saving', 0))}, because another was still joining {show(bots.get('second_told_still_joining', 0))}, "
                 f"with other words {show(bots.get('second_told_other', 0))}; lost or given up {show(bots.get('second_lost', 0))}; ended while in the world "
                 f"{show(bots.get('second_ended', 0))}. The first game: ended {show(bots.get('second_first_ended', 0))}, played on {show(bots.get('second_first_played_on', 0))}, "
                 f"back in play afterwards {show(bots.get('second_first_back', 0))}, "
                 + (f"NEVER BACK {show(bots['second_first_failed'])}" if bots.get("second_first_failed") else "never back 0")
                 + (f"; BOTH GAMES OF ONE ACCOUNT IN THE WORLD AT ONCE {show(bots['second_both_played'])} time(s): a fault of the server's" if bots.get("second_both_played")
                    else "; both games in the world at once 0")
                 + (f"; THE FIRST ENDED AND THE SECOND NEVER LET IN (NEITHER PLAYED) {show(bots['second_neither_played'])} time(s): a fault of the server's"
                    if bots.get("second_neither_played") else "; neither in the world 0"))
    return line


def closed_bots(run, mesh):
    """{name: [reasons]} of the bots every load client lists as closed (ended, not retried), `stopped` ones left out."""
    gens = generators(run, mesh)
    replies = each(gens, lambda gen: control(gen["ssh"], gen["port"], ["list closed"])[0], "bots", workers=max(1, len(gens)))
    out = {}
    for reply in replies.values():
        for item in reply[3:].split(",") if reply.startswith("ok ") else []:
            name, _, reason = item.partition(":")
            if name and name != "..." and reason != "stopped":
                out.setdefault(name, []).append(reason)
    return out


def home_box(mesh, server, inset, reach=None):
    """The box a bot that stays by the cell it joined wanders, as the load client's `minX,minZ,maxX,maxZ`. Without a
    reach it is the cell less `inset` on every side: the bot crosses no line. With one it is the cell and `reach`
    blocks over each of its lines, and at the grid's edge `inset` inside the grid: the bot crosses its own cell's
    lines and goes no further, so a server holds its own bots and its neighbours' within `reach` of a line, and
    none from further (a bot that roams the whole grid ends where the ground holds it: it climbs any rise and walks
    off no drop of more than three blocks, and 3,000 that began 30 a cell stood 1 to 95 a cell after an hour)."""
    x0, z0, x1, z1 = bounds(mesh)
    if "minChunkX" not in server:
        return f"{x0 + inset},{z0 + inset},{x1 - inset},{z1 - inset}"
    low_x, low_z = server["minChunkX"] * 16, server["minChunkZ"] * 16
    high_x, high_z = server["maxChunkX"] * 16 + 15, server["maxChunkZ"] * 16 + 15
    if reach is None:
        return f"{low_x + inset},{low_z + inset},{high_x - inset},{high_z - inset}"
    return (f"{max(low_x - reach, x0 + inset)},{max(low_z - reach, z0 + inset)},"
            f"{min(high_x + reach, x1 - inset)},{min(high_z + reach, z1 - inset)}")


def cmd_bots(args):
    run = Path(args.run)
    mesh = load(run)
    settings = json.loads((run / "settings.json").read_text())
    targets = grid_servers(mesh)
    gens = generators(run, mesh)
    x0, z0, x1, z1 = bounds(mesh)
    inset = args.inset
    box = f"{x0 + inset},{z0 + inset},{x1 - inset},{z1 - inset}"
    grid = f"{x0} {z0} {mesh['cell'] * 16} {mesh['cols']} {mesh['rows']}"
    first, last = args.first, args.first + args.count - 1
    if settings.get("bots") and last > settings["bots"]:
        # The payload whitelisted so many names: one past them is turned away by every server at every try.
        sys.exit(f"bots: {settings['botPrefix']}{last} is not on the servers' whitelist ({settings['botPrefix']}1 to {settings['botPrefix']}{settings['bots']}: payload --bots): "
                 "nothing added. Make the payload with more names, or join others")
    if args.ground and args.clearance:
        sys.exit("--ground bots walk: no --clearance")
    if args.ground and not settings.get("ground"):
        print("bots: --ground, and the payload was not made with --ground: the servers still give these accounts flight and a height to start at",
              file=sys.stderr)
    # A bot flies at the height an `altitude` names and walks on the ground without one. The height is the process's,
    # for every bot now and later, so it is said each time: flying at the payload's flyAtY unless --altitude names
    # another (or `off`), and never when the bots walk.
    altitude = "off" if args.ground else args.altitude if args.altitude is not None else str(settings.get("flyAtY") or "off")
    points = points_of(args.activity_points, args.activity_points_file)
    per = {gen["id"]: [] for gen in gens}
    if args.process_box and not args.roam:
        sys.exit("--process-box is the whole grid's box for every bot: it goes with --roam")
    if args.reach is not None and (args.roam or args.reach < 0):
        sys.exit("--reach keeps each bot by the cell it joined (so many blocks over its lines, 0 or more): not with --roam")
    apart = apart_of(args.activity_apart)
    # --stage-box ROLE=STAGE: the bots of a role kept apart stand on a stage. Each such bot's box is the half of
    # that stage's room in the cell of the server it joins (the pair the stage is laid on that has that server),
    # and once it has joined, that server puts it there (the script's `tp`): a redstone bot acts only with a lever
    # within four blocks, and nothing leads a bot that wanders to one (596 redstone bots acted 548 times in 75
    # minutes on 2026-12-01). A bot whose server has no such stage wanders like the others.
    staged, to_stage = {}, {}
    for item in args.stage_box or []:
        role, _, stage = item.partition("=")
        if not stage or not apart or role not in apart or not args.activity:
            sys.exit(f"--stage-box {item}: wanted role=stage, the role one kept apart (--activity-apart {role}, with --activity)")
        if args.process_box:
            sys.exit("--stage-box gives each of the role's bots a box of its own: not with --process-box")
        laid = read_json(run / "stages" / f"{stage}.json", {}).get("pairs") or []
        halves = {}
        for entry in laid:
            for sid in (entry["west"], entry["east"]):
                half = stage_half(entry, sid)
                if half and sid not in halves:
                    halves[sid] = half
        if not halves:
            sys.exit(f"--stage-box {item}: {stage} is laid on no pair of this run with a room in its record (lay it with this tool: mesh.py stage --stage {stage} ...)")
        for client in apart_sets(gens, args.activity, list(apart))[role]:
            staged[client] = (role, stage, halves)
    for i in range(first, last + 1):
        server = targets[(i - 1) % len(targets)]
        gen = gens[(i - 1) % len(gens)]
        # With --process-box a bot has no box of its own: the load client's `bounds` holds them all, and a later
        # `botctl bounds ...` moves every bot (to a strip along a line, into one cell) without adding them again.
        waypoints = "-" if args.process_box else box if args.roam else home_box(mesh, server, inset, args.reach)
        half = staged.get(gen["id"], (None, None, {}))[2].get(server["id"])
        if half:
            waypoints = ",".join(str(v) for v in half)
            to_stage.setdefault(gen["id"], []).append((server, f"tp {settings['botPrefix']}{i} {(half[0] + half[2]) // 2} {(half[1] + half[3]) // 2}"))
        per[gen["id"]].append(f"add {settings['botPrefix']}{i} {server['host']} {server['port']} wander {args.bps} {args.clearance} {args.seconds} {waypoints} /dev/null")

    # Every generator sends its waves at once, so the mesh is asked for (generators with bots) x wave joins in every
    # pause. --per-minute sets the pause from that: so many joins a minute over all of them at most (an organization
    # makes so many new managed players a minute, and a player nobody has been is made at their first join).
    busy = sum(1 for lines in per.values() if lines)
    turn = {name: k for k, name in enumerate(name for name, lines in per.items() if lines)}
    pause = max(args.wave_seconds, args.wave * busy * 60.0 / args.per_minute) if args.per_minute else args.wave_seconds
    if args.per_minute:
        print(f"bots: waves of {args.wave} on {busy} generator(s) every {pause:.1f} s: {args.wave * busy * 60.0 / pause:.0f} joins a minute at most")

    def add(gen):
        lines = per[gen["id"]]
        if not lines:
            return 0
        host, port = gen["ssh"], gen["port"]
        if args.start:
            start_client(run, mesh, gen, args.threads)
        if args.per_minute and busy > 1:
            # Each client's waves start a part of the pause after the one before it: the joins come evenly, not
            # every client's at the same moment.
            time.sleep(pause * turn[gen["id"]] / busy)
        first_lines = [f"grid {grid}", f"altitude {altitude}"] + ([f"bounds {box.replace(',', ' ')}"] if args.process_box else [])
        if args.hazards:
            # The walk of 2026-11-30 keeps off lava, fire, cactus, deep water and drops; `off` is the walk the rungs before it had.
            first_lines.append(f"hazards {args.hazards}")
        if args.rise is not None:
            # How many blocks up a walking bot goes in one step (0: any height, the walk as it was): with none the
            # ground lets a bot up everywhere and down only by short drops, and the bots end on the high ground.
            first_lines.append(f"rise {args.rise:g}" if args.rise else "rise off")
        if args.rejoin_rate is not None or args.second_rate is not None or args.giveup_share is not None or args.carried_ignore or args.leave_at_handing is not None:
            # Bots that leave and join again, and second windows of an account whose game plays (the load client of
            # 2026-12-08). Both join at the address players are given, the mesh's default server, which sends each
            # to the server that has them; --rejoin-at joined keeps them on the server the bot was added to.
            front = ((mesh.get("proxies") or [None])[0] if is_dynamic(mesh)
                     else next((s for s in mesh["servers"] if s.get("default")), None))
            first_lines.append(f"rejoin-at {front['host']} {front['port']}" if front and args.rejoin_at == "default" else "rejoin-at off")
            # A server hands a player on so many blocks past the line (the cluster's margin_blocks): a bot that
            # leaves "after a crossing" leaves within a second of that, not of the line.
            first_lines.append(f"handoff-margin {mesh.get('margin', 8)}")
            if args.rejoin_rate is not None:
                first_lines.append(f"rejoin-rate {args.rejoin_rate:g}" if args.rejoin_rate else "rejoin-rate off")
            if args.second_rate is not None:
                first_lines.append(f"second-rate {args.second_rate:g}" if args.second_rate else "second-rate off")
            if args.giveup_share is not None:
                first_lines.append(f"giveup-share {args.giveup_share:g}")
            if args.carried_ignore:
                first_lines.append(f"carried-ignore {args.carried_ignore}")
            if args.leave_at_handing is not None:
                first_lines.append(f"leave-at-handing {args.leave_at_handing:g}")
        if args.full_retry is not None:
            # A bot told the shared world is full stops and is counted as told (the load client's own rule, and what
            # this sends as `off`); with a time it joins again that many seconds later, as a player who comes back.
            first_lines.append(f"full-retry {args.full_retry}" if args.full_retry else "full-retry off")
        for line, reply in zip(first_lines, control(host, port, first_lines)):
            if not reply.startswith("ok"):
                print(f"{gen['id']}: `{line}` was answered {reply}")
        added = 0
        # In waves, so a server signs in a few players at a time: CK takes so many a minute.
        for at in range(0, len(lines), args.wave):
            replies = control(host, port, lines[at:at + args.wave], timeout=120)
            added += sum(1 for r in replies if r.startswith("ok"))
            bad = [r for r in replies if not r.startswith("ok")]
            if bad:
                print(f"{gen['id']}: {bad[0]}")
            time.sleep(pause)
        if to_stage.get(gen["id"]):
            # Every bot of this client is asked in: a moment for the last to be in the world, then each one's server
            # puts it on its stage. One that is not in yet is not moved and walks to its box.
            time.sleep(args.stage_box_wait)
            by_server = {}
            for server, line in to_stage[gen["id"]]:
                by_server.setdefault(server["id"], (server, []))[1].append(line)
            for server, lines in by_server.values():
                tell_steps(run, mesh, server, "\n".join(lines) + "\n")
        return added

    # Never twice: a name that joins while it is in play puts itself out, and each of the two joins again for good
    # (2026-12-01: 360 bots joined twice made 2,748 rejoins in three minutes). So the load clients are asked what
    # they hold before anything is added or started, and a join that does not find what it expects adds nothing.
    held = live_bots(run, mesh)
    silent = [name for name, count in held.items() if count is None]
    live = sum(count for count in held.values() if count)
    if silent and not args.start:
        sys.exit(f"bots: {len(silent)} load client(s) did not answer ({', '.join(silent[:4])}): nothing added. --start starts them.")
    if live != args.beside or (live and args.start):
        most = ", ".join(f"{name} {count}" for name, count in sorted(held.items(), key=lambda item: -(item[1] or 0))[:4] if count)
        sys.exit(f"bots: the load clients hold {live} bot(s) in play or on their way in ({most}), and this join " +
                 ("would restart them (--start)" if live == args.beside else f"expects {args.beside} (--beside)") + ": nothing added. A name joined twice puts "
                 "itself out again and again. Stop them (`botctl stop-all`), or say how many are there to stay (--beside N) and add other names.")
    before = {} if args.start else closed_bots(run, mesh)
    done = each(gens, add, "bots", workers=len(gens))
    for role, stage in sorted({(role, stage) for role, stage, _ in staged.values()}):
        clients = [client for client, (r, _, _) in staged.items() if r == role]
        print(f"bots: {sum(len(to_stage.get(client, [])) for client in clients)} {role} bot(s) of {len(clients)} load client(s) boxed on their server's half of "
              f"{stage} and put there; {sum(len(per[client]) - len(to_stage.get(client, [])) for client in clients)} whose server has none wander")
    print(f"bots: added {sum(done.values())} of {args.count} ({settings['botPrefix']}{first}..{settings['botPrefix']}{last}) over {len(gens)} generator(s), "
          f"{'roaming the grid' if args.roam else 'each in its own cell' if args.reach is None else f'each in its own cell and {args.reach} blocks over its lines'}, "
          f"{'walking' if args.ground else 'altitude ' + altitude}")
    # A bot a server turns away at its first login is closed for good (the load client does not try it again):
    # said here, by name and reason, rather than found later as players missing.
    time.sleep(args.check_seconds)
    after = closed_bots(run, mesh)
    names = {f"{settings['botPrefix']}{i}" for i in range(first, last + 1)}
    gone = {name: reasons[len(before.get(name, [])):] for name, reasons in after.items() if name in names and len(reasons) > len(before.get(name, []))}
    # A bot told the shared world is full has not failed: the app is at its compute ceiling (or the organization at its
    # player limit), and the bot stopped rather than ask again. Said apart from the bots a server turned away.
    full = sorted(name for name, why in gone.items() if why[-1] == TOLD_FULL)
    if full:
        gone = {name: why for name, why in gone.items() if name not in full}
        print(f"bots: {len(full)} of the {args.count} were told the shared world is full and stopped: {', '.join(full[:8])}{', ...' if len(full) > 8 else ''}. "
              "The app is at its compute ceiling: there is room when players leave. They are counted as told (`full_told`, `full_stopped`), not as failed; "
              "--full-retry SECONDS has such bots join again later", file=sys.stderr)
    if gone:
        reasons = {}
        for name, why in gone.items():
            reasons[why[-1]] = reasons.get(why[-1], 0) + 1
        print(f"bots: {len(gone)} of the {args.count} are closed already and will not be tried again ("
              + ", ".join(f"{reason}: {count}" for reason, count in sorted(reasons.items(), key=lambda item: -item[1]))
              + f"): {', '.join(sorted(gone)[:8])}{', ...' if len(gone) > 8 else ''}. Were the servers ready? Add them again with --first/--count.", file=sys.stderr)
    # What they do besides moving, once they are all asked to join: the ramp is not loaded with it.
    if apart and args.activity:
        by_client = activity_by_client(gens, args.activity, args.activity_rate, args.activity_flow, points, apart)
        bad = tell_bots_each(run, mesh, by_client, "bots")
        taken = set()
        for role, own in apart_sets(gens, args.activity, list(apart)).items():
            taken.update(own)
            print(f"bots: {role} apart on {len(own)} of {len(gens)} load client(s) at {'the general rate' if apart[role] is None else format(apart[role], 'g') + ' a bot a minute'} "
                  f"({', '.join(own[:12])}{', ...' if len(own) > 12 else ''})")
        print(f"bots: the others: {by_client[next(g['id'] for g in gens if g['id'] not in taken)][-1]}" + ("" if not bad else "; not taken: " + "; ".join(bad[:4])))
        if bad:
            sys.exit(1)
        return
    lines = activity_lines(args.activity, args.activity_rate, points, args.activity_flow)
    if lines:
        bad = refused(tell_bots(run, mesh, lines, "bots"))
        print(f"bots: {len(lines) - len(bad)} of {len(lines)} activity line(s) taken by every generator" + ("" if not bad else "; not taken: " + "; ".join(l[:60] for l in bad)))
        if bad:
            sys.exit(1)


def start_client(run, mesh, gen, threads):
    if mesh["local"]:
        binary = os.environ.get("CK_MC_LOAD", str(Path(__file__).resolve().parents[1] / "cpp" / "build" / "ck-mc-load"))
        log = open(Path(run) / "ck-mc-load.log", "ab")
        process = subprocess.Popen([binary, "--control", f"127.0.0.1:{gen['port']}", "--threads", str(threads), "--journal", str(Path(run) / gen.get("journal", "bots.journal"))],
                                   stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
        (Path(run) / ("ck-mc-load.pid" if gen["port"] == CONTROL_PORT else f"ck-mc-load-{gen['port']}.pid")).write_text(str(process.pid))
        time.sleep(1)
        return
    ssh(gen, f"sudo systemctl restart {gen['unit']} && sleep 1 && systemctl is-active {gen['unit']}")


def cmd_botctl(args):
    run = Path(args.run)
    mesh = load(run)
    gens = generators(run, mesh)
    if args.only:
        # One load client, or a few, by name: with a client a server (hosts --clients), one cell's bots.
        only = set(args.only.split(","))
        unknown = only - {gen["id"] for gen in gens}
        if unknown:
            sys.exit(f"botctl: no load client named {', '.join(sorted(unknown))} (there are: {', '.join(gen['id'] for gen in gens)})")
        gens = [gen for gen in gens if gen["id"] in only]
    line = " ".join(args.line)
    replies = each(gens, lambda gen: control(gen["ssh"], gen["port"], [line])[0], "botctl", workers=len(gens))
    for gen in gens:
        if not args.sum:
            print(f"{gen['id']:14} {replies.get(gen['id'], 'no reply')}")
    # Every key=number of every reply, whatever it is called: the activities' act_<role>_sent, _ok, _refused and
    # act_skipped_no_item are added up like the rest, and a counter added later is too.
    totals = sum_stats(replies.values())
    if totals:
        print("sum: " + " ".join(f"{k}={show(v)}" for k, v in totals.items()))
    if args.json:
        print(json.dumps({"t": utc(), "line": line, "generators": len(replies), "sum": totals}))


def home_boxes(mesh, near, inset):
    """{server id: (minX, minZ, maxX, maxZ)}: each grid server's cell grown by `near` blocks over every line it has,
    and kept `inset` blocks inside the grid's own edge. With `near` 0 a bot stays in the cell it joined and crosses
    no line. Boxes grown over the lines overlap most in the middle of the grid, so they put more players on a centre
    server than on a corner; the whole grid's one box spreads the bots evenly (their wander turns at the box's edge),
    less the inset, which takes room from the outer cells."""
    x0, z0, x1, z1 = bounds(mesh)
    out = {}
    for server in grid_servers(mesh):
        if "minChunkX" not in server:
            out[server["id"]] = (x0 + inset, z0 + inset, x1 - inset, z1 - inset)
        else:
            out[server["id"]] = (max(x0 + inset, server["minChunkX"] * 16 - near), max(z0 + inset, server["minChunkZ"] * 16 - near),
                                 min(x1 - inset, server["maxChunkX"] * 16 + 15 + near), min(z1 - inset, server["maxChunkZ"] * 16 + 15 + near))
    return out


def cmd_boxes(args):
    """Where the bots wander, for bots added with --roam --process-box (no box of their own): --grid, the whole grid
    for every load client; --near N, each client's bots within N blocks of the server they joined (a load client a
    grid server, as `hosts --clients-in-all` lays them out). Changes take at each bot's next waypoint."""
    run = Path(args.run)
    mesh = load(run)
    gens = generators(run, mesh)
    x0, z0, x1, z1 = bounds(mesh)
    if args.near is None:
        lines = {gen["id"]: f"bounds {x0 + args.inset} {z0 + args.inset} {x1 - args.inset} {z1 - args.inset}" for gen in gens}
    else:
        servers = grid_servers(mesh)
        if len(gens) != len(servers):
            sys.exit(f"boxes: --near gives each load client the box of one grid server, and there are {len(gens)} client(s) for {len(servers)} servers "
                     "(hosts --clients-in-all lays out one a server)")
        boxes = home_boxes(mesh, args.near, args.inset)
        lines = {gen["id"]: "bounds " + " ".join(str(v) for v in boxes[server["id"]]) for gen, server in zip(gens, servers)}
    replies = each(gens, lambda gen: control(gen["ssh"], gen["port"], [lines[gen["id"]]])[0], "boxes", workers=max(1, len(gens)))
    taken = sum(1 for reply in replies.values() if reply.startswith("ok"))
    for index, gen in enumerate(gens):
        if args.near is not None or index == 0:
            print(f"{gen['id']:16} {(grid_servers(mesh)[index]['id'] + ' ') if args.near is not None else ''}{lines[gen['id']]}: {replies.get(gen['id'], 'no reply')}")
    print(f"boxes: {taken} of {len(gens)} load client(s) took {'the whole grid' if args.near is None else 'the box of their own server, ' + str(args.near) + ' blocks over its lines'}")
    if taken < len(gens):
        sys.exit(1)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, function):
        p = sub.add_parser(name)
        p.add_argument("--run", required=True, help="the mesh's run folder")
        p.set_defaults(function=function)
        return p

    p = add("hosts", cmd_hosts)
    p.add_argument("--game-state", help="loadgen-fleet.mjs state file(s) of the game servers, comma-separated")
    p.add_argument("--loadgen-state", help="loadgen-fleet.mjs state file(s) of the generators, comma-separated")
    p.add_argument("--tailnet", action="store_true", help="servers and bots talk over the tailnet rather than the public addresses")
    p.add_argument("--clients", type=int, default=1,
                   help="load clients a generator, each on a control port of its own (9100, 9101, ...): with as many as the grid has servers, "
                        "each client holds one server's bots and `botctl --only` moves one cell's")
    p.add_argument("--clients-in-all", type=int, default=0,
                   help="so many load clients over all the generators, in runs (nine over three machines: three each, one row of a 3 x 3 a "
                        "machine), named -c0, -c1, ... in the grid's order: client k holds the k-th grid server's bots")
    p.add_argument("--default-on-generator", action="store_true",
                   help="the default server (no players) runs on the first generator, beside its load client: one game machine a cell")

    p = add("gen-install", cmd_gen_install)
    p.add_argument("--threads", type=int, default=3)

    p = add("layout", cmd_layout)
    p.add_argument("--json", action="store_true", help="the same as one JSON object")

    p = add("plan", cmd_plan)
    p.add_argument("--name", default="mesh")
    p.add_argument("--dynamic", action="store_true",
                   help="generate a dynamic meshing plan (coordinator, chunkstore, proxies, and active+standby sim pool)")
    p.add_argument("--cols", type=int)
    p.add_argument("--rows", type=int)
    p.add_argument("--cell", type=int, default=12, help="chunks along each side of a server's square")
    p.add_argument("--origin-chunk-x", type=int, default=0)
    p.add_argument("--origin-chunk-z", type=int, default=0)
    p.add_argument("--margin", type=int, default=8)
    p.add_argument("--hosts", help="lines of: name, the address servers and bots use, the address this machine uses; none for a local mesh")
    p.add_argument("--keep-machines-of", help="an earlier plan's mesh.json: a server that plan had keeps its machine (its world and block cache are "
                                              "there) and must have the same chunks; the new servers take the machines left, in order")
    p.add_argument("--local-port", type=int, default=25700)
    p.add_argument("--name-cell", action="append", help="COL,ROW=id names that cell's server (west and east for the mod's scenarios)")
    # Dynamic meshing topology options (used with --dynamic)
    p.add_argument("--coordinator", help="dynamic: coordinator endpoint [id=]host[:port][@ssh]")
    p.add_argument("--coordinator-id", default="coord-1", help="dynamic: coordinator peer id (default coord-1)")
    p.add_argument("--coordinator-state-dir", help="dynamic: coordinator persistent global-state directory")
    p.add_argument("--chunkstore", action="append",
                   help="dynamic: chunkstore shard spec (repeatable, 1..N): [id=]host[:port][@ssh] or id")
    p.add_argument("--chunkstores", type=int, default=None,
                   help="dynamic: number of chunkstore shards when --chunkstore is not given (default 1)")
    p.add_argument("--chunkstore-id", default=None,
                   help="dynamic: single chunkstore peer id when N == 1 (default chunkstore-1)")
    p.add_argument("--chunkstore-data-dir", help="dynamic: chunkstore persistent data directory")
    p.add_argument("--chunkstore-s3-bucket", help="dynamic: optional S3 bucket for chunkstore cold storage")
    p.add_argument("--wal-checkpoint-interval-ms", type=int,
                   help="dynamic: SQLite WAL checkpoint interval ms on ChunkStore")
    p.add_argument("--wal-soft-limit-mb", type=int,
                   help="dynamic: SQLite WAL soft size limit MB on ChunkStore")
    p.add_argument("--wal-hard-limit-mb", type=int,
                   help="dynamic: SQLite WAL hard size limit MB on ChunkStore")
    p.add_argument("--proxy", action="append",
                   help="dynamic: proxy node spec (repeatable, 1..N): id, host[:port][@ssh], or id=host[:port][@ssh]")
    p.add_argument("--proxies", type=int, default=1, help="dynamic: number of proxies when --proxy is not given (default 1)")
    p.add_argument("--active-sims", "--sims", dest="active_sims", type=int, default=2,
                   help="dynamic: active simulation nodes in the sim pool (default 2)")
    p.add_argument("--standby-sims", type=int, default=1, help="dynamic: warm standby simulation nodes in the sim pool (default 1)")
    p.add_argument("--base-cell-shift", type=int, default=DEFAULT_BASE_CELL_SHIFT,
                   help=f"dynamic: quadtree depth-0 cell shift 0..{MAX_BASE_CELL_SHIFT} (default {DEFAULT_BASE_CELL_SHIFT} = 32x32 chunks)")
    p.add_argument("--max-players", type=int, default=DEFAULT_MAX_PLAYERS, help="dynamic: per-sim max players target")
    p.add_argument("--max-loaded-chunks", type=int, default=DEFAULT_MAX_LOADED_CHUNKS, help="dynamic: per-sim max loaded chunks budget")
    p.add_argument("--target-mspt", type=float, default=DEFAULT_TARGET_MSPT, help="dynamic: target MSPT for split/merge decisions")
    p.add_argument("--idle-release-ms", type=int, default=300000, help="dynamic: idle cell release dwell ms (default 300000)")
    p.add_argument("--auto-balance", action="store_true", help="dynamic: enable automatic load-driven quadtree split/merge")
    p.add_argument("--split-players", type=int, help="dynamic: player high-water threshold triggering automatic split")
    p.add_argument("--split-mspt", type=float, help="dynamic: MSPT p95 high-water threshold triggering automatic split")
    p.add_argument("--split-sustained-ms", type=int, help="dynamic: sustained high-load dwell ms before splitting")
    p.add_argument("--min-split-dwell-ms", type=int, help="dynamic: minimum dwell ms after split before merge")
    p.add_argument("--merge-sustained-ms", type=int, help="dynamic: sustained low-load dwell ms before merging")
    p.add_argument("--max-concurrent-migrations", type=int, help="dynamic: max simultaneous live migrations on Coordinator")
    p.add_argument("--read-pool-size", type=int, help="dynamic: SQLite WAL read connection pool size on ChunkStore")
    p.add_argument("--max-connections", type=int, help="dynamic: max peer TCP connections on Coordinator/ChunkStore")
    p.add_argument("--max-handshakes", type=int, help="dynamic: max concurrent handshakes on Coordinator/ChunkStore")
    p.add_argument("--outbound-queue", type=int, help="dynamic: per-peer outbound frame queue capacity on Coordinator")
    p.add_argument("--relay-start-limit-ms", type=int, help="dynamic: RelaySwitch take-on timeout ms on Proxy/Sims")
    p.add_argument("--proxy-compression-threshold", type=int, default=DEFAULT_PROXY_COMPRESSION_THRESHOLD,
                   help=f"dynamic: network-compression-threshold for proxy server.properties (-1 disables, >= 0 sets threshold; default {DEFAULT_PROXY_COMPRESSION_THRESHOLD})")
    p.add_argument("--sim-compression-threshold", type=int, default=DEFAULT_SIM_COMPRESSION_THRESHOLD,
                   help=f"dynamic: network-compression-threshold for sim server.properties (-1 disables, >= 0 sets threshold; default {DEFAULT_SIM_COMPRESSION_THRESHOLD})")
    p.add_argument("--proxy-compression-level", type=int, default=None,
                   help=f"dynamic: optional compression level {MIN_PROXY_COMPRESSION_LEVEL}..{MAX_PROXY_COMPRESSION_LEVEL} forwarded to proxy JVMs (-Dcrowdedkingdoms.server.compressionLevel)")
    p.add_argument("--no-native-compression", action="store_true",
                   help="dynamic: disable native compression on proxy and sim JVMs (-Dcrowdedkingdoms.server.nativeCompression=false)")

    p = add("payload", cmd_payload)
    p.add_argument("--tier", choices=ALLOWED_TIERS, default=PAYLOAD_TIER,
                   help="target CK tier (dev by default; test allowed explicitly; production is permanently refused)")
    p.add_argument("--dynamic", action="store_true",
                   help="package dynamic meshing artifacts (server jar, coordinator jar, chunkstore jar, proxy and sim configs)")
    p.add_argument("--coordinator-jar", help="dynamic: path to crowdycraft-coordinator.jar")
    p.add_argument("--chunkstore-jar", help="dynamic: path to crowdycraft-chunkstore.jar")
    p.add_argument("--coordinator-xmx", default="1G", help="dynamic: JVM heap for the coordinator (default 1G)")
    p.add_argument("--chunkstore-xmx", default="2G", help="dynamic: JVM heap for the chunk store (default 2G)")
    p.add_argument("--proxy-xmx", default="1G", help="dynamic: JVM heap for each proxy node (default 1G)")
    p.add_argument("--mod-jar", required=True)
    p.add_argument("--fabric-api", required=True)
    p.add_argument("--fabric-launch", required=True)
    p.add_argument("--bots", type=int, default=3000)
    p.add_argument("--bot-prefix", default="Load")
    p.add_argument("--players", default="Cam1,Cam2,Cam3,Cam4,Tester1,Tester2,Tester3,Tester4", help="other whitelisted names")
    p.add_argument("--ops", default="Cam1,Cam2,Cam3,Cam4")
    p.add_argument("--fly-at-y", type=int, default=210)
    p.add_argument("--presence", type=int, default=32)
    p.add_argument("--ck-view", type=int, default=64, help="blocks around a player within which CK tells them of other players (viewDistanceBlocks)")
    p.add_argument("--session-mode", choices=SESSION_MODES,
                   help="fleet (the default): one realtime session a game server, carrying its players (cluster.fleetSession); home: the server "
                        "a load account joined keeps its session (cluster.sessionAtHome); everywhere: a session on each server that plays them")
    p.add_argument("--locator-bar", choices=("off", "on", "rule"), default="off",
                   help="cluster.locatorBar: off (the default: CK's own mesh runs without the game's bar of where other players are), on, or "
                        "rule (nothing is written and the world's own game rule decides)")
    p.add_argument("--session-everywhere", action="store_true", help="the same as --session-mode everywhere")
    p.add_argument("--force-session-mode", action="store_true",
                   help="take --session-mode fleet though the jar does not look like it supports it (on --fake: its in-memory CK)")
    p.add_argument("--ground", action="store_true", help="load accounts play on the ground: loadAccounts.ground, no forced flight, no flyAtY")
    p.add_argument("--vulnerable", action="store_true", help="load accounts can be hurt (loadAccounts.invulnerable false)")
    p.add_argument("--kit", help="a JSON file, item id to count: what a load account is handed when it joins and topped up with (loadAccounts.kit)")
    p.add_argument("--load-accounts-json", help="a JSON object, or a file with one, laid over loadAccounts last (null leaves a key out)")
    p.add_argument("--cluster-json", help="a JSON object, or a file with one, laid over the config's cluster switches last (null leaves a key "
                                          "out): {\"redstone\": false}, {\"blockMirror\": false}, {\"presenceBlocks\": 8}")
    p.add_argument("--label", help="a name for what this run measures; written to run.json with the session mode and the jar's sha256")
    p.add_argument("--fluid-sources-only", action="store_true",
                   help="blocks.fluidSourcesOnly on every server: a fluid's sources are stored, not its flow (refused on a jar without the switch)")
    p.add_argument("--edit-complete-through", action="store_true",
                   help="blocks.editCompleteThrough on every server: a read of stored edits asks from the mark CK answers with "
                        "(refused on a jar without the switch)")
    p.add_argument("--edit-server-reads", action="store_true",
                   help="blocks.editServerReads on every server: a server reads its app's stored edits as itself, with its org token "
                        "(refused on a jar without the switch, and without a fleet session, where the switch does nothing)")
    p.add_argument("--no-refuse-too-big-takes", action="store_true",
                   help="cluster.refuseTooBigTakes OFF on every server, for a comparison run: a pick-up or a take out of a chest that would make "
                        "a player's record too big to save is made, as before 2026-12-06. The jar's own default is on (the mesh owner's "
                        "decision), and a mesh runs it unless this is said (refused on a jar without the switch)")
    p.add_argument("--config-json",
                   help="a JSON object of the server config's sections, or a file with one, laid over the config last: "
                        "{\"signIn\": {\"queueTicket\": true}}, {\"signIn\": {\"lineMessage\": false, \"early\": false}}. Each key is refused when the "
                        "jar's config has no such key or holds another kind of value; keys another flag sets, and the tier's, are refused")
    p.add_argument("--versions-cmd",
                   help="live CK: a command that prints one line `api-instance <name> <status> ... v<version>` for every API instance of the "
                        "tier. With --edit-complete-through (v2.97.0) or --edit-server-reads (v2.101.0) the payload is refused when an "
                        "instance that takes players is older; without the command that is said as NOT CHECKED")
    p.add_argument("--fake", action="store_true", help="the in-memory CK, its records shared through a folder (a local mesh)")
    p.add_argument("--secrets-env",
                   help="live CK: a file with CROWDY_API_ORIGIN, CROWDY_APP_ID, CROWDY_ORG_TOKEN, CROWDY_ID_PEPPER and CROWDY_CLUSTER_SECRET. The "
                        "payload is refused unless its CROWDY_API_ORIGIN is dev's: this tooling builds a mesh for dev only. The origin is "
                        "the one value read from the file; the file itself is copied to the servers' crowdy.env, mode 600")
    p.add_argument("--allow-loopback-origin", action="store_true",
                   help="live CK on this machine: take a secrets file whose CROWDY_API_ORIGIN is localhost or a loopback address, which is on "
                        "no tier. Only for a local plan. It takes no other address: another tier's is refused whatever is passed")
    p.add_argument("--country-database", help="live CK: an MMDB country database (GeoLite2 Country), for players who connect from the internet")
    p.add_argument("--xmx", default="2G")
    p.add_argument("--view-distance", type=int, default=6)
    p.add_argument("--simulation-distance", type=int, default=4)
    p.add_argument("--difficulty", default="normal")
    p.add_argument("--flag", action="append", help="one more JVM argument for every server")

    p = sub.add_parser("secrets-tier")
    p.add_argument("--secrets-env", required=True, help="a mesh's secrets file: its CROWDY_API_ORIGIN is read, and nothing else of it")
    p.add_argument("--tier", choices=ALLOWED_TIERS, default=PAYLOAD_TIER,
                   help="expected CK tier (dev by default; test allowed explicitly; production is permanently refused)")
    p.set_defaults(function=cmd_secrets_tier)

    p = add("switches", cmd_switches)
    p.add_argument("--json", action="store_true", help="what each server said and the problems, as one JSON line too")

    p = add("up", cmd_up)
    p.add_argument("--only")
    p.add_argument("--fresh", action="store_true", help="start from no world and no log")
    p.add_argument("--restart-only", action="store_true", help="remote: keep the files there, restart the service")
    p.add_argument("--workers", type=int, default=24)

    p = add("down", cmd_down)
    p.add_argument("--only")
    p.add_argument("--wait", type=float, default=60.0, help="seconds to wait for each server to be gone (a remote one: after the console's stop, before systemd's)")
    p.add_argument("--kill", action="store_true", help="a local mesh: end a server that is still there after the wait (its world may not be saved)")

    p = add("allow", cmd_allow)
    p.add_argument("address", help="an address outside the run (a camera's, a tester's) that may join the servers")

    p = add("watch", cmd_watch)
    p.add_argument("--all", action="store_true")
    p.add_argument("--worst", type=int, default=12)
    p.add_argument("--json", action="store_true", help="every server's row as JSON, one line a sample: the columns, each group's text, and "
                                                      "`groups` with every name[...] group's numbers")
    p.add_argument("--out", help="a .jsonl file: one JSON object is added a sample (time, label, every server's row, the sums, the bots' stats)")
    p.add_argument("--with-bots", action="store_true", help="ask the generators for `stats` too, and add them up")
    p.add_argument("--every", type=float, default=0, help="sample again every so many seconds, until stopped (or --samples)")
    p.add_argument("--samples", type=int, default=0, help="with --every: stop after so many")
    p.add_argument("--versions-cmd", help="a command that prints the platform's versions: run at the first sample and every --versions-every "
                                          "seconds after, kept in that sample, and a change is said")
    p.add_argument("--versions-every", type=float, default=300.0)

    p = add("look", cmd_look)
    p.add_argument("--name", help="a word for this look, printed and kept with it")
    p.add_argument("--versions-cmd", help="a command that prints `api-instance <name> <status>` for every API instance the tier has "
                                          "(among whatever else it prints): how many are ready is said, and whether that changed since the first look")
    p.add_argument("--first", action="store_true", help="this is the run's first look: forget the one kept")
    p.add_argument("--json", action="store_true")
    p.add_argument("--out", help="a .jsonl file: this look is added to it")

    p = add("say", cmd_say)
    p.add_argument("--only")
    p.add_argument("--raw", action="store_true", help="the line is a script step, not a console command")
    p.add_argument("command")

    p = add("stage", cmd_stage)
    p.add_argument("--stage", help="the stage's name: <name>.west and <name>.east in the stages folder")
    p.add_argument("--stages", help="the folder of stage step files (default: the mod's tools/mesh-stages beside this checkout, or under CK_MOD_REPO)")
    p.add_argument("--list", action="store_true", help="name the stages in the folder and stop")
    p.add_argument("--west", help="the id of the server west of the line")
    p.add_argument("--east", help="the id of its neighbour to the east")
    p.add_argument("--north", help="the id of the server north of a line that runs east-west: the stage is laid turned, its west side there")
    p.add_argument("--south", help="the id of its neighbour to the south")
    p.add_argument("--around", help="the id of a server, or several with commas: the stage on every line each has (four for a server with a neighbour on "
                   "every side), turned where the line runs east-west")
    p.add_argument("--pairs", type=int, help="lay it on so many pairs spread over the grid, instead of one named pair")
    p.add_argument("--check", action="store_true",
                   help="lay nothing: ask each pair whether the stage still runs, by the states its own steps wait for (a clock's lamp lit and dark, "
                        "a piston's block over the line and back); with no pair named, every pair it is laid on. Exits 1 when one stands still")
    p.add_argument("--check-seconds", type=float, default=30.0, help="with --check: how long each state may take to come")
    p.add_argument("--shift-z", type=int, help="move every z by so many blocks (default: the free place nearest the middle of the pair's row, in "
                                               "whole chunks, clear of the other stages laid on the pair)")
    p.add_argument("--box", help="close the stage in a box of this block (glass): walls and a roof on its room's outermost blocks, each server "
                   "filling its own half, so that nothing poured outside flows in and no bot walks in; the stage's own removal takes it down")
    p.add_argument("--ground", action="store_true",
                   help="lay it at the height of the ground there, not the height its steps are written for (y 70): each of the pair's servers is "
                        "asked how high its half's ground is and the middle answer is the stage's floor, so that a bot that walks comes to it")
    p.add_argument("--watch", action="store_true",
                   help="once it is laid, have its servers log every change of the blocks its own steps wait on (a clock's lamps, the places a "
                        "piston ring's blocks are pushed to), with the cluster's tick: the mod's tools/seam-rounds.py counts the rounds from those lines")
    p.add_argument("--watch-only", action="store_true",
                   help="lay nothing: tell the servers of every pair it is laid on (or the pair named) what to watch, again after a restart")
    p.add_argument("--remove", action="store_true",
                   help="take the stage back: its own <name>.remove.west and .remove.east steps, or else every block it set that is not floor, set to air")
    p.add_argument("--points-role", default="redstone", help="the role the stage's own `# points:` are for (default: redstone)")
    p.add_argument("--points", action="append",
                   help="role=regex: blocks of a matching id that the steps set are that role's activity-points too "
                        "(a stage without a `# points:` line gets redstone, its levers and buttons)")
    p.add_argument("--dry-run", action="store_true", help="print the moved steps and send nothing")
    p.add_argument("--no-wait", action="store_true", help="do not wait for the servers to say they played the steps")
    p.add_argument("--seconds", type=int, default=180, help="how long to wait for that")

    p = add("pregen", cmd_pregen)
    p.add_argument("--margin", type=int, default=7, help="chunks around a server's own that it makes too (its sight of the others')")
    p.add_argument("--remove", action="store_true")

    p = add("bots", cmd_bots)
    p.add_argument("--first", type=int, default=1)
    p.add_argument("--count", type=int, required=True)
    p.add_argument("--bps", type=float, default=4.0)
    p.add_argument("--clearance", type=int, default=0)
    p.add_argument("--seconds", type=int, default=86400)
    p.add_argument("--inset", type=int, default=24, help="blocks the bots keep from the edge of their box")
    p.add_argument("--roam", action="store_true", help="every bot wanders the whole grid and crosses lines; else each stays in the cell it joined")
    p.add_argument("--process-box", action="store_true",
                   help="with --roam: the bots get no box of their own; the grid's box is the load client's `bounds`, which a later "
                        "`botctl bounds minX minZ maxX maxZ` changes for all of them at once")
    p.add_argument("--reach", type=int,
                   help="without --roam: each bot wanders the cell it joined and this many blocks over its lines (--inset from the grid's "
                        "edge), so it crosses its own cell's lines and no server fills from far cells or empties into them")
    p.add_argument("--rise", type=float,
                   help="the load client's `rise`: a walking bot goes up no more than so many blocks in one step, as it walks off no drop "
                        "of more than three (0: any height, the walk as it was and the client's own default)")
    p.add_argument("--stage-box", action="append",
                   help="ROLE=STAGE: the bots of a role kept apart (--activity-apart ROLE) are boxed on their own server's half of that "
                        "stage's room and put there once they have joined (redstone=levers: a redstone bot acts only with a lever in reach)")
    p.add_argument("--stage-box-wait", type=float, default=8.0, help="seconds after a load client's last add before its staged bots are put on their stages")
    p.add_argument("--wave", type=int, default=20)
    p.add_argument("--wave-seconds", type=float, default=2.0)
    p.add_argument("--per-minute", type=float,
                   help="joins a minute at most over all the generators together: the pause between waves is made long enough for it "
                        "(a player nobody has been is made at their first join, and an organization makes so many a minute)")
    p.add_argument("--hazards", choices=("on", "off"),
                   help="the load client's `hazards`: on, the walk that keeps off lava, fire, cactus, deep water and drops (its own default); off, "
                        "the walk of the rungs before 2026-11-30, for a step that is compared with one of them")
    p.add_argument("--start", action="store_true", help="start (or restart) the load client first")
    p.add_argument("--full-retry", type=int,
                   help="the load client's `full-retry`: a bot told the shared world is full joins again so many seconds later (30 to 3600); "
                        "0, or without the flag, it stops and is counted as told full (the load client's own default)")
    p.add_argument("--rejoin-rate", type=float,
                   help="the load client's `rejoin-rate`: times a bot a minute closes its connection and joins again (0.01 to 60; 0 or without the flag: never). "
                        "A third at once, a third after one second, a third after five; a third while standing, a third within a second of a crossing, a third "
                        "in the tick after setting a block or a fluid down or throwing something. For every bot of the load client, now and later; "
                        "`botctl rejoin-rate N|off` changes it in a run")
    p.add_argument("--second-rate", type=float,
                   help="the load client's `second-rate`: times a bot a minute opens a second connection of its account while its game plays, as a player "
                        "with two windows (0.01 to 60; 0 or without the flag: never)")
    p.add_argument("--giveup-share", type=float,
                   help="the load client's `giveup-share`: the share (0 to 1) of the bots that leave whose first join is given up before it is in the world, "
                        "as a player who closes the game while it joins; they join again half a second to two seconds later. With --rejoin-rate")
    p.add_argument("--leave-at-handing", type=float,
                   help="the load client's `leave-at-handing`: the share (0 to 1) of a bot's handings on at which it takes the leave it has coming, within a "
                        "second of being handed on (0.25 gave about a hundred such leaves in twenty minutes of ninety bots, by the handings on of the "
                        "local soak of 2026-12-08). With --rejoin-rate")
    p.add_argument("--carried-ignore",
                   help="the load client's `carried-ignore`: items (a,b,c or `off`) left out when what a bot carries is compared across a leave: "
                        "the items of the payload's kit, which a server tops up as a load account joins")
    p.add_argument("--rejoin-at", choices=("default", "joined"), default="default",
                   help="where a bot that left joins again and a second window joins: `default`, the mesh's default server, as a player's game does; "
                        "`joined`, the server the bot was added to")
    p.add_argument("--threads", type=int, default=2)
    p.add_argument("--check-seconds", type=float, default=5.0, help="how long after the last wave to ask which of the bots are closed already")
    p.add_argument("--ground", action="store_true", help="the bots walk: no altitude and no clearance (a payload made with --ground)")
    p.add_argument("--altitude", help="the height the bots fly at (default: the payload's flyAtY), or off")
    p.add_argument("--activity", help="what the bots do besides moving, once added: role=share,... (the share of the bots given each role, "
                                      "1 in all at most) as the load client's `activity` takes it, or off")
    p.add_argument("--activity-rate", type=float, help="actions a bot a minute (`activity-rate`)")
    p.add_argument("--activity-apart", action="append", help="ROLE=RATE: that role at a rate of its own. The load client has one rate, so the role's share of the load clients "
                   "give all their bots that role at RATE, and the other clients share out the other roles at --activity-rate")
    p.add_argument("--beside", type=int, default=0, help="how many bots the load clients hold already, in play or on their way in, that are to stay "
                   "(a join in parts). The join adds nothing when they hold another number: a name joined twice puts itself out again and again")
    p.add_argument("--activity-flow", type=float, help="the share of the fluids a bot pours that it leaves to flow (`activity-flow`)")
    p.add_argument("--activity-points", action="append", help="role=x,y,z;x,y,z: places for a role's actions (`activity-points`); as often as needed")
    p.add_argument("--activity-points-file", action="append", help="a file `stage` wrote (<run>/stages/<name>.json): its points, by role")

    p = add("boxes", cmd_boxes)
    p.add_argument("--near", type=int, help="each load client's bots wander within so many blocks of the server they joined (a client a grid server); "
                                            "without it, the whole grid for every client")
    p.add_argument("--inset", type=int, default=24, help="blocks the bots keep from the grid's edge")

    p = add("botctl", cmd_botctl)
    p.add_argument("--sum", action="store_true", help="print only the sum of every key=number in the replies (a key ending _max: the most)")
    p.add_argument("--json", action="store_true", help="the sum once more as one JSON line")
    p.add_argument("--only", help="these load clients only, by name, comma-separated (generators.txt's first words)")
    p.add_argument("line", nargs="+")

    if "--self-test" in (sys.argv[1:] if argv is None else argv):
        sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
        import self_test
        sys.exit(self_test.main(["mesh"]))
    args = parser.parse_args(argv)
    args.function(args)


if __name__ == "__main__":
    main()
