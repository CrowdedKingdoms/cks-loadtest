// The join ramp's pure parts: how sign-ins are spread over the Application API's instances,
// which instance answered, the stall rule, the pacing of hub connections, and the summaries.
// No network and no clock of its own, so `node --test` covers it (join-ramp-lib.test.mjs).

/** A percentile of a sorted array, or null when it is empty. */
export function pct(sorted, p) {
  return sorted.length ? sorted[Math.min(sorted.length - 1, Math.floor(p * sorted.length))] : null;
}

/** n, median, p95, p99 and the most of some values, to a tenth; null when there are none. */
export function dist(values) {
  if (!values.length) return null;
  const s = values.slice().sort((x, y) => x - y);
  const r = (x) => Math.round(x * 10) / 10;
  return { n: s.length, p50: r(pct(s, 0.5)), p95: r(pct(s, 0.95)), p99: r(pct(s, 0.99)), max: r(s[s.length - 1]) };
}

/** A number in [0, 1) from two integers: the same for every worker, with no state. */
export function draw(a, b = 0) {
  let t = (Math.imul(a | 0, 0x9e3779b1) ^ Math.imul((b | 0) + 0x7f4a7c15, 0x85ebca6b)) >>> 0;
  t = Math.imul(t ^ (t >>> 15), 1 | t);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
}

/**
 * How the sign-ins are spread over the API's instances.
 *
 *   off           every sign-in goes to the entry address with no cookie. The balancer pins a
 *                 caller without a cookie by its network address, so one machine reaches one
 *                 instance. This is an organization whose game servers share one address.
 *   server        each simulated game server holds the balancer's cookie of one instance, the
 *                 instances dealt in turn. Even by construction: what a fleet whose addresses
 *                 happened to spread perfectly would get, and what a balancer that spread an
 *                 organization's calls would give.
 *   addresses:K   the servers stand behind K addresses (dealt in turn), and each address is
 *                 pinned to an instance drawn at random, as a hash of the address would: a
 *                 fleet on a few fixed addresses. `addresses:K:S` draws with seed S.
 *   player        each player is pinned to an instance drawn at random and stays there for
 *                 all its tries: thousands of players' own machines, each with its own address.
 */
export function parseSpread(text) {
  const t = String(text ?? 'off');
  if (t === 'off' || t === 'server' || t === 'player') return { mode: t, addresses: 0, seed: 1 };
  const m = /^addresses:(\d+)(?::(\d+))?$/.exec(t);
  if (m && Number(m[1]) >= 1) return { mode: 'addresses', addresses: Number(m[1]), seed: Number(m[2] ?? 1) };
  throw new Error('--spread is off, server, player or addresses:K[:seed]');
}

/** The instance each of K addresses is pinned to: an index into the cookies, by draw. */
export function instanceOfAddress(address, instances, seed) {
  return Math.floor(draw(address, seed) * instances);
}

/**
 * The index of the instance a sign-in is sent to, or -1 for no cookie (the balancer decides).
 * `server` is the simulated game server's index among all of the run's, `player` the player's
 * number.
 */
export function instanceFor(spread, instances, server, player) {
  if (spread.mode === 'off' || instances < 1) return -1;
  if (spread.mode === 'server') return server % instances;
  if (spread.mode === 'addresses') return instanceOfAddress(server % spread.addresses, instances, spread.seed);
  return Math.floor(draw(player, 7919) * instances);
}

/**
 * The instance a game server's OWN calls go to (its fleet session, its hub connection): its
 * address's instance. In `player` mode the servers are still one address, so no cookie.
 */
export function instanceForServer(spread, instances, server) {
  return spread.mode === 'player' ? -1 : instanceFor(spread, instances, server, 0);
}

/**
 * Where a call for instance `i` goes. `i` below 0: the entry address with no cookie (the
 * balancer decides). An instance with an address of its own in `urls`: that address, no
 * cookie, and `known` says which instance will have answered. Otherwise the entry address
 * with the instance's cookie.
 */
export function routeFor(i, api, cookies, urls) {
  if (i < 0) return { url: api, cookie: null, known: null };
  if (urls[i]) return { url: urls[i], cookie: null, known: cookies[i] };
  return { url: api, cookie: cookies[i], known: null };
}

/** The value of the balancer's cookie in a response's Set-Cookie headers, or null. */
export function cookieSet(setCookies, name) {
  for (const line of setCookies ?? []) {
    const first = String(line).split(';')[0];
    const at = first.indexOf('=');
    if (at > 0 && first.slice(0, at).trim() === name) return first.slice(at + 1).trim() || null;
  }
  return null;
}

/**
 * Which instance answered: the one the balancer names in Set-Cookie (it sets the cookie when
 * the request brought none, or brought one of an instance it could not use), else the one
 * the request's own cookie named. Null when neither says.
 */
export function answeredBy(setCookies, sent, name) {
  return cookieSet(setCookies, name) ?? sent ?? null;
}

/** A label for a cookie value: the name the operator gave it, or the value. */
export function labelOf(value, cookies, names) {
  if (value === null || value === undefined) return 'unknown';
  const at = cookies.indexOf(value);
  return at >= 0 && names[at] ? names[at] : String(value);
}

/**
 * The stall rule. `seconds` is the run so far, a row a second with `signedIn` and `waiting`.
 * It fires when, over the last `windowS` seconds, fewer than `signIns` players were signed in
 * while more than `waiting` waited in every one of those seconds: the tier is refusing and
 * not serving, and more arrivals only lengthen it. `waiting` 0 switches the rule off.
 */
export function stalled(seconds, rule) {
  if (!(rule.waiting > 0) || seconds.length < rule.windowS) return null;
  const last = seconds.slice(-rule.windowS);
  if (last.some((s) => !(s.waiting > rule.waiting))) return null;
  const signed = last.reduce((n, s) => n + s.signedIn, 0);
  if (signed >= rule.signIns) return null;
  return `stalled: ${signed} players signed in during ${rule.windowS} s with more than ${rule.waiting} waiting throughout`;
}

/** When server `index` may open its hub connection: `perSecond` a second for the whole run. */
export function hubSlot(setupT0, index, perSecond) {
  return perSecond > 0 ? setupT0 + Math.round((index * 1000) / perSecond) : setupT0;
}

/**
 * What each instance did, from the per-second rows (`byInst: { label: [signedIn, refused] }`):
 * the totals, and the most it signed in over any ten seconds, as a rate a second.
 */
export function perInstance(seconds) {
  const out = {};
  const series = {};
  seconds.forEach((row, i) => {
    for (const [label, [served, refused]] of Object.entries(row.byInst ?? {})) {
      out[label] ??= { signed_in: 0, refused: 0, best_10s_per_s: 0 };
      out[label].signed_in += served; out[label].refused += refused;
      (series[label] ??= new Array(seconds.length).fill(0))[i] = served;
    }
  });
  for (const [label, s] of Object.entries(series)) {
    let run = 0; let best = 0;
    for (let i = 0; i < s.length; i += 1) {
      run += s[i]; if (i >= 10) run -= s[i - 10];
      if (run > best) best = run;
    }
    out[label].best_10s_per_s = Math.round(best) / 10;
  }
  return out;
}
