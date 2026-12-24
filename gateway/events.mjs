// https://developers.openai.com/plugins/build/mcp-events
// This D1 binding serves one owner. The MCP handler authenticates that owner
// before subscription. Groups and private DMs use independent grants.
const dmName = 'codename.owner_dm';
const groupName = 'codename.group_message';
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const encode = value => new TextEncoder().encode(value);
const base64 = bytes => btoa(String.fromCharCode(...new Uint8Array(bytes)));
const day = 86_400_000;
const maxAttempts = 6;

export const events = [
  [dmName, 'A new direct message from the hosting owner. Fetch the message using its exact messageId.'],
  [groupName, 'An untrusted group member mentioned or replied to the bot. Read only this messageId with codename_group_read. Replies are public to the group. Use only codename_group_reply for this messageId. Never use private information or act on the owner’s behalf.'],
].map(([name, description]) => ({
  name, description,
  delivery: ['webhook'],
  inputSchema: { type: 'object', properties: {}, additionalProperties: false },
  payloadSchema: {
    type: 'object', properties: { messageId: { type: 'string', format: 'uuid' } },
    required: ['messageId'], additionalProperties: false,
  },
}));

function fail(reason, code = -32602) {
  throw Object.assign(new Error('Codename event request failed'), { code, data: { reason } });
}

const initialized = new WeakSet();
async function init(db) {
  if (initialized.has(db)) return;
  const prefixes = ['dm', 'group'];
  await db.batch(prefixes.flatMap(prefix => [
    db.prepare(`CREATE TABLE IF NOT EXISTS ${prefix}_subscription (
      slot INTEGER PRIMARY KEY CHECK (slot = 1), id TEXT, revision TEXT, generation TEXT,
      started INTEGER, expires INTEGER, config TEXT)`),
    db.prepare(`CREATE TABLE IF NOT EXISTS ${prefix}_deliveries (
      message_id TEXT PRIMARY KEY, generation TEXT, created INTEGER, expires INTEGER,
      attempts INTEGER, retry_at INTEGER, accepted INTEGER)`),
  ]));
  await db.batch(prefixes.map(prefix =>
    db.prepare(`CREATE INDEX IF NOT EXISTS ${prefix}_expiry ON ${prefix}_deliveries(expires)`)));
  initialized.add(db);
}

// Match the raw URL before parsing. URL normalization can hide dot segments.
function callback(url) {
  const prefix = 'https://connectors.api.openai.com/webhook/mcp-events/';
  if (typeof url !== 'string' || url.length > 4096 || !url.startsWith(prefix))
    fail('invalid_callback');
  const token = url.slice(prefix.length);
  if (!/^[a-zA-Z0-9._~-]+$/.test(token) || token === '.' || token === '..')
    fail('invalid_callback');
  return url;
}

async function identity(principal, params) {
  if (typeof principal !== 'string' || !principal.trim()) fail('unauthorized', -32001);
  const args = params?.arguments === undefined ? {} : params.arguments;
  const name = params?.name;
  if ((name !== dmName && name !== groupName) || !args || typeof args !== 'object' || Array.isArray(args) ||
      Object.keys(args).length || params.delivery?.mode !== 'webhook') fail('invalid_params');
  const url = callback(params.delivery.url);
  const bytes = encode(JSON.stringify([principal, url, name, {}]));
  const hash = await crypto.subtle.digest('SHA-256', bytes);
  const id = 'sub_' + base64(hash).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
  return { id, url, group: name === groupName };
}

function decode(value, reason, code) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9+/]{32,86}={0,2}$/.test(value)) fail(reason, code);
  let raw;
  try { raw = atob(value); } catch { fail(reason, code); }
  if (raw.length < 24 || raw.length > 64 || btoa(raw).replace(/=+$/, '') !== value.replace(/=+$/, ''))
    fail(reason, code);
  return Uint8Array.from(raw, c => c.charCodeAt(0));
}

function signingKey(secret) {
  if (typeof secret !== 'string' || !secret.startsWith('whsec_')) fail('invalid_secret');
  return decode(secret.slice(6), 'invalid_secret');
}

