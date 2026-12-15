#!/usr/bin/env python3
"""Counts or deletes an organization's managed players made in a window of time: the players a load test made by
joining with external ids nobody had signed in with.

    managed_players.py count  --secrets-env <file> --org <id> --since 2026-11-25T23:10:00Z [--until ...]
    managed_players.py delete --secrets-env <file> --org <id> --since 2026-11-25T23:10:00Z [--until ...] --tier dev --yes

The secrets file is the mesh's (CROWDY_API_ORIGIN, CROWDY_ORG_TOKEN with players:manage); the token is never
printed. `managedPlayers` lists every player of the token's organization, a page of 200 at a time; this keeps the
ones whose createdAt falls in the window.

**It counts and deletes on dev only.** Before any call, the secrets file's API origin is placed on a tier by the same
rule as a payload's (mesh.py: read_secrets and place_origin, "Another tier" in the README): dev's is taken; test's and
production's are refused whatever is passed, and so is any host that cannot be placed. --allow-loopback-origin takes
a CK on this machine, which is on no tier. Every request is checked again where it is made (`post`), so a caller of
`delete_bulk` with an origin of its own is held to the same rule. A delete says first which tier and which
organization it is about to act on and how many players, and needs --tier, which must be that tier, and --yes.

`delete` sends them to `deleteManagedPlayers(input: { orgId, externalIds })`, up to 100 a call (--batch), one call
after another. The answer names each id DELETED, NOT_FOUND (already gone: a call is safe to send again) or
LEGAL_HOLD (kept as it was), and those are counted. When the API says it is busy (PLATFORM_BUSY) it has deleted
nothing of that call and names a wait, extensions.retryAfterMs: this waits that long and sends the same call again.
An API without the bulk mutation (before Application API v2.90.0) is asked `deleteManagedPlayer` for each player
instead, a few at a time and no faster than --single-rate a second, as this did before; --single asks for that.

An organization holds 100,000 players at most, and a deleted player is an erasure record on the tier: delete what a
test made, and nothing else.
"""
import argparse
import concurrent.futures
import datetime
import json
import sys
import http.client
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mesh  # noqa: E402

LIST = "query($o: BigInt!, $a: String) { managedPlayers(orgId: $o, first: 200, after: $a) { players { externalId createdAt } nextCursor } }"
DELETE = "mutation($o: BigInt!, $e: String!) { deleteManagedPlayer(orgId: $o, externalId: $e) }"
BULK = ("mutation($i: DeleteManagedPlayersInput!) { deleteManagedPlayers(input: $i) "
        "{ deleted notFound held players { externalId outcome } } }")
BATCH_MAX = 100
OUTCOMES = ("DELETED", "NOT_FOUND", "LEGAL_HOLD")


class Busy(RuntimeError):
    """The API stayed busy through every try."""


class NoBulk(RuntimeError):
    """This API has no deleteManagedPlayers."""


# The two values this tool uses of a secrets file: where the API is, and the org token that is its bearer.
USED = ("CROWDY_API_ORIGIN", "CROWDY_ORG_TOKEN")


def secrets(path):
    """{CROWDY_API_ORIGIN, CROWDY_ORG_TOKEN} of a secrets file, each when the file has it. The file's other values
    are not kept. The token is the bearer of the calls and goes nowhere else: it is not printed, logged, put in an
    error or written to a file."""
    out = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if key.strip() in USED:
                out[key.strip()] = value.strip().strip("'\"")
    return out


def placed(origin, where="the API origin", loopback=False, target_tier=mesh.PAYLOAD_TIER):
    """Which tier an API origin is on, by the rule a payload is held to (mesh.place_origin): {"host", "tier"} for
    `target_tier` (dev by default; test when explicitly requested; production is NEVER allowed); with `loopback`,
    {"host", "tier": None, "loopback": True} for a CK on this machine."""
    return mesh.place_origin(origin, where, loopback, loopback, target_tier=target_tier)


