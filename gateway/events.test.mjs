import test from 'node:test';
import assert from 'node:assert/strict';
import { createHmac, randomBytes, randomUUID } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { database } from './testdb.mjs';
import { events, subscribe, unsubscribe, deliver, subscriptionStatus, groupActive } from './events.mjs';

const key = () => randomBytes(32).toString('base64');
const secret = () => 'whsec_' + key();
const owner = 'synthetic-owner';
const url = 'https://connectors.api.openai.com/webhook/mcp-events/' + randomUUID();
const challengeEcho = payload => Response.json({ challenge: payload.challenge });

function fixture(t) {
  const env = { BRIDGE_KEY: key() };
  const params = { name: 'codename.owner_dm', arguments: {}, delivery: { mode: 'webhook', url, secret: secret() } };
  const requests = [];
  const dir = mkdtempSync(join(tmpdir(), 'codename-events-'));
  const path = join(dir, 'db.sqlite');
  let db = database(path);
  t.after(() => { db.close(); rmSync(dir, { recursive: true }); });
  let clock = Date.now();
  t.mock.method(Date, 'now', () => clock);
  const f = {
    get db() { return db; }, env, params, requests,
    restart() { db.close(); db = database(path); },
    advance(ms) { clock += ms; },
    handler: challengeEcho,
    subscribe: () => subscribe(db, owner, params, env),
    stop: (principal = owner) => unsubscribe(db, principal, {
      ...params, delivery: { mode: 'webhook', url },
    }, env),
    message(group = false) {
      const id = randomUUID(), created = clock, expires = clock + 290_000;
      return { id, created, send: () => deliver(db, id, created, expires, env, group) };
    },
  };
  t.mock.method(globalThis, 'fetch', async (destination, options) => {
    const payload = JSON.parse(options.body);
    requests.push({ destination, ...options, payload });
    return f.handler(payload, options);
  });
  return f;
}

// Verify the exact transmitted bytes independently of the Worker Web Crypto implementation.
function verify(request, sub, ...keys) {
  const { headers, body, payload } = request;
  assert.equal(request.destination, url);
  assert.equal(request.method, 'POST');
  assert.equal(request.redirect, 'manual');
  assert.equal(headers['X-MCP-Subscription-Id'], sub.id);
  assert.equal(headers['Content-Type'], 'application/json');
  const id = headers['webhook-id'], timestamp = headers['webhook-timestamp'];
  if (payload.eventId) assert.equal(id, payload.eventId);
  assert.equal(timestamp, String(Math.floor(Date.now() / 1000)));
  const signatures = keys.map(k => 'v1,' + createHmac('sha256', Buffer.from(k.slice(6), 'base64'))
    .update([id, timestamp, body].join('.')).digest('base64'));
  assert.equal(headers['webhook-signature'], signatures.join(' '));
}

test('verified subscription survives restart and only posts one signed opaque event under contention', async t => {
  const f = fixture(t);
  assert.deepEqual(events.map(e => e.name), [f.params.name, 'codename.group_message']);
  const sub = await f.subscribe();
  const [challenge] = f.requests;
  assert.equal(challenge.payload.type, 'verification');
  verify(challenge, sub, f.params.delivery.secret);
  const stored = JSON.stringify(f.db.prepare('SELECT * FROM dm_subscription').first());
  for (const value of [url, owner, f.params.delivery.secret, f.env.BRIDGE_KEY]) assert.ok(!stored.includes(value));
  f.restart();
  f.advance(1000);
  const updated = await f.subscribe();
  assert.equal(updated.id, sub.id);
  assert.ok(updated.refreshBefore > sub.refreshBefore);
  assert.equal(f.requests.length, 1);
  const m = f.message();
  f.handler = () => new Response(null, { status: 202 });
  await Promise.all([m.send(), m.send(), m.send()]);
  f.restart();
  assert.equal(await m.send(), true);
  assert.equal(f.requests.length, 2);
  const request = f.requests[1];
  verify(request, sub, f.params.delivery.secret);
  assert.deepEqual(request.payload, {
    eventId: 'evt_' + m.id, name: 'codename.owner_dm', timestamp: new Date(m.created).toISOString(),
    data: { messageId: m.id }, cursor: null,
  });
});

