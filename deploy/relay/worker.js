// mnm-sender-relay: tiny authenticated key/value mailbox between the box and the Render worker.
// Cloudflare Worker + one KV namespace (binding RELAY). No secrets in this file: only the
// SHA-256 hashes of the two bearer tokens are bound (plain_text BOX_TOKEN_SHA256 / WORKER_TOKEN_SHA256).
//
//   GET    /v1/obj/<key>            read a value (404 if missing)
//   PUT    /v1/obj/<key>            write a value (body = bytes, <= 20 MB)
//   DELETE /v1/obj/<key>            delete
//   GET    /v1/list?prefix=<p>      list keys (JSON array of names)
//   GET    /v1/list?prefix=<p>&source=kv   force a real KV list (one-time seeding / reconciliation only)
//
// Roles: box    -> may write box/* and inbox/*, delete box/* and inbox/*
//        worker -> may write outbox/*, delete inbox/* (but never the index)
// Both may read and list everything. Anything else is 403. Unauthenticated is 401.
//
// KV list budget (free plan: 1,000 list ops/day): inbox/index.json is the box-maintained index of pending
// inbox/drafts/* and inbox/cmd/* keys (only the box writes inbox/*, so it has a single writer). A list whose prefix
// is under inbox/ is answered from that index, keeping only keys that still exist (KV reads, not list ops), so
// steady-state polling costs zero list ops even for clients that still call /v1/list. A real KV list happens only
// with source=kv, for a prefix outside inbox/, when the index is missing or malformed, or when more than
// INDEX_MAX_CHECKS entries would have to be checked (then one list op is cheaper than that many reads).
const KEY_RE = /^(box|inbox|outbox)\/[A-Za-z0-9._\/-]{1,180}$/;
const INDEX_KEY = "inbox/index.json";
const INDEX_ENTRY_RE = /^inbox\/(drafts|cmd)\/[A-Za-z0-9._-]{1,120}\.json$/;
const INDEX_MAX_ENTRIES = 5000;
const INDEX_MAX_CHECKS = 200;

async function sha256hex(s) {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function eq(a, b) {
  if (a.length !== b.length) return false;
  let r = 0;
  for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}

async function role(req, env) {
  const h = req.headers.get("Authorization") || "";
  if (!h.startsWith("Bearer ")) return null;
  const hex = await sha256hex(h.slice(7).trim());
  if (env.BOX_TOKEN_SHA256 && eq(hex, env.BOX_TOKEN_SHA256)) return "box";
  if (env.WORKER_TOKEN_SHA256 && eq(hex, env.WORKER_TOKEN_SHA256)) return "worker";
  return null;
}

function canWrite(r, key) {
  return r === "box" ? key.startsWith("box/") || key.startsWith("inbox/") : key.startsWith("outbox/");
}

function canDelete(r, key) {
  if (key === INDEX_KEY) return r === "box"; // the worker deletes processed inbox keys, never the box's index
  return r === "box" ? key.startsWith("box/") || key.startsWith("inbox/") : key.startsWith("inbox/");
}

// A valid index: {"keys": [<inbox/drafts|cmd/<id>.json>, ...], ...}. Returns the key array or null.
function indexKeys(obj) {
  if (!obj || typeof obj !== "object" || !Array.isArray(obj.keys) || obj.keys.length > INDEX_MAX_ENTRIES) return null;
  return obj.keys.every((k) => typeof k === "string" && INDEX_ENTRY_RE.test(k)) ? obj.keys : null;
}

async function kvList(env, prefix) {
  const names = [];
  let cursor;
  do {
    const page = await env.RELAY.list({ prefix, cursor });
    page.keys.forEach((k) => names.push(k.name));
    cursor = page.list_complete ? undefined : page.cursor;
  } while (cursor);
  return names;
}

// Names under an inbox/ prefix from the index (no list op), or null when a real list is needed.
async function listFromIndex(env, prefix) {
  let keys;
  try {
    keys = indexKeys(await env.RELAY.get(INDEX_KEY, { type: "json" }));
  } catch (e) {
    keys = null; // malformed JSON
  }
  if (!keys) return null;
  const wanted = [...new Set(keys)].filter((k) => k.startsWith(prefix)).sort();
  if (wanted.length > INDEX_MAX_CHECKS) return null;
  const names = [];
  for (const k of wanted) {
    if ((await env.RELAY.get(k, { type: "arrayBuffer" })) !== null) names.push(k); // same answer a KV list gives
  }
  if (INDEX_KEY.startsWith(prefix)) names.push(INDEX_KEY);
  return names.sort();
}

const J = (o, s = 200) => new Response(JSON.stringify(o), { status: s, headers: { "content-type": "application/json" } });

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    const r = await role(req, env);
    if (!r) return J({ error: "unauthorized" }, 401);
    if (url.pathname === "/v1/list" && req.method === "GET") {
      const prefix = url.searchParams.get("prefix") || "";
      if (url.searchParams.get("source") !== "kv" && prefix.startsWith("inbox/")) {
        const names = await listFromIndex(env, prefix);
        if (names) return J(names);
      }
      return J(await kvList(env, prefix));
    }
    if (!url.pathname.startsWith("/v1/obj/")) return J({ error: "not found" }, 404);
    const key = decodeURIComponent(url.pathname.slice("/v1/obj/".length));
    if (!KEY_RE.test(key) || key.includes("..")) return J({ error: "bad key" }, 400);
    if (req.method === "GET") {
      const v = await env.RELAY.get(key, { type: "arrayBuffer" });
      return v === null ? J({ error: "missing" }, 404) : new Response(v, { headers: { "content-type": "application/octet-stream" } });
    }
    if (req.method === "PUT") {
      if (!canWrite(r, key)) return J({ error: "forbidden" }, 403);
      const body = await req.arrayBuffer();
      if (body.byteLength > 20 * 1024 * 1024) return J({ error: "too large" }, 413);
      if (key === INDEX_KEY) {
        let obj = null;
        try {
          obj = JSON.parse(new TextDecoder().decode(body));
        } catch (e) {
          obj = null;
        }
        if (!indexKeys(obj)) return J({ error: "bad index" }, 400);
      }
      await env.RELAY.put(key, body);
      return J({ ok: true, bytes: body.byteLength });
    }
    if (req.method === "DELETE") {
      if (!canDelete(r, key)) return J({ error: "forbidden" }, 403);
      await env.RELAY.delete(key);
      return J({ ok: true });
    }
    return J({ error: "method" }, 405);
  },
};