def tier_name(place):
    """A placed origin's tier as it is said and as --tier names it: `dev`, `test`, or `loopback` for a CK on this machine."""
    return place["tier"] or "loopback"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is not followed: the request that would follow it carries the bearer to whatever address the
    answer names, and that address has not been placed on a tier."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def post(origin, token, document, variables, loopback=False, target_tier=mesh.PAYLOAD_TIER):
    """One GraphQL request to the API at `origin`, which is placed on a tier first (`placed`): a request to an
    origin that is not `target_tier`'s (dev or test; production is never allowed) or, with `loopback`, this machine's
    is never made. An error's words are the API's own or name what went wrong; they never hold the token."""
    placed(origin, loopback=loopback, target_tier=target_tier)
    try:
        request = urllib.request.Request(origin.rstrip("/") + "/graphql", data=json.dumps({"query": document, "variables": variables}).encode(),
                                         headers={"content-type": "application/json", "authorization": "Bearer " + token})
        with OPENER.open(request, timeout=60) as reply:
            body = reply.read()
    except urllib.error.HTTPError as e:
        # The API's own errors, when the answer holds them; else the status (a redirect that was not followed, a
        # gateway's page): an answer that is not 200 is never taken for one that went through.
        try:
            said = json.loads(e.read() or b"{}")
        except ValueError:
            said = None
        return said if isinstance(said, dict) and said.get("errors") else {"errors": [{"message": f"HTTP {e.code}"}]}
    except OSError as e:
        return {"errors": [{"message": str(e)}]}
    except (ValueError, http.client.HTTPException) as e:
        # What a request cannot carry (a character in a header, say) is named by its kind: the words of such an
        # error can hold the header itself.
        return {"errors": [{"message": f"the request could not be made ({type(e).__name__})"}]}
    try:
        return json.loads(body)
    except ValueError:
        return {"errors": [{"message": "the API's answer was not JSON"}]}


def wait_named(extensions):
    """How long the API asked to be left alone, in seconds: its retryAfterMs, within a quarter of a second and 30 s;
    a second and a half when it named none."""
    return min(30.0, max(0.25, (extensions.get("retryAfterMs") or 1500) / 1000))


def asked(origin, token, document, variables, tries=8, sleep=time.sleep, waited=None, loopback=False, target_tier=mesh.PAYLOAD_TIER):
    """The reply's data, waiting as long as the API says when it is busy. `waited` (a list) is given each wait."""
    for _ in range(tries):
        reply = post(origin, token, document, variables, loopback, target_tier=target_tier)
        errors = reply.get("errors")
        if not errors:
            return reply.get("data") or {}
        extensions = errors[0].get("extensions") or {}
        if extensions.get("code") in ("PLATFORM_BUSY", "RATE_LIMITED") or extensions.get("retryAfterMs"):
            seconds = wait_named(extensions)
            if waited is not None:
                waited.append(seconds)
            sleep(seconds)
            continue
        message = errors[0].get("message", "")
        if "deleteManagedPlayers" in document and ("deleteManagedPlayers" in message or "DeleteManagedPlayersInput" in message) and (
                extensions.get("code") == "GRAPHQL_VALIDATION_FAILED" or "Cannot query field" in message or "Unknown type" in message):
            raise NoBulk(message[:200])
        raise RuntimeError(f"{extensions.get('code', 'ERROR')}: {message[:200]}")
    raise Busy("the API stayed busy")