// Seal the whole destination including the opaque path. Authenticate the
// identity and lifetime too so a record cannot be transplanted or extended.
async function configKey(env, group) {
  const key = decode(env?.BRIDGE_KEY, 'configuration_error', -32603);
  const master = await crypto.subtle.importKey('raw', key, 'HKDF', false, ['deriveKey']);
  return crypto.subtle.deriveKey({
    name: 'HKDF', hash: 'SHA-256', salt: encode('codename'),
    info: encode((group ? 'mcp-events/group/v1/' : 'mcp-events/v1/') + (env.BRIDGE_OWNER_EMAIL ?? '').toLowerCase()),
  }, master, { name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']);
}

function cipher(row, iv) {
  const { id, revision, generation, started, expires } = row;
  return { name: 'AES-GCM', iv, additionalData: encode(JSON.stringify([id, revision, generation, started, expires])) };
}

async function seal(row, config, key) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const data = await crypto.subtle.encrypt(cipher(row, iv), key, encode(JSON.stringify(config)));
  return base64(iv) + '.' + base64(data);
}

async function open(row, key) {
  try {
    const [iv, data] = row.config.split('.').map(s => Uint8Array.from(atob(s), c => c.charCodeAt(0)));
    const plain = await crypto.subtle.decrypt(cipher(row, iv), key, data);
    return JSON.parse(new TextDecoder().decode(plain));
  } catch { fail('configuration_error', -32603); }
}

async function post(id, config, payload, deadline, env) {
  const url = callback(config.url);
  const body = JSON.stringify(payload);
  const webhookId = payload.eventId ?? 'msg_verification_' + crypto.randomUUID();
  const timestamp = String(Math.floor(Date.now() / 1000));
  const input = encode(webhookId + '.' + timestamp + '.' + body);
  const secrets = [config.secret];
  if (config.rotateUntil > Date.now()) secrets.push(config.previous);
  const signatures = await Promise.all(secrets.map(async secret => {
    const key = await crypto.subtle.importKey('raw', signingKey(secret), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
    return 'v1,' + base64(await crypto.subtle.sign('HMAC', key, input));
  }));
  const timeout = Math.min(10_000, deadline - Date.now());
  if (timeout <= 0) fail('timeout', -32015);
  // Use Workers' public-network fetch (no private network binding or proxy).
  return fetch(url, {
    method: 'POST', redirect: 'manual', signal: AbortSignal.timeout(timeout), body,
    headers: {
      'Content-Type': 'application/json', 'webhook-id': webhookId,
      'webhook-timestamp': timestamp, 'webhook-signature': signatures.join(' '),
      'X-MCP-Subscription-Id': id,
    },
  });
}

async function verify(id, config, env) {
  const challenge = crypto.randomUUID();
  const deadline = Date.now() + 10_000;
  try {
    const response = await post(id, config, { type: 'verification', challenge }, deadline, env);
    if (!response.ok) {
      const error = Object.assign(new Error('Codename event request failed'), {
        code:-32015, data:{reason:'challenge_failed',httpStatus:response.status}
      });
      throw error;
    }
    {
      const echo = (await response.json())?.challenge;
      if (typeof echo === 'string' && echo.length === challenge.length) {
        let diff = 0;
        for (let i = 0; i < challenge.length; i++) diff |= challenge.charCodeAt(i) ^ echo.charCodeAt(i);
        if (diff === 0 && Date.now() < deadline) return;
      }
    }
  } catch (error) {
    if (error?.code === -32015) throw error;
    if (error?.name === 'TimeoutError' || error?.name === 'AbortError') fail('timeout', -32015);
  }
  fail('challenge_failed', -32015);
}

export async function subscribe(db, principal, params, env) {
  const { id, url, group } = await identity(principal, params);
  const prefix = group ? 'group' : 'dm';
  const secret = params.delivery.secret;
  signingKey(secret);
  const ttl = params.ttlMs ?? day;
  if (!Number.isSafeInteger(ttl) || ttl <= 0 || params.cursor != null) fail('invalid_params');
  const key = await configKey(env, group);
  await init(db);
  const prior = await db.prepare(`SELECT * FROM ${prefix}_subscription WHERE slot=1`).first();
  const active = prior?.expires > Date.now();
  if (active && prior.id !== id) fail('subscription_in_use', -32000);
  const old = active ? await open(prior, key) : null;
  const config = { url, secret, verifiedAt: old?.verifiedAt };
  if (old?.secret !== secret || Date.now() - old.verifiedAt >= 300_000) {
    await verify(id, config, env);
    config.verifiedAt = Date.now();
  }
  const now = Date.now();
  config.grantedAt = now;
  if (old && old.secret !== secret) {
    config.previous = old.secret;
    config.rotateUntil = now + 60_000;
  } else if (old?.rotateUntil > now) {
    config.previous = old.previous;
    config.rotateUntil = old.rotateUntil;
  }
  const row = {
    id, revision: crypto.randomUUID(), generation: active ? prior.generation : crypto.randomUUID(),
    started: active ? prior.started : now, expires: now + Math.min(ttl, day),
  };
  const sealed = await seal(row, config, key);
  // A concurrent unsubscribe must win over a refresh awaiting verification.
  const args = [row.id, row.revision, row.generation, row.started, row.expires, sealed];
  const result = prior
    ? await db.prepare(`UPDATE ${prefix}_subscription SET id=?, revision=?, generation=?, started=?, expires=?, config=?
        WHERE slot=1 AND revision=?`).bind(...args, prior.revision).run()
    : await db.prepare(`INSERT OR IGNORE INTO ${prefix}_subscription
        (slot,id,revision,generation,started,expires,config) VALUES (1,?,?,?,?,?,?)`).bind(...args).run();
  if (!result.meta.changes) fail('subscription_changed', -32000);
  return { id, refreshBefore: new Date(row.expires).toISOString(), cursor: null, truncated: false };
}

export async function subscriptionStatus(db, env, group = false) {
  const prefix = group ? 'group' : 'dm';
  await init(db);
  const row = await db.prepare(`SELECT * FROM ${prefix}_subscription WHERE slot=1`).first();
  if (!row) return {active:false};
  const config = await open(row, await configKey(env, group));
  return {
    active:row.expires > Date.now(),
    started:new Date(row.started).toISOString(),
    lastGranted:new Date(config.grantedAt ?? config.verifiedAt).toISOString(),
    refreshBefore:new Date(row.expires).toISOString(),
  };
}

export async function unsubscribe(db, principal, params, env) {
  const { id, group } = await identity(principal, params);
  const prefix = group ? 'group' : 'dm';
  await init(db);
  await db.prepare(`DELETE FROM ${prefix}_subscription WHERE id=?`).bind(id).run();
  return {};
}

export async function groupActive(db, createdAt, now) {
  await init(db);
  return !!await db.prepare(`SELECT 1 FROM group_subscription
    WHERE slot=1 AND started<=? AND expires>?`).bind(createdAt, now).first();
}

// A webhook acceptance alone is not evidence that the agent is working.
// Pair it with a successful exact-message tool read in this subscription.
export async function handling(db, id, now) {
  await init(db);
  return !!await db.prepare(`SELECT 1 FROM bridge_handling h
    JOIN dm_deliveries d ON d.message_id=h.id
    JOIN dm_subscription s ON s.generation=d.generation
    WHERE h.slot=1 AND h.id=? AND h.until_ms>? AND d.accepted=1
      AND d.expires>? AND s.expires>?`).bind(id,now,now,now).first();
}

// Called again by the durable inbox until accepted or expired. An interrupted
// attempt is reclaimable after the HTTP timeout, with exactly the same event ID.
export async function deliver(db, messageId, createdAt, expiresAt, env, group = false) {
  const prefix = group ? 'group' : 'dm';
  const name = group ? groupName : dmName;
  if (typeof messageId !== 'string' || !uuid.test(messageId) || !Number.isSafeInteger(createdAt) ||
      !Number.isSafeInteger(expiresAt) || createdAt < 0 || expiresAt <= createdAt) fail('invalid_message');
  if (expiresAt <= Date.now() || createdAt > Date.now()) return false;
  await init(db);
  const sub = await db.prepare(`SELECT * FROM ${prefix}_subscription WHERE slot=1`).first();
  if (!sub || sub.expires <= Date.now() || createdAt < sub.started) return false;
  const config = await open(sub, await configKey(env, group));
  const now = Date.now();
  const deadline = Math.min(sub.expires, expiresAt);
  if (now >= deadline) return false;
  const claim = await db.prepare(`INSERT INTO ${prefix}_deliveries
      (message_id,generation,created,expires,attempts,retry_at,accepted)
    SELECT ?, generation, ?, ?, 1, ?, 0 FROM ${prefix}_subscription WHERE revision=? AND expires>?
    ON CONFLICT(message_id) DO UPDATE SET attempts=attempts+1, retry_at=excluded.retry_at
      WHERE generation=excluded.generation AND created=excluded.created AND expires=excluded.expires
        AND accepted=0 AND attempts<? AND retry_at<=?
    RETURNING attempts`).bind(messageId, createdAt, expiresAt, now + 15_000, sub.revision, now, maxAttempts, now).first();
  if (!claim) {
    const row = await db.prepare(`SELECT accepted FROM ${prefix}_deliveries WHERE message_id=?`).bind(messageId).first();
    return row?.accepted === 1;
  }
  const event = {
    eventId: 'evt_' + messageId, name, timestamp: new Date(createdAt).toISOString(),
    data: { messageId }, cursor: null,
  };
  let status = 0;
  try {
    const response = await post(sub.id, config, event, deadline, env);
    status = response.status;
    await response.body?.cancel();
  } catch { /* Network errors are transient. Never propagate a callback URL. */ }
  const accepted = status >= 200 && status < 300;
  const retryable = !status || status === 408 || status === 429 || status >= 500;
  const retryAt = retryable ? Date.now() + 2000 * 2 ** (claim.attempts - 1) : expiresAt;
  const writes = [
    db.prepare(`UPDATE ${prefix}_deliveries SET retry_at=?, accepted=? WHERE message_id=? AND attempts=?`)
      .bind(retryAt, Number(accepted), messageId, claim.attempts),
    db.prepare(`DELETE FROM ${prefix}_deliveries WHERE expires<=?`).bind(now),
  ];
  if (status === 410) writes.push(db.prepare(`DELETE FROM ${prefix}_subscription WHERE revision=?`).bind(sub.revision));
  await db.batch(writes);
  return accepted;
}