test('group events require a separate signed grant and renew without changing DM delivery', async t => {
  const f = fixture(t);
  const dm = await f.subscribe();
  const dmStatus = await subscriptionStatus(f.db, f.env);
  const prior = f.message(true);
  assert.equal(await prior.send(), false);
  const group = { ...f.params, name: 'codename.group_message', ttlMs: 5000,
    delivery: { ...f.params.delivery, secret: secret() } };
  const grant = () => subscribe(f.db, owner, group, f.env);
  f.advance(1);
  const sub = await grant();
  assert.notEqual(sub.id, dm.id);
  verify(f.requests[1], sub, group.delivery.secret);
  assert.equal(await groupActive(f.db, prior.created, Date.now()), false);
  assert.equal(await prior.send(), false);
  const m = f.message(true);
  f.advance(3000);
  f.restart();
  assert.equal((await grant()).id, sub.id);
  f.advance(3000);
  assert.equal(await groupActive(f.db, m.created, Date.now()), true);
  f.handler = () => new Response(null, { status: 202 });
  await Promise.all([m.send(), m.send()]);
  assert.equal(f.requests.length, 3);
  verify(f.requests[2], sub, group.delivery.secret);
  assert.deepEqual(f.requests[2].payload, {
    eventId: 'evt_' + m.id, name: group.name, timestamp: new Date(m.created).toISOString(),
    data: { messageId: m.id }, cursor: null,
  });
  const queued = f.message(true);
  await unsubscribe(f.db, owner, group, f.env);
  assert.deepEqual(await subscriptionStatus(f.db, f.env, true), { active: false });
  assert.equal(await groupActive(f.db, queued.created, Date.now()), false);
  assert.equal(await queued.send(), false);
  assert.deepEqual(await subscriptionStatus(f.db, f.env), dmStatus);
  assert.equal(await f.message().send(), true);
  verify(f.requests[3], dm, f.params.delivery.secret);
  assert.equal(f.requests[3].payload.name, f.params.name);
  f.advance(1);
  f.handler = challengeEcho;
  await grant();
  assert.equal(await queued.send(), false);
  await f.stop();
  assert.equal((await subscriptionStatus(f.db, f.env, true)).active, true);
  const expires = f.message(true);
  f.advance(group.ttlMs);
  assert.equal(await groupActive(f.db, expires.created, Date.now()), false);
  assert.equal(await expires.send(), false);
  assert.equal(f.requests.length, 5);
});

test('client renewal across restart keeps one delivery stream beyond the initial deadline', async t => {
  const f = fixture(t);
  const initial = await f.subscribe();
  f.advance(Date.parse(initial.refreshBefore)-Date.now()-30000);
  const inflight = f.message();
  f.restart();
  const old = f.params.delivery.secret;
  f.params.delivery.secret = secret();
  const renewed = await f.subscribe();
  assert.equal(renewed.id,initial.id);
  assert.equal(f.requests.length,2);
  verify(f.requests[1],renewed,f.params.delivery.secret);
  f.advance(31000);
  f.restart();
  const status = await subscriptionStatus(f.db, f.env);
  assert.ok(status.active && status.lastGranted > status.started && status.refreshBefore > initial.refreshBefore);
  f.handler = () => new Response(null,{status:204});
  assert.equal(await inflight.send(),true);
  assert.equal(await inflight.send(),true);
  assert.equal(f.requests.length,3);
  verify(f.requests[2],renewed,f.params.delivery.secret,old);
  f.advance(60000);
  assert.equal(await f.message().send(),true);
  verify(f.requests[3],renewed,f.params.delivery.secret);
  f.advance(86400000);
  assert.equal((await subscriptionStatus(f.db, f.env)).active,false);
  assert.equal(await f.message().send(),false);
});

test('invalid callbacks, keys, principals, IDs and filters fail closed before fetch', async t => {
  const f = fixture(t);
  for (const bad of ['http://chatgpt.com/a', 'https://localhost/a', 'https://10.1.2.3/a',
    'https://[::1]/a', 'https://evil.chatgpt.com/a', 'https://chatgpt.com.invalid/a',
    url + '?q=1', url + '/extra', url + '%2F', url.replace('openai.com/', 'openai.com.invalid/'),
    url.replace('webhook/', 'webhook/x/../'), url.replace('mcp-events/', 'other/'),
    'https://chatgpt.com@evil.invalid/a', 'https://alice@chatgpt.com/a', url + '#foo',
    'https://chatgpt.com:444/a', 'https://chatgpt.com\\@localhost/a']) {
    f.params.delivery.url = bad;
    await assert.rejects(f.subscribe(), { code: -32602 });
  }
  f.params.delivery.url = url;
  for (const bad of [key(), 'whsec_' + key() + '!', 'whsec_' + randomBytes(23).toString('base64'),
    'whsec_' + randomBytes(65).toString('base64')]) {
    f.params.delivery.secret = bad;
    await assert.rejects(f.subscribe(), { code: -32602 });
  }
  f.params.delivery.secret = secret();
  await assert.rejects(subscribe(f.db, owner, { ...f.params, name: 'codename.other' }, f.env), { code: -32602 });
  await assert.rejects(subscribe(f.db, '', f.params, f.env), { code: -32001 });
  await assert.rejects(deliver(f.db, randomUUID() + ' text', Date.now(), Date.now() + 5000, f.env), { code: -32602 });
  await assert.rejects(subscribe(f.db, owner, f.params, {}), { code: -32603 });
  f.params.arguments = { chat: 'other' };
  await assert.rejects(f.subscribe(), { code: -32602 });
  assert.equal(f.requests.length, 0);
});

