// node --test join-ramp-lib.test.mjs
import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  answeredBy, cookieSet, dist, draw, hubSlot, instanceFor, instanceForServer, instanceOfAddress,
  labelOf, parseSpread, perInstance, routeFor, stalled,
} from './join-ramp-lib.mjs';

test('spread: the four modes parse, anything else is refused', () => {
  assert.deepEqual(parseSpread(undefined), { mode: 'off', addresses: 0, seed: 1 });
  assert.equal(parseSpread('server').mode, 'server');
  assert.equal(parseSpread('player').mode, 'player');
  assert.deepEqual(parseSpread('addresses:4'), { mode: 'addresses', addresses: 4, seed: 1 });
  assert.deepEqual(parseSpread('addresses:8:3'), { mode: 'addresses', addresses: 8, seed: 3 });
  for (const bad of ['on', 'addresses', 'addresses:0', 'servers']) assert.throws(() => parseSpread(bad));
});

test('off sends no cookie; server deals the instances in turn', () => {
  assert.equal(instanceFor(parseSpread('off'), 3, 5, 9), -1);
  const s = parseSpread('server');
  assert.deepEqual([0, 1, 2, 3, 4, 5].map((i) => instanceFor(s, 3, i, 0)), [0, 1, 2, 0, 1, 2]);
  assert.equal(instanceForServer(s, 3, 4), 1);
  assert.equal(instanceFor(s, 0, 4, 0), -1);
});

test('addresses: every server of one address reaches one instance, the same in every worker', () => {
  const s = parseSpread('addresses:4:2');
  for (let server = 0; server < 40; server += 1) {
    assert.equal(instanceFor(s, 3, server, 123), instanceOfAddress(server % 4, 3, 2));
    assert.equal(instanceForServer(s, 3, server), instanceOfAddress(server % 4, 3, 2));
  }
  // A few addresses spread by chance, not evenly: some seed leaves an instance with none.
  const lumpy = Array.from({ length: 50 }, (_, seed) => new Set([0, 1, 2, 3].map((a) => instanceOfAddress(a, 3, seed))).size);
  assert.ok(lumpy.some((n) => n < 3));
});

test('player: a player keeps its instance, players spread nearly evenly, servers send no cookie', () => {
  const s = parseSpread('player');
  const counts = [0, 0, 0, 0];
  for (let n = 0; n < 20000; n += 1) {
    const i = instanceFor(s, 4, n % 100, n);
    assert.equal(i, instanceFor(s, 4, 7, n));
    counts[i] += 1;
  }
  for (const c of counts) assert.ok(Math.abs(c - 5000) < 300, `uneven: ${counts}`);
  assert.equal(instanceForServer(s, 4, 3), -1);
});

test('draw is in [0, 1) and differs between neighbours', () => {
  const seen = new Set();
  for (let n = 0; n < 1000; n += 1) { const d = draw(n, 1); assert.ok(d >= 0 && d < 1); seen.add(d); }
  assert.ok(seen.size > 990);
});

test('which instance answered: the cookie the balancer set, else the one sent', () => {
  const set = ['other=1; Path=/', 'cks_ga=edd5f7de4f0bbf8a; path=/; HttpOnly; Secure; SameSite=None'];
  assert.equal(cookieSet(set, 'cks_ga'), 'edd5f7de4f0bbf8a');
  assert.equal(cookieSet(['cks_gab=1'], 'cks_ga'), null);
  assert.equal(answeredBy(set, 'aaaa', 'cks_ga'), 'edd5f7de4f0bbf8a');
  assert.equal(answeredBy([], 'aaaa', 'cks_ga'), 'aaaa');
  assert.equal(answeredBy(undefined, null, 'cks_ga'), null);
  assert.equal(labelOf('aaaa', ['aaaa', 'bbbb'], ['api-1', 'api-2']), 'api-1');
  assert.equal(labelOf('cccc', ['aaaa'], ['api-1']), 'cccc');
  assert.equal(labelOf(null, [], []), 'unknown');
});

test('a call goes to the entry address with a cookie, or to the instance\'s own address', () => {
  const api = 'https://entry.example/graphql'; const cookies = ['aaaa', 'bbbb', 'cccc']; const urls = [null, null, 'https://three.example/graphql'];
  assert.deepEqual(routeFor(-1, api, cookies, urls), { url: api, cookie: null, known: null });
  assert.deepEqual(routeFor(1, api, cookies, urls), { url: api, cookie: 'bbbb', known: null });
  assert.deepEqual(routeFor(2, api, cookies, urls), { url: 'https://three.example/graphql', cookie: null, known: 'cccc' });
  assert.deepEqual(routeFor(0, api, cookies, []), { url: api, cookie: 'aaaa', known: null });
});

test('the stall rule fires only when few sign in while many wait, for the whole window', () => {
  const rule = { signIns: 100, windowS: 30, waiting: 5000 };
  const row = (signedIn, waiting) => ({ signedIn, waiting });
  assert.equal(stalled(Array.from({ length: 29 }, () => row(0, 9000)), rule), null);
  assert.match(stalled(Array.from({ length: 30 }, () => row(3, 9000)), rule), /^stalled: 90 players/);
  assert.equal(stalled(Array.from({ length: 30 }, () => row(4, 9000)), rule), null);
  const dipped = Array.from({ length: 30 }, () => row(0, 9000)); dipped[12] = row(0, 4000);
  assert.equal(stalled(dipped, rule), null);
  // The 100-a-second rung of 2026-12-08 at its worst: 12 a second with 7,300 waiting. Not a stall.
  assert.equal(stalled(Array.from({ length: 60 }, () => row(12, 7300)), rule), null);
  assert.equal(stalled(Array.from({ length: 60 }, () => row(0, 9000)), { ...rule, waiting: 0 }), null);
});

test('hub connections are paced for the whole run, not for each worker', () => {
  assert.equal(hubSlot(1000, 0, 5), 1000);
  assert.equal(hubSlot(1000, 5, 5), 2000);
  assert.equal(hubSlot(1000, 99, 5), 20800);
  assert.equal(hubSlot(1000, 99, 0), 1000);
});

test('per instance: totals and the best ten seconds', () => {
  const seconds = Array.from({ length: 30 }, (_, i) => ({ byInst: { a: [i < 10 ? 50 : 70, 2], b: [10, 0] } }));
  const p = perInstance(seconds);
  assert.deepEqual(p.a, { signed_in: 500 + 1400, refused: 60, best_10s_per_s: 70 });
  assert.deepEqual(p.b, { signed_in: 300, refused: 0, best_10s_per_s: 10 });
  assert.deepEqual(perInstance([{}]), {});
});

test('dist', () => {
  assert.equal(dist([]), null);
  assert.deepEqual(dist([3, 1, 2]), { n: 3, p50: 2, p95: 3, p99: 3, max: 3 });
});
