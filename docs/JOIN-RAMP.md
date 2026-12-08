# join-ramp: new players joining at a set rate

`join-ramp/join-ramp.mjs` measures how many new players a second can join an
organization's game servers. Players arrive at a fixed rate, whatever the platform
answers, and each one does the whole join a game server on fleet sessions makes for a
player. Every step is timed.

It runs against the dev and test environments only. It refuses any other address.

## What a join is

For each new player, in order:

1. **Sign-in.** `mintManagedPlayerToken` with the organization's org token, for an
   external id nobody has seen, so the sign-in also creates the player. When the answer
   is `PLATFORM_BUSY` or `RATE_LIMITED`, the player waits the `retryAfterMs` it was told
   and tries again, sending `queueTicket` when the answer carried a place in the sign-in
   line.
2. **Actor record.** `createActor` with the player's app token, at the address the
   sign-in named.
3. **Reads.** `myTeams`, `myChannels`, `myContacts` and `userAppState` in one request.
4. **Carry.** The player's game server carries the player on its fleet session.
5. **Hub** (`--hub on`). The server shows the player's pass on its hub connection, then
   makes the first call to the player's hub, which places a hub for that player.

A simulated game server is one fleet session and one hub connection. Players are dealt
to the servers in turn, about 200 to a server.

## Run it

```bash
cd join-ramp && npm install
CK_ORG_TOKEN=... node join-ramp.mjs \
  --api https://<entry address>/graphql --app <app id> \
  --rate 25 --players 3000 --hub on --summary-file runs/r025/summary.json
```

The org token needs the scopes `players:mint` and `fleet:session`. It is read from the
environment and never printed. `JOIN_RAMP_SDK` names another CrowdyJS `dist` directory
when the run should use an SDK build other than the one installed here.

| Option | Default | Meaning |
|---|---|---|
| `--rate`, `--players` | required | Arrivals a second, and how many players arrive |
| `--hub on\|off` | `on` | Whether a join includes the hub step |
| `--servers` | one for each 200 players | Simulated game servers |
| `--workers` | one for each 25 a second, 8 at most | Client processes |
| `--give-up-s` | 900 | How long a player keeps trying |
| `--spread` | `off` | Which API instance each sign-in is sent to (below) |
| `--lb-cookies`, `--lb-names` | none | The balancer's cookie value of each instance in service, and a label for each |
| `--lb-urls` | none | For each of `--lb-cookies`, the instance's own address, or `-` to go through the balancer with the cookie |
| `--hub-pace` | 5 | Hub connections a second for the whole run; 0 for no pacing |
| `--hub-retries`, `--hub-retry-ms` | 3, 2000 | How often a refused hub connection is tried again, and how long apart |
| `--stall-signins`, `--stall-window-s`, `--stall-waiting` | 100, 30, 5000 | The stall rule (below); `--stall-waiting 0` switches it off |

## Which API instance a sign-in reaches

The balancer in front of the Application API keeps a client on one instance with a
cookie. A client that brings no cookie is kept on one instance by its network address.
A load client is one machine, so without help every sign-in of a run lands on the same
instance, and the run measures one instance however many the environment has.

`--spread` chooses what the run models. Every mode but `off` needs `--lb-cookies`: the
cookie value that pins a client to each instance in service, which the environment's
operator reads off the balancer.

| Mode | Where a sign-in goes | What it models |
|---|---|---|
| `off` | The entry address, no cookie | An organization whose game servers share one network address |
| `server` | Each simulated server holds one instance's cookie, the instances dealt in turn | Game servers whose calls are spread evenly over the instances |
| `addresses:K` | The servers stand behind K addresses, and each address is pinned to an instance drawn at random (`addresses:K:S` draws with seed S) | Game servers on a few fixed addresses, where chance decides how even the spread is |
| `player` | Each player is pinned to an instance drawn at random and keeps it for every try | Players' own machines, each with its own address |

Two limits of the model. `server` is even by construction, which real addresses do not
promise. And `player` models only where the sign-ins land: the run still signs players in
with the org token, where a player's own machine would sign in through an SDK with an
account or an assertion.

When the balancer cannot keep a client on some instance, `--lb-urls` names that instance's
own address and the run sends its sign-ins straight there, as the calls a player makes
after its sign-in already go. Those sign-ins do not pass through the balancer, and the
summary lists the instances asked that way.

The summary says which instance signed each player in and which instance refused each
try. With a cookie sent, that is the cookie's instance unless the balancer answers with
another. With none sent, it is the instance the balancer names in its `Set-Cookie`.

## Hub connections are paced

An execution host limits how fast one network address may open connections, and a run's
servers all connect from one machine. The run opens hub connections at `--hub-pace` a
second for all its workers together and tries a refused connection again. A run with 100
servers spends about 20 seconds on setup.

## What it writes

Beside `--summary-file`:

- `summary.json`: the time until every player was in, each step's latency, refusals by
  code, what the sign-in line told each player against the wait it had, tries a player,
  what each API instance signed in and refused, and the client's own processor time.
- `seconds.jsonl`: one row a second with the same counts.
- `refusals-w<worker>.jsonl`: one line for each refused sign-in:
  `[player, try, ms since the start, code, place, estimatedWaitMs, retryAfterMs, ms the answer took, instance]`.

Exit code 0 means every player joined. 1 means some did not, or a stop rule fired. 2
means setup failed.

## Stop rules

Each rule stops the arrivals. Players who are waiting give up at their next answer.

- More than a fifth of the answers in ten seconds are errors that name no wait (a
  network error, a timeout, a 5xx).
- More than 5% of the joins failed.
- **The stall rule.** Fewer than `--stall-signins` players signed in during
  `--stall-window-s` seconds while more than `--stall-waiting` waited throughout. The
  environment is refusing and not serving, and more arrivals only lengthen that.
- A file named `STOP` appears beside the summary file.

## What a run leaves behind

Its players (external ids `<prefix><n>`), their hubs until they idle out, and usage
rows. It closes its fleet sessions and hub connections, also when interrupted. Delete
the players afterwards with `deleteManagedPlayers`.

## Tests

`npm test` in `join-ramp/` runs `join-ramp-lib.test.mjs`: the spread modes, where a call
is sent, which instance answered, the stall rule, the pacing and the per-instance figures. They need no
network.
