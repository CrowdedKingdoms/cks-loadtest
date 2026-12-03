#!/usr/bin/env python3
"""names.py STATE...: every machine of the state files asked its own name over its tailnet address: all there, each address once, each name its own."""
import json, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
vms = [vm for path in sys.argv[1:] for vm in json.load(open(path))["vms"]]
def ask(vm):
    try:
        return vm["name"], subprocess.run(["tailscale", "ssh", f"ubuntu@{vm.get('tailnetIp')}", "hostname; nproc; systemctl is-active apt-daily-upgrade.service"], capture_output=True, text=True, timeout=60).stdout.split()
    except Exception as error:  # noqa: BLE001
        return vm["name"], [f"unread:{error}"]
with ThreadPoolExecutor(32) as pool:
    rows = list(pool.map(ask, vms))
wrong = [(name, out) for name, out in rows if not out or out[0] != name]
print(f"{len(vms)} machines, {len({vm.get('tailnetIp') for vm in vms})} tailnet addresses, {sum(1 for vm in vms if vm.get('status') == 'ACTIVE')} ACTIVE, {sum(1 for _, out in rows if out and out[0] not in ('',) and len(out) > 1)} answered, "
      f"{len(wrong)} whose name is not their own; upgrade run now: {sum(1 for _, out in rows if len(out) > 2 and out[2] == 'activating')} activating")
for name, out in wrong[:10]:
    print("  WRONG", name, out)
