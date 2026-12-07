"""Minimal stdlib client for the mnm-sender-relay Cloudflare Worker (see deploy/relay/worker.js).

The bearer token is passed in by the caller (env MNM_RELAY_TOKEN on Render; the box reads
secrets-backup/relay_tokens.env). It is never printed or logged.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "https://mnm-sender-relay.mnmwebsitesforyou.workers.dev"


class RelayError(Exception):
    pass


class Relay:
    def __init__(self, token, base_url=DEFAULT_URL, timeout=60, opener=None):
        if not token:
            raise RelayError("no relay token")
        self._token = token
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self._open = opener or urllib.request.urlopen

    def __repr__(self):  # never show the token
        return "Relay(%s)" % self.base

    def _req(self, method, path, data=None, ok404=False, tries=3):
        url = self.base + path
        last = None
        for n in range(tries):
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Authorization", "Bearer " + self._token)
            req.add_header("User-Agent", "mnm-sender-relay-client/1")
            if data is not None:
                req.add_header("Content-Type", "application/octet-stream")
            try:
                with self._open(req, timeout=self.timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code == 404 and ok404:
                    return None
                if e.code in (401, 403, 400, 413):
                    raise RelayError("%s %s -> HTTP %d" % (method, path.split("?")[0], e.code))
                last = "HTTP %d" % e.code
            except (urllib.error.URLError, OSError) as e:
                last = type(e).__name__
            time.sleep(2 * (n + 1))
        raise RelayError("%s %s failed: %s" % (method, path.split("?")[0], last))

    @staticmethod
    def _k(key):
        return "/v1/obj/" + urllib.parse.quote(key, safe="/._-")

    def get(self, key):
        """bytes, or None when the key does not exist."""
        return self._req("GET", self._k(key), ok404=True)

    def get_json(self, key, default=None):
        b = self.get(key)
        return default if b is None else json.loads(b.decode("utf-8"))

    def put(self, key, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self._req("PUT", self._k(key), data=data)

    def put_json(self, key, obj):
        self.put(key, json.dumps(obj, indent=1, ensure_ascii=False))

    def delete(self, key):
        self._req("DELETE", self._k(key))

    def list(self, prefix="", source=None):
        """Key names under prefix. For inbox/* the relay Worker answers from the box-maintained index
        (inbox/index.json) without a KV list operation; source="kv" forces a real KV list (one-time seeding /
        reconciliation only: KV list ops are capped at 1,000/day on the free plan)."""
        q = "/v1/list?prefix=" + urllib.parse.quote(prefix, safe="")
        if source == "kv":
            q += "&source=kv"
        return json.loads(self._req("GET", q).decode())
