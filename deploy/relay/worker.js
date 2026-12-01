// mnm-sender-relay: tiny authenticated key/value mailbox between the box and the Render worker.
// Cloudflare Worker + one KV namespace (binding RELAY). No secrets in this file: only the
// SHA-256 hashes of the two bearer tokens are bound (plain_text BOX_TOKEN_SHA256 / WORKER_TOKEN_SHA256).
//
//   GET    /v1/obj/<key>            read a value (404 if missing)
//   PUT    /v1/obj/<key>            write a value (body = bytes, <= 20 MB)
//   DELETE /v1/obj/<key>            delete
//   GET    /v1/list?prefix=<p>      list keys (JSON array of names)
//
// Roles: box    -> may write box/* and inbox/*, delete box/* and inbox/*
//        worker -> may write outbox/*, delete inbox/*
// Both may read and list everything. Anything else is 403. Unauthenticated is 401.
const KEY_RE = /^(box|inbox|outbox)\/[A-Za-z0-9._\/-]{1,180}$/;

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
  return r === "box" ? key.startsWith("box/") || key.startsWith("inbox/") : key.startsWith("inbox/");
}

const J = (o, s = 200) => new Response(JSON.stringify(o), { status: s, headers: { "content-type": "application/json" } });

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    const r = await role(req, env);
    if (!r) return J({ error: "unauthorized" }, 401);
    if (url.pathname === "/v1/list" && req.method === "GET") {
      const prefix = url.searchParams.get("prefix") || "";
      const names = [];
      let cursor;
      do {
        const page = await env.RELAY.list({ prefix, cursor });
        page.keys.forEach((k) => names.push(k.name));
        cursor = page.list_complete ? undefined : page.cursor;
      } while (cursor);
      return J(names);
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