test('challenge failure, redirect, replay and timeout never enable delivery or disclose callback', async t => {
  const f = fixture(t);
  f.handler = () => new Response(null, { status: 307, headers: { Location: 'https://localhost/' } });
  await assert.rejects(f.subscribe(), { code: -32015, data: { reason: 'challenge_failed', httpStatus: 307 } });
  f.handler = () => challengeEcho(f.requests[0].payload);
  await assert.rejects(f.subscribe(), { code: -32015, data: { reason: 'challenge_failed' } });
  f.handler = () => { throw new DOMException(url, 'TimeoutError'); };
  await assert.rejects(f.subscribe(), error => error.code === -32015 && error.data.reason === 'timeout' &&
    !JSON.stringify(error).includes(url) && !error.message.includes(url));
  assert.equal(await f.message().send(), false);
  assert.equal(f.requests.length, 3);
});

test('retry after restart uses stable event bytes, fresh timestamp and rotated signatures', async t => {
  const f = fixture(t);
  const original = f.params.delivery.secret;
  const sub = await f.subscribe();
  const m = f.message();
  f.handler = () => new Response(null, { status: 503 });
  assert.equal(await m.send(), false);
  verify(f.requests[1], sub, original);
  f.restart();
  assert.equal(await m.send(), false);
  assert.equal(f.requests.length, 2);
  f.handler = challengeEcho;
  f.params.delivery.secret = secret();
  assert.equal((await f.subscribe()).id, sub.id);
  f.advance(3000);
  f.handler = () => new Response();
  assert.equal(await m.send(), true);
  verify(f.requests[3], sub, f.params.delivery.secret, original);
  assert.equal(f.requests[3].body, f.requests[1].body);
  f.advance(60_000);
  await f.message().send();
  verify(f.requests[4], sub, f.params.delivery.secret);
});

test('one owner, exact unsubscribe, revoked attempts and expired messages cannot be rerouted', async t => {
  const f = fixture(t);
  await f.subscribe();
  await assert.rejects(subscribe(f.db, 'another', f.params, f.env), { code: -32000 });
  await f.stop('another');
  const m = f.message();
  f.handler = () => new Response(null, { status: 429 });
  await m.send();
  assert.equal(f.requests.length, 2);
  assert.deepEqual(await f.stop(), {});
  assert.deepEqual(await f.stop(), {});
  f.advance(5000);
  await m.send();
  assert.equal(f.requests.length, 2);
  f.handler = challengeEcho;
  f.params.ttlMs = 1000;
  const sub = await f.subscribe();
  assert.equal(Date.parse(sub.refreshBefore), Date.now() + 1000);
  await m.send();
  f.advance(1000);
  await f.message().send();
  f.advance(300_000);
  await m.send();
  assert.equal(f.requests.length, 3);
});

test('wrong encryption key blocks delivery, 410 retires a subscription, redirects never follow', async t => {
  const f = fixture(t);
  await f.subscribe();
  const master = f.env.BRIDGE_KEY;
  f.env.BRIDGE_KEY = key();
  await assert.rejects(f.message().send(), { code: -32603 });
  f.env.BRIDGE_KEY = master;
  const m = f.message();
  f.handler = () => Response.redirect('https://localhost/');
  await m.send();
  f.advance(10_000);
  await m.send();
  assert.equal(f.requests.length, 2);
  f.handler = () => new Response(null, { status: 410 });
  await f.message().send();
  await f.message().send();
  assert.equal(f.requests.length, 3);
});

test('revocation during verification wins over a racing refresh', async t => {
  const f = fixture(t);
  await f.subscribe();
  f.params.delivery.secret = secret();
  f.handler = async payload => {
    await f.stop();
    return challengeEcho(payload);
  };
  await assert.rejects(f.subscribe(), { code: -32000, data: { reason: 'subscription_changed' } });
  assert.equal(await f.message().send(), false);
  assert.equal(f.requests.length, 2);
});

test('owner change fails closed and webhook timeouts retry only within the delivery budget', async t => {
  const f = fixture(t);
  f.env.BRIDGE_OWNER_EMAIL = 'owner@example.invalid';
  await f.subscribe();
  const m = f.message();
  f.env.BRIDGE_OWNER_EMAIL = 'other@example.invalid';
  await assert.rejects(m.send(), { code: -32603 });
  f.env.BRIDGE_OWNER_EMAIL = 'owner@example.invalid';
  f.handler = () => { throw new DOMException('timeout', 'TimeoutError'); };
  for (let i = 0; i < 8; i++) {
    assert.equal(await m.send(), false);
    f.advance(34_000);
  }
  assert.equal(f.requests.length, 7); // one challenge and six attempts
  assert.equal(new Set(f.requests.slice(1).map(r => r.payload.eventId)).size, 1);
});