def when(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def made_in(origin, token, org, since, until, loopback=False, target_tier=mesh.PAYLOAD_TIER):
    out, total, cursor = [], 0, None
    while True:
        page = asked(origin, token, LIST, {"o": org, "a": cursor}, loopback=loopback, target_tier=target_tier)["managedPlayers"]
        for player in page["players"]:
            total += 1
            made = when(player["createdAt"])
            if since <= made <= until:
                out.append(player["externalId"])
        cursor = page.get("nextCursor")
        if not cursor:
            return out, total


def about_to(place, org, count):
    """The line a delete says before its first call: the tier, the organization and how many players."""
    return f"deleting {count} managed player(s) of organization {org} on {tier_name(place)} ({place['host']})"


def delete_bulk(origin, token, org, ids, batch=BATCH_MAX, rate=100.0, tries=40, sleep=time.sleep, say=print, loopback=False, target_tier=mesh.PAYLOAD_TIER):
    """Deletes ids through deleteManagedPlayers, `batch` a call, one call after another and no faster than `rate`
    players a second. Returns the counts: DELETED, NOT_FOUND, LEGAL_HOLD, failed (ids of calls that did not go
    through), calls, waits and waitedSeconds (what PLATFORM_BUSY cost). Raises NoBulk, having deleted nothing, when
    the API has no such mutation; raises mesh.Refused, having made no call, when the origin does not match `target_tier`
    (dev or test; production is always refused). Its first line, to `say`, is the tier, the organization and the count."""
    say(about_to(placed(origin, loopback=loopback, target_tier=target_tier), org, len(ids)))
    state = {"DELETED": 0, "NOT_FOUND": 0, "LEGAL_HOLD": 0, "failed": 0, "calls": 0, "waits": 0, "waitedSeconds": 0.0, "held": []}
    batch = max(1, min(BATCH_MAX, batch))
    try:
        for at in range(0, len(ids), batch):
            part = ids[at:at + batch]
            started = time.time()
            waited = []
            try:
                data = asked(origin, token, BULK, {"i": {"orgId": org, "externalIds": part}}, tries=tries, sleep=sleep, waited=waited, loopback=loopback, target_tier=target_tier)
            except NoBulk:
                if not state["calls"]:
                    raise
                state["failed"] += len(part)
                say("  the API answered the bulk delete before and now says it has none")
                data = None
            except RuntimeError as e:
                state["failed"] += len(part)
                if state["failed"] <= 3 * batch:
                    say(f"  a call of {len(part)} did not go through: {e}")
                data = None
            state["calls"] += 1
            state["waits"] += len(waited)
            state["waitedSeconds"] += sum(waited)
            if data is not None:
                answer = data.get("deleteManagedPlayers") or {}
                seen = 0
                for player in answer.get("players") or []:
                    outcome = player.get("outcome")
                    if outcome in OUTCOMES:
                        state[outcome] += 1
                        seen += 1
                        if outcome == "LEGAL_HOLD":
                            state["held"].append(player.get("externalId"))
                # An id sent twice is answered once; an id not answered at all was not deleted as far as this knows.
                state["failed"] += max(0, len(set(part)) - seen)
            done = at + len(part)
            if state["calls"] % 5 == 0 or done == len(ids):
                say(f"  {state['DELETED']} deleted, {state['NOT_FOUND']} already gone, {state['LEGAL_HOLD']} held, {state['failed']} failed of {len(ids)}"
                    + (f"; waited {state['waitedSeconds']:.1f} s in {state['waits']} wait(s) the API named" if state["waits"] else ""))
            if rate > 0 and done < len(ids):
                spare = len(part) / rate - (time.time() - started)
                if spare > 0:
                    sleep(spare)
    except KeyboardInterrupt:
        state["stopped"] = True
    return state


def delete_single(origin, token, org, ids, rate=10.0, say=print, loopback=False, target_tier=mesh.PAYLOAD_TIER):
    """One deleteManagedPlayer a player, four at a time, no faster than `rate` a second: for an API without the bulk
    mutation. Returns the same counts as delete_bulk, says the same first line, and is held to the same origins."""
    say(about_to(placed(origin, loopback=loopback, target_tier=target_tier), org, len(ids)))
    lock, state = threading.Lock(), {"next": time.time(), "DELETED": 0, "NOT_FOUND": 0, "LEGAL_HOLD": 0, "failed": 0, "calls": 0, "held": []}

    def delete(external_id):
        with lock:
            wait = state["next"] - time.time()
            state["next"] = max(state["next"], time.time()) + 1.0 / rate
        if wait > 0:
            time.sleep(wait)
        try:
            ok = asked(origin, token, DELETE, {"o": org, "e": external_id}, loopback=loopback, target_tier=target_tier).get("deleteManagedPlayer")
        except RuntimeError as e:
            ok = False
            with lock:
                if state["failed"] < 3:
                    say(f"  {e}")
        with lock:
            state["calls"] += 1
            state["DELETED" if ok else "failed"] += 1
            if (state["DELETED"] + state["failed"]) % 200 == 0:
                say(f"  {state['DELETED']} deleted, {state['failed']} failed of {len(ids)}")

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    try:
        list(pool.map(delete, ids))
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        state["stopped"] = True
        return state
    pool.shutdown()
    return state


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["count", "delete"])
    p.add_argument("--secrets-env")
    p.add_argument("--org", help="the organization's id")
    p.add_argument("--since", help="players made at or after this (UTC, ISO 8601)")
    p.add_argument("--until", help="and at or before this (default: now)")
    p.add_argument("--batch", type=int, default=BATCH_MAX, help="players a bulk call, 1 to 100")
    p.add_argument("--rate", type=float, default=100.0, help="bulk: players a second at most (0: only the waits the API names)")
    p.add_argument("--single", action="store_true", help="one deleteManagedPlayer a player, as before the bulk mutation")
    p.add_argument("--single-rate", type=float, default=10.0, help="one at a time: deletions a second at most")
    p.add_argument("--yes", action="store_true", help="delete: really")
    p.add_argument("--tier", help="delete: the tier the players are deleted on. It must be the tier the secrets file's API origin is on "
                                  "(dev; `loopback` for a CK on this machine), which the count names first")
    p.add_argument("--allow-loopback-origin", action="store_true",
                   help="a CK on this machine: take a secrets file whose CROWDY_API_ORIGIN is localhost or a loopback address, which is on no "
                        "tier. It takes no other address: test's and production's are refused whatever is passed")
    if "--self-test" in (sys.argv[1:] if argv is None else argv):
        sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
        import self_test
        return self_test.main(["managed_players"])
    args = p.parse_args(argv)
    for name in ("secrets_env", "org", "since"):
        if not getattr(args, name):
            p.error(f"--{name.replace('_', '-')} is required")
    if not 1 <= args.batch <= BATCH_MAX:
        p.error(f"--batch is 1 to {BATCH_MAX}")
    # Which tier this is about, before any call: the file's origin as a payload reads it, placed by a payload's rule.
    loopback = args.allow_loopback_origin
    target_tier = args.tier if args.tier in mesh.ALLOWED_TIERS else mesh.PAYLOAD_TIER
    try:
        origin = mesh.read_secrets(args.secrets_env)["origin"]
        host = mesh.origin_host(origin) if origin else None
        actual_tier = mesh.TIER_HOSTS.get(host) if host else None
        if args.tier == "test" and actual_tier == "dev":
            print(f"managed_players: REFUSED: --tier {args.tier} was asked, and {args.secrets_env} points at {host}, which is {actual_tier}. Nothing was "
                  "read or deleted. Check which tier's secrets file this is", file=sys.stderr)
            return 3
        place = placed(origin, args.secrets_env, loopback, target_tier=target_tier)
    except mesh.Refused as e:
        print(f"managed_players: REFUSED: {e}", file=sys.stderr)
        return 3
    if args.tier is not None and args.tier not in (*mesh.ALLOWED_TIERS, "loopback"):
        print(f"managed_players: REFUSED: --tier {args.tier} is forbidden (only dev, test, or loopback allowed; never production)", file=sys.stderr)
        return 3
    token = secrets(args.secrets_env).get("CROWDY_ORG_TOKEN")
    if not token:
        print(f"managed_players: {args.secrets_env} has no CROWDY_ORG_TOKEN", file=sys.stderr)
        return 3
    tier = tier_name(place)
    if args.tier is not None and args.tier != tier:
        print(f"managed_players: REFUSED: --tier {args.tier} was asked, and {args.secrets_env} points at {place['host']}, which is {tier}. Nothing was "
              "read or deleted. Check which tier's secrets file this is", file=sys.stderr)
        return 3
    since = when(args.since)
    until = when(args.until) if args.until else datetime.datetime.now(datetime.timezone.utc)
    ids, total = made_in(origin, token, args.org, since, until, loopback, target_tier=target_tier)
    print(f"on {tier} ({place['host']}), organization {args.org}: {len(ids)} of the organization's {total} managed players were made from "
          f"{since.isoformat()} to {until.isoformat()}", flush=True)
    if args.command == "count":
        return 0
    if args.tier is None or not args.yes:
        print(f"delete: nothing was deleted. To delete these {len(ids)} player(s) of organization {args.org} on {tier}, pass "
              + " and ".join(flag for flag, missing in ((f"--tier {tier}", args.tier is None), ("--yes", not args.yes)) if missing))
        return 2

    def say(text):
        print(text, flush=True)

    state = None
    if not args.single:
        try:
            state = delete_bulk(origin, token, args.org, ids, batch=args.batch, rate=args.rate, say=say, loopback=loopback, target_tier=target_tier)
        except NoBulk:
            say("this API has no deleteManagedPlayers; deleting one player a call")
    if state is None:
        state = delete_single(origin, token, args.org, ids, rate=args.single_rate, say=say, loopback=loopback, target_tier=target_tier)
    # A run that is stopped still says how far it got: the count is what the next run's --since and --until need.
    line = f"deleted {state['DELETED']}, already gone {state['NOT_FOUND']}, held {state['LEGAL_HOLD']}, failed {state['failed']} of {len(ids)} in {state['calls']} call(s)"
    if state.get("stopped"):
        say("stopped: " + line)
        return 130
    say(line)
    if state["LEGAL_HOLD"]:
        say(f"{state['LEGAL_HOLD']} player(s) are under a legal hold and were kept as they were; `count` still counts them")
    return 0 if state["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
