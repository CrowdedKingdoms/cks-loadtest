"""One live pair, spoken to one step at a time.

The west server is already running and already reading a script file. This session appends a step, watches the log for
that step, and stops the caller when the step fails. It does not restart the server, and it does not print addresses.
"""

import re
import shlex
import subprocess
import time

ADDRESS = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

# Finds the one Java process that is reading a script file, and the log beside it. The command line can carry
# addresses, so the only thing that comes back is the two paths.
DISCOVER = r"""
import os, pathlib, re, sys
found = []
for entry in pathlib.Path("/proc").iterdir():
    if not entry.name.isdigit():
        continue
    try:
        raw = (entry / "cmdline").read_bytes()
        cwd = os.readlink(entry / "cwd")
    except OSError:
        continue
    text = raw.replace(b"\0", b" ").decode("utf-8", "replace")
    if "java" not in text:
        continue
    match = re.search(r"-Dcrowdedkingdoms\.server\.scriptFile=(\S+)", text)
    if not match:
        continue
    log = pathlib.Path(cwd) / "logs" / "latest.log"
    found.append((match.group(1), str(log)))
if len(found) != 1:
    print(len(found))
    sys.exit(1)
print(found[0][0])
print(found[0][1])
"""


class Failure(Exception):
    """A step failed. The run stops."""


def redact(text):
    return ADDRESS.sub("[address]", text)


class Session:
    def __init__(self, west, east, player):
        self.west = west
        self.east = east
        self.player = player
        self.script, self.log = self._discover()
        self.offset = self._size(self.log)
        self.pending = ""
        self.lines = []
        self.mark = 0

    def ssh(self, command, timeout=60, data=None):
        result = subprocess.run(
            ["tailscale", "ssh", f"ubuntu@{self.west}", command],
            capture_output=True,
            timeout=timeout,
            input=None if data is None else data.encode(),
        )
        if result.returncode != 0:
            said = (result.stderr or result.stdout).decode(errors="replace").strip()
            raise Failure(redact(said[-300:] or f"ssh exited {result.returncode}"))
        return result.stdout

    def _discover(self):
        out = self.ssh("sudo -n python3 -", timeout=30, data=DISCOVER).decode(errors="replace").splitlines()
        if len(out) != 2:
            raise Failure("the west server is not reading exactly one script file, so nothing was sent")
        script, log = out
        if not script.startswith("/") or not log.startswith("/"):
            raise Failure("the west server's script file was not found, so nothing was sent")
        return script, log

    def _size(self, path):
        return int(self.ssh(f"stat -c %s {shlex.quote(path)}").decode().strip())

    def pull(self):
        chunk = self.ssh(f"tail -c +{self.offset + 1} {shlex.quote(self.log)} | head -c 2000000")
        if not chunk:
            return
        self.offset += len(chunk)
        self.pending += chunk.decode(errors="replace")
        parts = self.pending.split("\n")
        self.pending = parts.pop()
        self.lines.extend(parts)

    def step(self, line):
        """Append one step. Raise if the server reports that step failed. Do not send another after that."""
        self.ssh(f"cat >> {shlex.quote(self.script)}", data=line + "\n")
        ack = self.wait(
            lambda text: f"Server script: {line}" in text and not text.rstrip().endswith("failed"),
            40,
            f"the server did not run: {line}",
        )
        if " failed" in ack:
            raise Failure(f"failed: {line}")
        deadline = time.time() + 2
        while time.time() < deadline:
            self.pull()
            for text in self.lines[self.mark:]:
                if f"Server script: {line}" in text and text.rstrip().endswith("failed"):
                    raise Failure(f"failed: {line}")
            time.sleep(0.2)

    def wait(self, predicate, timeout, description):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.pull()
            while self.mark < len(self.lines):
                text = self.lines[self.mark]
                self.mark += 1
                if predicate(text):
                    return text
            time.sleep(0.4)
        raise Failure(description)

    def hotbar(self, name, index, timeout, settle=2.0):
        """The last item the server reported in that hotbar slot, after the reports go quiet."""
        needle = f"Headless client {name}: hotbar {index} "
        deadline = time.time() + timeout
        found = None
        changed = None
        while time.time() < deadline:
            self.pull()
            while self.mark < len(self.lines):
                text = self.lines[self.mark]
                self.mark += 1
                if needle in text:
                    found = text.split()[-1]
                    changed = time.time()
            if found is not None and changed is not None and time.time() - changed >= settle:
                return found
            time.sleep(0.4)
        if found is not None:
            return found
        raise Failure(f"timed out waiting for hotbar {index}")
