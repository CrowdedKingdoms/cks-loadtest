#!/usr/bin/env node
// join-ramp: NEW players join an organization's game servers at a set rate, each doing the
// whole join a server on fleet sessions makes for a player, and every step is timed.
//
//   CK_ORG_TOKEN=... node join-ramp.mjs --api <graphql url> --app <app id> --rate 25 --players 3000
//        [--hub on|off] [--servers N] [--workers N] [--prefix jr-<run>-] [--hold-s 30]
//        [--give-up-s 900] [--summary-file F]      (seconds.jsonl and refusals-w<k>.jsonl beside F)
//        [--spread off|server|player|addresses:K[:seed]] [--lb-cookies v1,v2,..] [--lb-names n1,n2,..]
//        [--lb-urls -,-,https://<instance 3>/graphql,..]
//        [--hub-pace 5] [--hub-retries 3] [--hub-retry-ms 2000]
//        [--stall-signins 100] [--stall-window-s 30] [--stall-waiting 5000]
//
// A join, for player n, who arrives at t0 + n / rate (an open loop: arrivals do not slow down
// because the tier did):
//   1. signin  mintManagedPlayerToken with the org token, for an external id nobody has seen:
//              the first sign-in writes the player. Answered PLATFORM_BUSY or RATE_LIMITED, the
//              player waits the `retryAfterMs` it was told (1.5 s when none was told) and never
//              less, and tries again with `queueTicket` when the answer carried a place.
//   2. actor   createActor, with the player's app token, at the address the sign-in named.
//   3. reads   myTeams, myChannels, myContacts and userAppState in one request, the same way.
//   4. carry   FLEET_CARRY on the fleet session of the server the player joined (CrowdyJS's
//              FleetSession: its pacing, its re-sends, its proof).
//   5. hub     (--hub on) the player's pass shown on the server's hub connection (vouch), then
//              the first call to the player's hub, keyed by the player's user id, which places
//              a hub instance for that player. `--hub off` runs the same plan without this step.
// A "server" here is one fleet session and one hub connection, as a game server holds; players
// are dealt to the servers in turn, about 200 each (--servers).
//
// WHICH API INSTANCE A SIGN-IN REACHES (--spread; join-ramp-lib.mjs says what each mode models).
// The balancer in front of the Application API keeps a client on one instance with a cookie
// and pins a client that brings none by its network address. A load client is one address, so
// without help every sign-in lands on one instance. `--lb-cookies` are the balancer's cookie
// values of the instances in service (the operator reads them off the balancer); with them
// the run sends each sign-in to the instance its mode chooses. `off` sends no cookie.
// `--lb-urls` names, for the instances the balancer cannot pin a client to, the instance's
// own address (`-` for the others): a sign-in for such an instance goes straight to it, as
// the calls a player makes after its sign-in do. That skips the balancer for those sign-ins.
//
// HUB CONNECTIONS ARE PACED (--hub-pace, 5 a second for the whole run) and one that is
// refused is tried again (--hub-retries): an execution host limits how fast one network
// address may open connections, and a run's servers all connect from one machine.
//
// It prints, for every second (seconds.jsonl): arrivals offered and started, joins completed
// end to end, each step's latency (median, p95, p99, max), refusals by step and code
// (PLATFORM_BUSY with a place and without), how many players wait in the line and their
// places, what each API instance signed in and refused, and this client's own processor
// time. Every refused sign-in is a line of refusals-w<worker>.jsonl:
//   [player, try, ms since t0, code, place, estimatedWaitMs, retryAfterMs, ms the answer took, instance]
// The summary (stdout, and --summary-file) adds the time until every player was in, the wait
// each player was first told and was told in all against the wait it had, tries a player, and
// what each instance did. Exit 0: every player joined. 1: some did not, or a stop rule fired.
// 2: setup failed.
//
// STOP RULES (each stops the arrivals; waiting players give up at their next answer):
//   - more than a fifth of the answers in 10 s are errors that name no wait;
//   - more than 5 % of the joins failed;
//   - the stall rule: fewer than --stall-signins sign-ins in --stall-window-s seconds with more
//     than --stall-waiting players waiting throughout (--stall-waiting 0 switches it off);
//   - the file STOP beside the summary file.
//
// The org token is read from the environment only and never printed. The run leaves its
// players (external ids <prefix><n>), their hubs until they idle out, and usage rows; it
// closes its fleet sessions and hub connections, also on SIGINT and SIGTERM.
import { fork } from 'node:child_process';
import { createHash } from 'node:crypto';
import { appendFileSync, existsSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { monitorEventLoopDelay } from 'node:perf_hooks';
import { fileURLToPath, pathToFileURL } from 'node:url';
import {
  answeredBy, dist, hubSlot, instanceFor, instanceForServer, labelOf, parseSpread, perInstance, pct, routeFor, stalled,
} from './join-ramp-lib.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
// The SDK: JOIN_RAMP_SDK names CrowdyJS's dist directory; else this folder's own install.
const SDK = process.env.JOIN_RAMP_SDK
  || [join(HERE, 'node_modules', '@crowdedkingdoms', 'crowdyjs', 'dist'), join(HERE, 'sdk', 'node_modules', '@crowdedkingdoms', 'crowdyjs', 'dist')].find((d) => existsSync(d))
  || join(HERE, 'node_modules', '@crowdedkingdoms', 'crowdyjs', 'dist');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const STEPS = ['signin_call', 'signin_refused', 'signin_wait', 'actor', 'reads', 'carry', 'vouch', 'hub', 'join'];
const list = (v) => String(v ?? '').split(',').map((s) => s.trim()).filter(Boolean);

function parseArgs(argv) {
  const a = { hub: 'on', holdS: 30, giveUpS: 900, worker: -1, spreadText: 'off', lbCookies: [], lbNames: [], lbUrls: [], lbCookieName: 'cks_ga',
    hubPace: 5, hubRetries: 3, hubRetryMs: 2000, stallSignIns: 100, stallWindowS: 30, stallWaiting: 5000, setupT0: 0 };
  for (let i = 0; i < argv.length; i += 1) {
    const k = argv[i]; const v = () => argv[++i];
    if (k === '--api') a.api = v(); else if (k === '--app') a.app = v();
    else if (k === '--rate') a.rate = Number(v()); else if (k === '--players') a.players = Number(v());
    else if (k === '--hub') a.hub = v(); else if (k === '--servers') a.servers = Number(v());
    else if (k === '--workers') a.workers = Number(v()); else if (k === '--prefix') a.prefix = v();
    else if (k === '--hold-s') a.holdS = Number(v()); else if (k === '--give-up-s') a.giveUpS = Number(v());
    else if (k === '--summary-file') a.summaryFile = v(); else if (k === '--worker') a.worker = Number(v());
    else if (k === '--hub-type') a.hubType = v(); else if (k === '--hub-method') a.hubMethod = v();
    else if (k === '--spread') a.spreadText = v(); else if (k === '--lb-cookies') a.lbCookies = list(v());
    else if (k === '--lb-names') a.lbNames = list(v()); else if (k === '--lb-cookie-name') a.lbCookieName = v();
    else if (k === '--lb-urls') a.lbUrls = list(v()).map((u) => (u === '-' ? null : u));
    else if (k === '--hub-pace') a.hubPace = Number(v()); else if (k === '--hub-retries') a.hubRetries = Number(v());
    else if (k === '--hub-retry-ms') a.hubRetryMs = Number(v());
    else if (k === '--stall-signins') a.stallSignIns = Number(v()); else if (k === '--stall-window-s') a.stallWindowS = Number(v());
    else if (k === '--stall-waiting') a.stallWaiting = Number(v()); else if (k === '--setup-t0') a.setupT0 = Number(v());
    else { console.error(`unknown option ${k}`); process.exit(2); }
  }
  if (!a.api || !a.app || !(a.rate > 0) || !(a.players >= 1)) { console.error('needs --api --app --rate --players'); process.exit(2); }
  if (!['on', 'off'].includes(a.hub)) { console.error('--hub is on or off'); process.exit(2); }
  try { a.spread = parseSpread(a.spreadText); } catch (e) { console.error(e.message); process.exit(2); }
  if (a.spread.mode !== 'off' && a.lbCookies.length < 1) { console.error(`--spread ${a.spreadText} needs --lb-cookies: the balancer's cookie value of each instance in service`); process.exit(2); }
  if (a.lbCookies.some((c) => !/^[A-Za-z0-9._-]{1,64}$/.test(c))) { console.error('--lb-cookies: letters, digits, dot, dash and underscore'); process.exit(2); }
  if (!/^[A-Za-z0-9_]{1,32}$/.test(a.lbCookieName)) { console.error('--lb-cookie-name: letters, digits and underscore'); process.exit(2); }
  const host = new URL(a.api).hostname;
  if (!/\.(dev|test)\.crowdedkingdoms\.com$/.test(host) && !['127.0.0.1', 'localhost'].includes(host)) {
    console.error('this never runs against production: --api must be a dev or test address'); process.exit(2);
  }
  a.estate = host.split('.').slice(1).join('.');
  for (const u of a.lbUrls) {
    if (u === null) continue;
    let ok = false;
    try { const p = new URL(u); ok = p.protocol === 'https:' && p.hostname.endsWith(`.${a.estate}`); } catch { /* refused below */ }
    if (!ok) { console.error('--lb-urls: https addresses inside the --api address\'s own environment, or - for none'); process.exit(2); }
  }
  if (a.lbUrls.length && a.lbUrls.length !== a.lbCookies.length) { console.error('--lb-urls names one entry for each of --lb-cookies'); process.exit(2); }
  a.servers ??= Math.max(1, Math.ceil(a.players / 200));
  a.workers ??= Math.min(8, Math.max(1, Math.ceil(a.rate / 25)));
  a.workers = Math.min(a.workers, a.servers);
  a.prefix ??= `jr-${Date.now().toString(36)}-`;
  a.hubType ??= 'player'; a.hubMethod ??= 'info';
  return a;
}

// ───────────────────────────────────────── a worker ─────────────────────────────────────────
async function worker(a) {
  const ORG_TOKEN = process.env.CK_ORG_TOKEN;
  const { FleetSession } = await import(pathToFileURL(join(SDK, 'fleet', 'index.js')).href);
  const { ExecConnection } = a.hub === 'on' ? await import(pathToFileURL(join(SDK, 'index.js')).href) : {};
  const eld = monitorEventLoopDelay({ resolution: 10 }); eld.enable();
  const W = a.workers; const me = a.worker;
  const C = a.lbCookies.length;
  const label = (value) => labelOf(value, a.lbCookies, a.lbNames);
  const refusalsFile = a.summaryFile ? join(dirname(a.summaryFile), `refusals-w${me}.jsonl`) : null;

  /** One GraphQL request. `cookie` is the balancer's cookie value to send, or null for none. */
  async function gql(url, query, variables, token, cookie = null) {
    const t = performance.now();
    try {
      const res = await fetch(url, {
        method: 'POST', signal: AbortSignal.timeout(30_000),
        headers: { 'content-type': 'application/json', authorization: `Bearer ${token}`, ...(cookie ? { cookie: `${a.lbCookieName}=${cookie}` } : {}) },
        body: JSON.stringify({ query, variables }),
      });
      const inst = answeredBy(res.headers.getSetCookie?.(), cookie, a.lbCookieName);
      const body = await res.json();
      const ms = performance.now() - t;
      if (body.errors?.length) {
        const x = body.errors[0].extensions ?? {};
        return { ms, inst, error: { code: x.code ?? `HTTP_${res.status}`, retryAfterMs: x.retryAfterMs, queue: x.queue ?? null } };
      }
      return { ms, inst, data: body.data };
    } catch (e) {
      return { ms: performance.now() - t, inst: null, error: { code: e?.name === 'TimeoutError' ? 'CLIENT_TIMEOUT' : 'NETWORK' } };
    }
  }
  const BUSY = new Set(['PLATFORM_BUSY', 'RATE_LIMITED', 'NETWORK', 'CLIENT_TIMEOUT']);

  // The second being filled, and what the run has counted.
  const fresh = () => ({ offered: 0, started: 0, lagMaxMs: 0, signedIn: 0, joined: 0, failed: 0, lat: Object.fromEntries(STEPS.map((s) => [s, []])), refusals: {}, byInst: {}, refusalLines: [] });
  const now = { sec: fresh() };
  const cur = () => now.sec;
  const lat = (step, ms) => cur().lat[step].push(ms);
  const refuse = (key) => { cur().refusals[key] = (cur().refusals[key] ?? 0) + 1; };
  const inst = (value, served) => { const b = (cur().byInst[label(value)] ??= [0, 0]); b[served ? 0 : 1] += 1; };
  const waiting = new Map(); // player n -> last place told (null when none)
  const inflight = { signin: 0, actor: 0, reads: 0, carry: 0, hub: 0 };
  const carries = {};
  const records = [];
  let stopping = false;
  let t0 = 0;

  // ── the servers this worker holds: a fleet session and a hub connection each ──
  const servers = [];
  const setup = { sessionOpenMs: [], sessionConnectMs: [], hubConnectMs: [], busy: 0, hubRetries: 0, hubRefusals: {} };
  /** Where a call for instance `i` goes: its own address when one was given, else the entry address with its cookie. */
  const routeTo = (i) => routeFor(i, a.api, a.lbCookies, a.lbUrls);
  const routeOfServer = (index) => routeTo(instanceForServer(a.spread, C, index));
  async function must(what, query, variables, route) {
    for (let i = 0; ; i += 1) {
      const r = await gql(route.url, query, variables, ORG_TOKEN, route.cookie);
      if (r.data) return r;
      if (BUSY.has(r.error.code) && i < 20) { setup.busy += 1; await sleep(Math.min(30_000, r.error.retryAfterMs ?? 1500)); continue; }
      throw new Error(`${what}: ${r.error.code}`);
    }
  }
  async function openHub(server) {
    // Paced for the whole run: this server's turn comes at its own instant, whichever worker holds it.
    const due = hubSlot(a.setupT0 || Date.now(), server.index, a.hubPace) - Date.now();
    if (due > 0) await sleep(due);
    const t = performance.now();
    for (let attempt = 0; ; attempt += 1) {
      // A connect token opens one socket and lasts a minute: a new one for each try.
      const r = await must('execConnectAsServer', 'mutation($a:BigInt!){ execConnectAsServer(appId:$a){ gatewayUrl token host } }', { a: a.app }, server.route);
      const e = r.data.execConnectAsServer;
      const u = new URL(e.gatewayUrl);
      if (u.protocol !== 'wss:' || !u.hostname.endsWith(`.${a.estate}`)) throw new Error('execConnectAsServer named a gateway outside the tier');
      try {
        server.hub = await ExecConnection.openAsServer(e.gatewayUrl, e.token, { callTimeoutMs: 30_000 });
        server.hubHost = u.hostname.split('.')[0];
        break;
      } catch (err) {
        const why = String(err?.message ?? err).replace(/wss:\/\/\S+/g, u.hostname.split('.')[0]).slice(0, 80);
        setup.hubRefusals[why] = (setup.hubRefusals[why] ?? 0) + 1;
        if (attempt >= a.hubRetries) throw err;
        setup.hubRetries += 1;
        await sleep(a.hubRetryMs);
      }
    }
    setup.hubConnectMs.push(performance.now() - t);
  }
  for (let s = me; s < a.servers; s += W) {
    const server = { index: s, fleet: null, hub: null, hubHost: null, grant: null, route: routeOfServer(s) };
    const t = performance.now();
    const r = await must('openFleetSession', 'mutation($i:OpenFleetSessionInput!){ openFleetSession(input:$i){ token gameTokenId appId expiresAt maxPlayers server{ ip4 ip6 clientPort } } }', { i: { appId: a.app } }, server.route);
    setup.sessionOpenMs.push(performance.now() - t);
    const g = r.data.openFleetSession; server.grant = g;
    server.fleet = new FleetSession({ session: { token: g.token, gameTokenId: String(g.gameTokenId), appId: String(g.appId), expiresAt: g.expiresAt, maxPlayers: g.maxPlayers, server: g.server } });
    const t2 = performance.now();
    await Promise.race([server.fleet.connect(), sleep(15_000).then(() => { throw new Error('a fleet session did not connect within 15 s'); })]);
    setup.sessionConnectMs.push(performance.now() - t2);
    if (a.hub === 'on') await openHub(server);
    servers.push(server);
  }

  const READS = 'query($a:BigInt!){ myTeams(appId:$a){ group{ groupId } } myChannels(appId:$a){ group{ groupId } } myContacts(appId:$a){ userId state } userAppState(appId:$a){ updatedAt } }';
  const ACTOR = 'mutation($i:CreateActorInput!){ createActor(input:$i){ uuid } }';
  const MINT = 'mutation($i:MintManagedPlayerTokenInput!){ mintManagedPlayerToken(input:$i){ token gameTokenId userId expiresAt applicationApiUrl playerPass } }';

  /** A call with the player's token, asked again after the wait it is told while the answer is busy. */
  async function playerCall(step, url, query, variables, token, deadline) {
    inflight[step] += 1;
    try {
      for (;;) {
        const r = await gql(url, query, variables, token);
        if (r.data) { lat(step, r.ms); return null; }
        refuse(`${step}:${r.error.code}`);
        if (!BUSY.has(r.error.code) || Date.now() > deadline || stopping) return r.error.code;
        await sleep(Math.min(30_000, r.error.retryAfterMs ?? 1500));
      }
    } finally { inflight[step] -= 1; }
  }

  async function joinPlayer(n, arriveAt) {
    const rec = { n, arrived: arriveAt, tries: 0, toldMs: null, toldSumMs: 0, place: null, refusedAt: null, signedIn: null, joined: null, failedAt: null, code: null, inst: null };
    records.push(rec);
    const lag = Date.now() - arriveAt;
    cur().started += 1; cur().lagMaxMs = Math.max(cur().lagMaxMs, lag);
    const deadline = arriveAt + a.giveUpS * 1000;
    const fail = (step, code) => { rec.failedAt = step; rec.code = code; cur().failed += 1; };
    const server = servers[Math.floor(n / W) % servers.length];
    const route = routeTo(instanceFor(a.spread, C, server.index, n));

    // 1. The sign-in.
    let ticket = null; let minted = null;
    inflight.signin += 1;
    try {
      for (;;) {
        rec.tries += 1;
        const r = await gql(route.url, MINT, { i: { appId: a.app, externalId: `${a.prefix}${n}`, ageYears: 30, country: 'US', ...(ticket ? { queueTicket: ticket } : {}) } }, ORG_TOKEN, route.cookie);
        // An instance asked at its own address is the one that answered.
        if (route.known !== null && r.inst === null && r.error?.code !== 'NETWORK' && r.error?.code !== 'CLIENT_TIMEOUT') r.inst = route.known;
        if (r.data) { minted = r.data.mintManagedPlayerToken; lat('signin_call', r.ms); inst(r.inst, true); rec.inst = label(r.inst); break; }
        const e = r.error;
        const placed = e.code === 'PLATFORM_BUSY' && e.queue;
        refuse(`signin:${e.code}${e.code === 'PLATFORM_BUSY' ? (placed ? ':place' : ':noplace') : ''}`);
        lat('signin_refused', r.ms); inst(r.inst, false);
        const wait = Math.min(30_000, Math.max(0, e.retryAfterMs ?? 1500));
        cur().refusalLines.push(JSON.stringify([n, rec.tries, Math.round(Date.now() - t0), e.code, placed ? (e.queue.place ?? null) : null,
          placed ? (e.queue.estimatedWaitMs ?? null) : null, e.retryAfterMs ?? null, Math.round(r.ms), r.inst === null ? null : label(r.inst)]));
        if (!BUSY.has(e.code)) { fail('signin', e.code); return; }
        if (Date.now() > deadline || stopping) { fail('signin', `GAVE_UP_${e.code}`); return; }
        if (placed) { ticket = e.queue.ticket ?? ticket; waiting.set(n, e.queue.place ?? null); } else waiting.set(n, null);
        if (rec.refusedAt === null) {
          rec.refusedAt = Date.now();
          rec.toldMs = placed ? (e.queue.estimatedWaitMs ?? null) : (e.retryAfterMs ?? null);
          rec.place = placed ? (e.queue.place ?? null) : null;
        }
        rec.toldSumMs += wait;
        await sleep(wait);
      }
    } finally { inflight.signin -= 1; waiting.delete(n); }
    rec.signedIn = Date.now(); cur().signedIn += 1; lat('signin_wait', rec.signedIn - arriveAt);
    const token = minted.token; const userId = String(minted.userId);
    let url = a.api;
    try {
      const u = new URL(minted.applicationApiUrl);
      if (u.protocol === 'https:' && u.hostname.endsWith(`.${a.estate}`)) url = `${u.origin}/graphql`;
    } catch { /* the entry address stands */ }

    // 2 and 3. The actor record and the reads, with the player's token.
    const uuid = createHash('sha256').update(`${a.prefix}${n}`).digest('hex').slice(0, 32);
    let bad = await playerCall('actor', url, ACTOR, { i: { appId: a.app, uuid, chunk: { x: String(n % 64), y: '0', z: String(Math.floor(n / 64) % 64) } } }, token, deadline);
    if (bad) { fail('actor', bad); return; }
    bad = await playerCall('reads', url, READS, { a: a.app }, token, deadline);
    if (bad) { fail('reads', bad); return; }

    // 4. The carry.
    inflight.carry += 1;
    try {
      for (let attempt = 0; ; attempt += 1) {
        const t = performance.now();
        const c = await server.fleet.carry({ token, gameTokenId: String(minted.gameTokenId) });
        carries[c.status] = (carries[c.status] ?? 0) + 1;
        if (c.carried) { lat('carry', performance.now() - t); break; }
        refuse(`carry:${c.status}`);
        if (!['timedOut', 'noLiveToken'].includes(c.status) || attempt >= 5 || Date.now() > deadline || stopping) { fail('carry', c.status); return; }
        await sleep(1000);
      }
    } finally { inflight.carry -= 1; }

    // 5. The player's pass, and the first call to the player's hub.
    if (a.hub === 'on') {
      inflight.hub += 1;
      try {
        if (minted.playerPass) {
          const t = performance.now();
          const v = await server.hub.vouch(userId, minted.playerPass, { timeoutMs: 30_000 }).catch((e) => ({ ok: false, error: e }));
          if (v.ok) lat('vouch', performance.now() - t); else refuse(`vouch:${v.error?.status ?? 'error'}`);
        }
        for (;;) {
          const t = performance.now();
          try {
            await server.hub.callAsRaw(userId, a.hubType, userId, a.hubMethod, new Uint8Array(), { timeoutMs: 30_000 });
            lat('hub', performance.now() - t); break;
          } catch (e) {
            const status = e?.status ?? 'error';
            const why = e?.startFailed ? 'START_FAILED' : e?.passRequired ? 'PASS_REQUIRED' : e?.rateLimited ? 'rate' : /limit|ceiling|reserve/i.test(String(e?.message)) ? 'limit' : '';
            refuse(`hub:${status}${why ? `:${why}` : ''}`);
            if (e?.retryable !== true || e?.startFailed || Date.now() > deadline || stopping) { fail('hub', status); return; }
            await sleep(Math.min(30_000, e.retryAfterMs ?? 1000));
          }
        }
      } finally { inflight.hub -= 1; }
    }
    rec.joined = Date.now(); cur().joined += 1; lat('join', rec.joined - arriveAt);
  }

  // ── the clock: a second's counts go to the parent when it ends ──
  let lastCpu = process.cpuUsage(); let reported = -1;
  function report(upTo) {
    while (reported < upTo) {
      reported += 1;
      const cpu = process.cpuUsage(lastCpu); lastCpu = process.cpuUsage();
      const { refusalLines, ...out } = now.sec; now.sec = fresh();
      if (refusalsFile && refusalLines.length) appendFileSync(refusalsFile, `${refusalLines.join('\n')}\n`);
      process.send({ type: 'sec', worker: me, sec: reported, ...out,
        waiting: waiting.size, places: [...waiting.values()].filter((p) => p !== null),
        inflight: { ...inflight }, cpuMs: (cpu.user + cpu.system) / 1000, eldP99Ms: eld.percentile(99) / 1e6 });
      eld.reset();
    }
  }
  const pending = new Set();
  async function run() {
    const mine = [];
    for (let n = me; n < a.players; n += W) mine.push(n);
    let i = 0;
    const tick = setInterval(() => report(Math.floor((Date.now() - t0) / 1000) - 1), 250);
    while (i < mine.length && !stopping) {
      const due = t0 + (mine[i] * 1000) / a.rate;
      const wait = due - Date.now();
      if (wait > 0) await sleep(Math.min(wait, 250));
      while (i < mine.length && !stopping && t0 + (mine[i] * 1000) / a.rate <= Date.now()) {
        const at = t0 + (mine[i] * 1000) / a.rate;
        report(Math.floor((at - t0) / 1000) - 1);
        cur().offered += 1;
        const p = joinPlayer(mine[i], at).catch((e) => { cur().failed += 1; refuse(`client:${String(e?.message ?? e).slice(0, 40)}`); });
        pending.add(p); p.finally(() => pending.delete(p));
        i += 1;
      }
    }
    await Promise.allSettled([...pending]);
    process.send({ type: 'allin', worker: me, at: Date.now() });
    await new Promise((r) => { holdDone = r; });
    clearInterval(tick);
    report(Math.floor((Date.now() - t0) / 1000));
  }
  let holdDone = () => {};

  async function teardown() {
    const closeMs = [];
    for (const s of servers) {
      try { s.hub?.close(); } catch { /* closing */ }
      const stats = s.fleet.stats();
      s.stats = { hmacFailures: stats.hmacFailures, malformed: stats.malformed, errorsReceived: stats.errorsReceived, unauthorizedReceived: stats.unauthorizedReceived, datagramsSent: stats.datagramsSent, datagramsReceived: stats.datagramsReceived, carried: s.fleet.players().filter((p) => p.carried).length };
      try { s.fleet.close(); } catch { /* closing */ }
      const t = performance.now();
      const r = await gql(s.route.url, 'mutation($i:CloseFleetSessionInput!){ closeFleetSession(input:$i) }', { i: { appId: a.app, gameTokenId: String(s.grant.gameTokenId) } }, ORG_TOKEN, s.route.cookie);
      closeMs.push({ ms: performance.now() - t, ok: r.data?.closeFleetSession === true, code: r.error?.code ?? null });
    }
    return closeMs;
  }

  process.on('message', async (m) => {
    if (m.type === 'go') { t0 = m.t0; lastCpu = process.cpuUsage(); run().catch((e) => { process.send({ type: 'fatal', worker: me, message: String(e?.message ?? e) }); }); }
    if (m.type === 'stop') { stopping = true; }
    if (m.type === 'finish') {
      holdDone();
      await sleep(300);
      const closed = await teardown();
      process.send({ type: 'done', worker: me, records, carries, setup,
        servers: servers.map((s) => ({ index: s.index, gameTokenId: String(s.grant.gameTokenId), maxPlayers: s.grant.maxPlayers, hubHost: s.hubHost, instance: (s.route.cookie ?? s.route.known) === null ? null : label(s.route.cookie ?? s.route.known), ...s.stats })),
        closed: { ok: closed.filter((c) => c.ok).length, failed: closed.filter((c) => !c.ok).length } });
      setTimeout(() => process.exit(0), 200);
    }
  });
  process.on('SIGINT', () => {}); process.on('SIGTERM', () => {});
  process.on('disconnect', () => process.exit(1));
  process.send({ type: 'ready', worker: me, servers: servers.length, setup });
}

// ───────────────────────────────────────── the parent ─────────────────────────────────────────
async function parent(a) {
  if (!process.env.CK_ORG_TOKEN) { console.error('CK_ORG_TOKEN is not set'); process.exit(2); }
  const started = Date.now();
  const secondsFile = a.summaryFile ? join(dirname(a.summaryFile), 'seconds.jsonl') : null;
  const log = (s) => process.stderr.write(`[join-ramp ${new Date().toISOString().slice(11, 19)}Z] ${s}\n`);
  const instances = a.lbCookies.map((c) => labelOf(c, a.lbCookies, a.lbNames));
  log(`rate ${a.rate}/s, ${a.players} new players (${(a.players / a.rate).toFixed(0)} s of arrivals), ${a.servers} servers, ${a.workers} workers, hub ${a.hub}, prefix ${a.prefix}`);
  const direct = instances.filter((_, i) => a.lbUrls[i]);
  log(`spread ${a.spreadText}${instances.length ? ` over ${instances.join(', ')}${direct.length ? ` (${direct.join(', ')} at the instance's own address, past the balancer)` : ''}` : ' (no cookie: the balancer pins this machine to one instance)'}; hub connections ${a.hubPace > 0 ? `${a.hubPace} a second` : 'unpaced'}, ${a.hubRetries} retries; stall rule ${a.stallWaiting > 0 ? `under ${a.stallSignIns} sign-ins in ${a.stallWindowS} s with over ${a.stallWaiting} waiting` : 'off'}`);
  const kids = []; const ready = []; const done = []; const allin = new Map(); const secs = new Map();
  let t0 = 0; let fatal = null; let nextSec = 0; let stopping = false;
  const totals = { offered: 0, started: 0, signedIn: 0, joined: 0, failed: 0, refusals: {}, lat: Object.fromEntries(STEPS.map((s) => [s, []])), cpuMs: 0, cpuPeakPct: 0, lagMaxMs: 0, eldP99MaxMs: 0, waitingPeak: 0 };
  const rows = []; // every second's merged row, for the stall rule and the per-instance figures

  const recent = []; let stoppedBy = null;
  const stopBy = (why) => { stopping = true; stoppedBy = why; log(`STOP RULE: ${why}; players stop arriving`); for (const kid of kids) if (kid.connected) kid.send({ type: 'stop' }); };
  const stopFile = a.summaryFile ? join(dirname(a.summaryFile), 'STOP') : null;
  const stopWatch = setInterval(() => { if (!stopping && stopFile && existsSync(stopFile)) stopBy('the STOP file was made'); }, 1000);
  function flush(force) {
    for (;;) {
      const got = secs.get(nextSec);
      if (!got || (got.length < kids.length && !force)) return;
      secs.delete(nextSec);
      const m = { sec: nextSec, at: new Date(t0 + nextSec * 1000).toISOString(), offered: 0, started: 0, signedIn: 0, joined: 0, failed: 0, waiting: 0, lagMaxMs: 0, cpuMs: 0, eldP99Ms: 0, refusals: {}, inflight: {}, byInst: {} };
      const lat = Object.fromEntries(STEPS.map((s) => [s, []])); const places = [];
      for (const r of got) {
        for (const k of ['offered', 'started', 'signedIn', 'joined', 'failed', 'waiting', 'cpuMs']) m[k] += r[k];
        m.lagMaxMs = Math.max(m.lagMaxMs, r.lagMaxMs); m.eldP99Ms = Math.max(m.eldP99Ms, r.eldP99Ms);
        totals.cpuPeakPct = Math.max(totals.cpuPeakPct, r.cpuMs / 10);
        for (const s of STEPS) for (const v of r.lat[s]) { lat[s].push(v); totals.lat[s].push(v); }
        for (const [k, v] of Object.entries(r.refusals)) { m.refusals[k] = (m.refusals[k] ?? 0) + v; totals.refusals[k] = (totals.refusals[k] ?? 0) + v; }
        for (const [k, v] of Object.entries(r.inflight)) m.inflight[k] = (m.inflight[k] ?? 0) + v;
        for (const [k, [served, refused]] of Object.entries(r.byInst ?? {})) { const b = (m.byInst[k] ??= [0, 0]); b[0] += served; b[1] += refused; }
        for (const p of r.places) places.push(p);
      }
      for (const k of ['offered', 'started', 'signedIn', 'joined', 'failed', 'cpuMs']) totals[k] += m[k];
      totals.lagMaxMs = Math.max(totals.lagMaxMs, m.lagMaxMs); totals.eldP99MaxMs = Math.max(totals.eldP99MaxMs, m.eldP99Ms);
      totals.waitingPeak = Math.max(totals.waitingPeak, m.waiting);
      m.cpuMs = Math.round(m.cpuMs); m.eldP99Ms = Math.round(m.eldP99Ms * 10) / 10;
      m.places = dist(places); m.lat = Object.fromEntries(STEPS.map((s) => [s, dist(lat[s])]));
      if (secondsFile) appendFileSync(secondsFile, `${JSON.stringify(m)}\n`);
      rows.push({ signedIn: m.signedIn, waiting: m.waiting, byInst: m.byInst });
      // The stop rules: the tier is not answering (errors that are not a wait), joins fail, or it stalls.
      const hard = Object.entries(m.refusals).filter(([k]) => /:(NETWORK|CLIENT_TIMEOUT|HTTP_5\d\d|INTERNAL_SERVER_ERROR)$/.test(k)).reduce((x, [, v]) => x + v, 0);
      recent.push({ hard, offered: m.offered }); if (recent.length > 10) recent.shift();
      const hard10 = recent.reduce((x, r) => x + r.hard, 0); const offered10 = recent.reduce((x, r) => x + r.offered, 0);
      if (!stopping && !force && hard10 > Math.max(20, 0.2 * offered10)) stopBy(`${hard10} answers in 10 s were errors that name no wait (network, timeout, 5xx)`);
      if (!stopping && !force && totals.failed > Math.max(20, 0.05 * totals.offered)) stopBy(`${totals.failed} of ${totals.offered} joins failed`);
      const stall = !stopping && !force ? stalled(rows, { signIns: a.stallSignIns, windowS: a.stallWindowS, waiting: a.stallWaiting }) : null;
      if (stall) stopBy(stall);
      if (nextSec % 5 === 4 || force) {
        const r = Object.entries(m.refusals).map(([k, v]) => `${k}=${v}`).join(' ') || 'none';
        const by = Object.entries(m.byInst).map(([k, [s, f]]) => `${k}:${s}/${f}`).join(' ') || '-';
        log(`t=${nextSec + 1}s offered=${totals.offered} in=${totals.joined}/${a.players} signedIn=${totals.signedIn} failed=${totals.failed} | this second: joined=${m.joined} waiting=${m.waiting} place p50=${m.places?.p50 ?? '-'} | join p50=${m.lat.join?.p50 ?? '-'}ms p99=${m.lat.join?.p99 ?? '-'}ms signin p99=${m.lat.signin_call?.p99 ?? '-'}ms hub p99=${m.lat.hub?.p99 ?? '-'}ms | refused: ${r} | instances signed in/refused: ${by} | client cpu ${m.cpuMs}ms/s lag ${Math.round(m.lagMaxMs)}ms`);
      }
      nextSec += 1;
    }
  }

  const setupT0 = Date.now() + 1000; // hub connections are paced from here, for every worker alike
  const finished = new Promise((resolve) => {
    for (let w = 0; w < a.workers; w += 1) {
      const k = fork(fileURLToPath(import.meta.url), [...process.argv.slice(2), '--worker', String(w), '--workers', String(a.workers), '--servers', String(a.servers), '--prefix', a.prefix, '--setup-t0', String(setupT0)], { stdio: ['ignore', 'inherit', 'inherit', 'ipc'] });
      kids.push(k);
      k.on('message', (m) => {
        if (m.type === 'ready') {
          ready.push(m);
          if (ready.length === kids.length) {
            t0 = Date.now() + 1500;
            log(`setup done in ${((Date.now() - started) / 1000).toFixed(1)} s: ${ready.reduce((s, r) => s + r.servers, 0)} fleet sessions${a.hub === 'on' ? ` and hub connections (${ready.reduce((s, r) => s + r.setup.hubRetries, 0)} connections tried again)` : ''}; arrivals start`);
            for (const kid of kids) kid.send({ type: 'go', t0 });
          }
        } else if (m.type === 'sec') {
          if (!secs.has(m.sec)) secs.set(m.sec, []);
          secs.get(m.sec).push(m); flush(false);
        } else if (m.type === 'allin') {
          allin.set(m.worker, m.at);
          if (allin.size === kids.length) {
            const hold = stopping ? 0 : a.holdS;
            log(`every player has an answer after ${((Math.max(...allin.values()) - t0) / 1000).toFixed(1)} s; holding ${hold} s`);
            setTimeout(() => { for (const kid of kids) kid.send({ type: 'finish' }); }, hold * 1000);
          }
        } else if (m.type === 'done') {
          done.push(m);
          if (done.length === kids.length) resolve();
        } else if (m.type === 'fatal') {
          fatal = m.message;
          if (!t0) { for (const kid of kids) kid.kill('SIGKILL'); resolve(); } else for (const kid of kids) if (kid.connected) kid.send({ type: 'stop' });
        }
      });
      k.on('exit', (code) => { if (code && done.length < kids.length && !fatal) { fatal = `worker ${w} exited ${code}`; if (!t0) resolve(); } });
    }
  });
  const stop = () => { stopping = true; log('interrupted: players stop arriving, the sessions are closed'); for (const kid of kids) if (kid.connected) kid.send({ type: 'stop' }); };
  process.on('SIGINT', stop); process.on('SIGTERM', stop);
  await finished;
  clearInterval(stopWatch);
  flush(true);

  if (!t0) {
    const s = { pass: false, exit_code: 2, fail_reasons: [`setup failed: ${fatal}`], setup: { hub_connections_tried_again: ready.reduce((n, r) => n + r.setup.hubRetries, 0) } };
    console.log(JSON.stringify(s)); if (a.summaryFile) writeFileSync(a.summaryFile, JSON.stringify(s, null, 2));
    process.exit(2);
  }
  const records = done.flatMap((d) => d.records).sort((x, y) => x.n - y.n);
  const joined = records.filter((r) => r.joined !== null);
  const failures = {};
  for (const r of records) if (r.failedAt) { const k = `${r.failedAt}:${r.code}`; failures[k] = (failures[k] ?? 0) + 1; }
  const told = records.filter((r) => r.refusedAt !== null && r.signedIn !== null);
  const late = told.filter((r) => r.toldMs !== null).map((r) => (r.signedIn - r.refusedAt - r.toldMs) / 1000).sort((x, y) => x - y);
  const order = joined.slice().sort((x, y) => x.signedIn - y.signedIn).map((r, i) => Math.abs(r.n - i));
  const everyoneIn = joined.length ? (Math.max(...joined.map((r) => r.joined)) - t0) / 1000 : null;
  const everyoneSignedIn = Math.max(...records.filter((r) => r.signedIn !== null).map((r) => r.signedIn), t0);
  const carries = {}; for (const d of done) for (const [k, v] of Object.entries(d.carries)) carries[k] = (carries[k] ?? 0) + v;
  const servers = done.flatMap((d) => d.servers);
  const setupAll = (k) => dist(ready.flatMap((r) => r.setup[k]));
  const withPlace = Object.entries(totals.refusals).filter(([k]) => k === 'signin:PLATFORM_BUSY:place').reduce((s, [, v]) => s + v, 0);
  const noPlace = Object.entries(totals.refusals).filter(([k]) => k === 'signin:PLATFORM_BUSY:noplace').reduce((s, [, v]) => s + v, 0);
  const refusedMs = totals.lat.signin_refused;
  const hubHosts = {}; for (const s of servers) if (s.hubHost) hubHosts[s.hubHost] = (hubHosts[s.hubHost] ?? 0) + 1;
  const serversOn = {}; for (const s of servers) { const k = s.instance ?? 'no cookie'; serversOn[k] = (serversOn[k] ?? 0) + 1; }
  const hubRefusals = {}; for (const r of ready) for (const [k, v] of Object.entries(r.setup.hubRefusals ?? {})) hubRefusals[k] = (hubRefusals[k] ?? 0) + v;
  const reasons = [];
  if (joined.length < a.players) reasons.push(`${a.players - joined.length} of ${a.players} players did not join: ${JSON.stringify(failures)}`);
  if (fatal) reasons.push(`a worker failed: ${fatal}`);
  if (stopping) reasons.push(stoppedBy ? `stopped: ${stoppedBy}` : 'interrupted');
  const summary = {
    pass: reasons.length === 0, exit_code: reasons.length ? 1 : 0, fail_reasons: reasons,
    config: { api: a.api, app: a.app, rate: a.rate, players: a.players, hub: a.hub, hubType: a.hub === 'on' ? a.hubType : null, servers: a.servers, workers: a.workers, prefix: a.prefix, holdS: a.holdS, giveUpS: a.giveUpS,
      spread: a.spreadText, instances, instancesAskedAtTheirOwnAddress: direct, hubPace: a.hubPace, hubRetries: a.hubRetries,
      stallRule: a.stallWaiting > 0 ? { signIns: a.stallSignIns, windowS: a.stallWindowS, waiting: a.stallWaiting } : null },
    timing: { started_at: new Date(started).toISOString(), t0: new Date(t0).toISOString(), setup_s: (t0 - started) / 1000, arrivals_s: a.players / a.rate,
      everyone_signed_in_s: (everyoneSignedIn - t0) / 1000, everyone_in_s: everyoneIn, ended_at: new Date().toISOString() },
    players: { offered: totals.offered, signed_in: totals.signedIn, joined: joined.length, failed: records.length - joined.length, failures,
      joined_per_s_over_the_run: everyoneIn ? Math.round((joined.length / everyoneIn) * 10) / 10 : null },
    steps_ms: Object.fromEntries(STEPS.map((s) => [s, dist(totals.lat[s])])),
    refusals: totals.refusals,
    line: { players_told_to_wait: told.length, busy_with_a_place: withPlace, busy_without_a_place: noPlace, waiting_at_once_peak: totals.waitingPeak,
      tries_a_player: dist(records.map((r) => r.tries)), first_place_told: dist(told.filter((r) => r.place !== null).map((r) => r.place)),
      wait_first_told_s: dist(told.filter((r) => r.toldMs !== null).map((r) => r.toldMs / 1000)),
      wait_told_in_all_s: dist(told.map((r) => r.toldSumMs / 1000)),
      wait_had_s: dist(told.map((r) => (r.signedIn - r.refusedAt) / 1000)),
      wait_had_less_wait_told_s: late.length ? { p10: Math.round(pct(late, 0.1) * 10) / 10, p50: Math.round(pct(late, 0.5) * 10) / 10, p90: Math.round(pct(late, 0.9) * 10) / 10 } : null,
      places_out_of_arrival_order: dist(order) },
    refusal_detail: { answers_took_ms: dist(refusedMs), answers_that_took_1500_ms_or_more: refusedMs.filter((v) => v >= 1500).length,
      files: 'refusals-w<worker>.jsonl: [player, try, ms since t0, code, place, estimatedWaitMs, retryAfterMs, ms the answer took, instance]' },
    instances: { sign_ins: perInstance(rows), servers_sent_to: serversOn },
    carries: { by_status: carries },
    servers: { fleet_sessions: servers.length, carried_at_end: servers.reduce((s, x) => s + (x.carried ?? 0), 0), hmac_failures: servers.reduce((s, x) => s + (x.hmacFailures ?? 0), 0),
      errors_received: servers.reduce((s, x) => s + (x.errorsReceived ?? 0), 0), unauthorized_received: servers.reduce((s, x) => s + (x.unauthorizedReceived ?? 0), 0),
      sessions_closed: done.reduce((s, d) => s + d.closed.ok, 0), session_close_failures: done.reduce((s, d) => s + d.closed.failed, 0),
      setup_busy_answers: ready.reduce((s, r) => s + r.setup.busy, 0), open_session_ms: setupAll('sessionOpenMs'), connect_session_ms: setupAll('sessionConnectMs'), connect_hub_ms: setupAll('hubConnectMs'),
      hub_connections_by_host: hubHosts, hub_connections_tried_again: ready.reduce((s, r) => s + r.setup.hubRetries, 0), hub_connection_refusals: hubRefusals },
    client: { cpu_s: Math.round(totals.cpuMs) / 1000, cpu_ms_a_join: joined.length ? Math.round((totals.cpuMs / joined.length) * 100) / 100 : null,
      busiest_worker_second_pct_of_a_core: Math.round(totals.cpuPeakPct), arrival_lag_max_ms: Math.round(totals.lagMaxMs), event_loop_delay_p99_max_ms: Math.round(totals.eldP99MaxMs * 10) / 10 },
  };
  const text = JSON.stringify(summary, null, 2);
  console.log(text); if (a.summaryFile) writeFileSync(a.summaryFile, text);
  process.exit(summary.exit_code);
}

const args = parseArgs(process.argv.slice(2));
if (args.worker >= 0) worker(args).catch((e) => { process.send?.({ type: 'fatal', worker: args.worker, message: String(e?.message ?? e) }); process.exitCode = 1; });
else parent(args);
