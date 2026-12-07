"""Relay index (2026-12-07): replace KV-list polling with inbox/index.json so Cloudflare KV list ops (free plan:
1,000/day; the old 2 lists per 5-minute sync used ~570-712/day) drop to ~zero, within the free write/read limits.

Covers the box-owned index (deploy/box_relay.py RelayIndex), the worker's index-first sync (deploy/relay_sync.py),
the client (deploy/relay_client.py) and the Cloudflare Worker itself (deploy/relay/worker.js, run under Node with a
fake KV that counts list calls). No network, no email, no real tokens."""
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import test_relay as TR  # FakeRelay, draft(), make_data_dir(), ok_verify, LEADS_HDR (module import: no test re-run)

RS, BR, RC, send = TR.RS, TR.BR, TR.RC, TR.send
DEPLOY = TR.DEPLOY
INDEX = RS.INDEX_KEY


class CountingRelay(TR.FakeRelay):
    """FakeRelay that records every operation; `forbid_list` makes any list() call fail the test."""

    def __init__(self):
        super().__init__()
        self.ops = []
        self.forbid_list = False
        self.fail_put = set()

    def get(self, k):
        self.ops.append(("get", k))
        return super().get(k)

    def get_json(self, k, default=None):
        b = self.get(k)
        return default if b is None else json.loads(b)

    def put(self, k, b):
        self.ops.append(("put", k))
        if k in self.fail_put:
            self.fail_put.discard(k)
            raise RC.RelayError("PUT %s -> HTTP 503" % k)
        super().put(k, b)

    def delete(self, k):
        self.ops.append(("delete", k))
        super().delete(k)

    def list(self, prefix="", source=None):
        self.ops.append(("list", prefix, source))
        if self.forbid_list:
            raise AssertionError("KV list called on the steady-state path (%s, %s)" % (prefix, source))
        return super().list(prefix, source)

    def count(self, op, key=None):
        return sum(1 for o in self.ops if o[0] == op and (key is None or o[1] == key))

    def mark(self):
        self.ops = []

    def inbox_data_keys(self):
        return [k for k in self.list_quiet("inbox/") if k != INDEX]

    def list_quiet(self, prefix):
        return TR.FakeRelay.list(self, prefix)

    def index_keys(self):
        b = TR.FakeRelay.get(self, INDEX)
        return None if b is None else json.loads(b)["keys"]


class Base(unittest.TestCase):
    def setUp(self):
        self.r = CountingRelay()
        # box side
        self.root = tempfile.mkdtemp(prefix="mnm-idx-box-")
        with open(os.path.join(self.root, "leads.csv"), "w", newline="") as fh:
            fh.write(TR.LEADS_HDR + "".join("Relay Biz %d,,owner%d@relay%d.com,GA,,\r\n" % (n, n, n) for n in range(1, 30)))
        with open(os.path.join(self.root, "queue.json"), "w") as fh:
            json.dump([], fh)
        with open(os.path.join(self.root, "suppression.csv"), "w") as fh:
            fh.write("email,reason,date\n")
        self.box = BR.Box(self.root, self.r, out=self.out_box)
        self.box_out = []
        # worker side
        self.dir, self.cfg = TR.make_data_dir()
        self.ran = []
        self.ws = self.new_worker()
        self.patch = mock.patch.object(send.verify_email, "verify", TR.ok_verify)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def out_box(self, s):
        self.box_out.append(s)

    def new_worker(self):
        return RS.WorkerSync(self.r, self.dir, self.cfg, "live", log=lambda s: None,
                             run_child=lambda args: (self.ran.append(args) or (0, "ok")))

    def queued(self):
        p = os.path.join(self.dir, "queue-v2.json")
        return [x["to"] for x in json.load(open(p))] if os.path.exists(p) else []

    def ledger(self):
        return json.load(open(os.path.join(self.root, BR.LEDGER_NAME)))


class BoxIndex(Base):
    def test_submit_and_cmd_publish_index_after_the_key(self):
        self.box.submit([TR.draft(1)], "d-a")
        self.box.cmd("status")
        keys = self.r.index_keys()
        self.assertEqual(len(keys), 2)
        self.assertIn("inbox/drafts/d-a.json", keys)
        self.assertTrue(any(k.startswith("inbox/cmd/c-") for k in keys))
        puts = [o[1] for o in self.r.ops if o[0] == "put" and o[1].startswith("inbox/")]
        self.assertLess(puts.index("inbox/drafts/d-a.json"), puts.index(INDEX))      # key first, then index
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.root, BR.LEDGER_NAME)).st_mode), 0o600)
        self.assertEqual(sorted(self.ledger()["keys"]), sorted(keys))
        self.assertEqual(self.r.count("list"), 1)                                   # the one-time seed only
        self.assertEqual(self.r.ops[[o[0] for o in self.r.ops].index("list")], ("list", "inbox/", "kv"))

    def test_seed_unions_preindex_keys_and_an_existing_remote_index_with_one_list(self):
        self.r.put_json("inbox/drafts/d-old.json", [TR.draft(3)])                   # written by the old box code
        self.r.put_json("inbox/cmd/c-old.json", {"cmd": "status"})
        self.r.put_json(INDEX, {"v": 1, "keys": ["inbox/drafts/d-elsewhere.json"]})
        self.r.mark()
        self.box.submit([TR.draft(1)], "d-new")
        self.assertEqual(sorted(self.r.index_keys()), ["inbox/cmd/c-old.json", "inbox/drafts/d-elsewhere.json",
                                                       "inbox/drafts/d-new.json", "inbox/drafts/d-old.json"])
        self.assertEqual(self.r.count("list"), 1)
        self.r.mark()
        self.box.cmd("status")
        self.assertEqual(self.r.count("list"), 0)                                   # never again

    def test_publish_only_on_change(self):
        self.box.submit([TR.draft(1)], "d-a")
        self.r.mark()
        self.box.index.update()
        self.assertEqual(self.r.count("put", INDEX), 0)

    def test_failed_publish_is_retried_by_the_next_box_command(self):
        self.box.index.update()                                                     # seed + publish empty index
        self.r.fail_put.add(INDEX)
        self.box.submit([TR.draft(1)], "d-a")                                       # data key stored, index put fails
        self.assertIn("inbox/drafts/d-a.json", self.r.d)
        self.assertNotIn("inbox/drafts/d-a.json", self.r.index_keys())
        self.assertTrue(any("relay index publish failed (RelayError)" in s for s in self.box_out))
        self.assertIn("inbox/drafts/d-a.json", self.ledger()["keys"])
        self.box.pull(save_dir=os.path.join(self.root, "relay-out"))                # no status yet: still republishes
        self.assertIn("inbox/drafts/d-a.json", self.r.index_keys())

    def test_remote_index_lost_is_republished_on_pull(self):
        self.box.submit([TR.draft(1)], "d-a")
        TR.FakeRelay.delete(self.r, INDEX)
        self.box.pull(save_dir=os.path.join(self.root, "relay-out"))
        self.assertEqual(self.r.index_keys(), ["inbox/drafts/d-a.json"])

    def test_stale_entries_dropped_only_when_the_key_is_gone(self):
        self.box.submit([TR.draft(1)], "d-gone")
        self.box.submit([TR.draft(2)], "d-still")
        led = self.ledger()
        old = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat(timespec="seconds")
        led["keys"] = {k: old for k in led["keys"]}
        BR._write600(os.path.join(self.root, BR.LEDGER_NAME), json.dumps(led).encode())
        TR.FakeRelay.delete(self.r, "inbox/drafts/d-gone.json")
        self.box.index.update(prune_stale=True)
        self.assertEqual(self.r.index_keys(), ["inbox/drafts/d-still.json"])

    def test_reseed_keeps_what_the_ledger_knew(self):
        self.box.submit([TR.draft(1)], "d-a")
        TR.FakeRelay.delete(self.r, "inbox/drafts/d-a.json")       # e.g. not yet visible in this location
        self.r.put_json("inbox/cmd/c-orphan.json", {"cmd": "status"})
        self.box.index.update(reseed=True)
        self.assertEqual(sorted(self.r.index_keys()), ["inbox/cmd/c-orphan.json", "inbox/drafts/d-a.json"])

    def test_invalid_names_never_enter_the_index(self):
        self.box.index.update(add=["inbox/drafts/../x.json", "box/leads.csv", "inbox/index.json", "inbox/cmd/ok.json"])
        self.assertEqual(self.r.index_keys(), ["inbox/cmd/ok.json"])

    def test_old_worker_prefixes_never_see_the_index(self):
        """An old Render worker lists inbox/drafts/ and inbox/cmd/ only, so the index is never taken for a draft."""
        self.box.submit([TR.draft(1)], "d-a")
        self.assertNotIn(INDEX, self.r.list_quiet("inbox/drafts/") + self.r.list_quiet("inbox/cmd/"))
        self.assertFalse(INDEX.startswith(RS.INBOX_PREFIXES))


class WorkerIndex(Base):
    def test_first_sync_reconciles_once_then_never_lists(self):
        self.r.put_json("inbox/drafts/d-old.json", [TR.draft(3)])                   # pre-index leftover, no ledger
        self.box.index.update()                                                     # box seeds -> index has d-old
        TR.FakeRelay.put(self.r, "inbox/cmd/c-late.json", json.dumps({"cmd": "status"}).encode())  # old box, after seed
        self.r.mark()
        self.ws.sync()
        self.assertEqual(self.r.ops.count(("list", "inbox/", "kv")), 1)            # the one-time reconciliation
        self.assertEqual(self.queued(), ["owner3@relay3.com"])
        self.assertIn("c-late", json.load(open(os.path.join(self.dir, "relay-state.json")))["cmds"])
        self.assertEqual(self.r.inbox_data_keys(), [])
        self.r.forbid_list = True                                                    # from now on: no list, ever
        self.box.submit([TR.draft(1)], "d-a")
        self.box.cmd("status")
        self.ws.sync()
        self.new_worker().sync()                                                     # also after a restart
        self.assertEqual(sorted(self.queued()), ["owner1@relay1.com", "owner3@relay3.com"])
        self.assertEqual(self.r.inbox_data_keys(), [])
        self.assertEqual(len(self.ran), 2)

    def test_no_index_yet_falls_back_to_one_list_per_sync(self):
        self.r.put_json("inbox/drafts/d-1.json", [TR.draft(1)])                     # old box code, no index
        self.r.mark()
        self.ws.sync()
        self.assertEqual([o for o in self.r.ops if o[0] == "list"], [("list", "inbox/", None)])
        self.assertEqual(self.queued(), ["owner1@relay1.com"])

    def test_full_cycle_index_consistent_after_put_and_delete(self):
        self.box.submit([TR.draft(1)], "d-a")
        self.box.cmd("status")
        self.ws.sync()                                                               # processes + deletes both keys
        self.assertEqual(len(self.r.index_keys()), 2)                                # worker never writes the index
        self.box.pull(save_dir=os.path.join(self.root, "relay-out"))                 # box prunes processed ids
        self.assertEqual(self.r.index_keys(), [])
        self.assertEqual(self.ledger()["keys"], {})
        self.assertEqual(self.r.list_quiet("inbox/"), [INDEX])

    def test_processed_entries_still_in_the_index_cost_nothing(self):
        self.box.submit([TR.draft(1)], "d-a")
        self.box.cmd("status")
        self.ws.sync()
        self.r.mark()
        self.r.forbid_list = True
        for _ in range(5):                                                           # box has not pulled yet
            self.ws.sync()
        data_ops = [o for o in self.r.ops if o[0] in ("get", "delete", "put") and o[1].startswith("inbox/")
                    and o[1] != INDEX]
        self.assertEqual(data_ops, [])                                               # no deletes, no reads per entry
        self.assertEqual(self.r.count("get", INDEX), 5)                              # one index read per sync
        self.assertEqual(len(self.ran), 1)                                           # the command ran exactly once

    def test_listed_but_not_yet_readable_is_retried_not_lost(self):
        self.box.index.update()
        self.ws.sync()                                                               # reconciled
        self.box.index.update(add=["inbox/drafts/d-late.json", "inbox/cmd/c-late.json"])
        self.ws.sync()                                                               # data not visible yet
        st = json.load(open(os.path.join(self.dir, "relay-state.json")))
        self.assertNotIn("d-late", st["drafts"])
        self.assertNotIn("c-late", st["cmds"])
        self.assertIn("inbox/drafts/d-late.json", st["missing"])
        self.r.put_json("inbox/drafts/d-late.json", [TR.draft(4)])
        self.r.put_json("inbox/cmd/c-late.json", {"cmd": "status"})
        self.ws.sync()
        self.assertEqual(self.queued(), ["owner4@relay4.com"])
        self.assertEqual(len(self.ran), 1)
        self.assertEqual(json.load(open(os.path.join(self.dir, "relay-state.json")))["missing"], {})

    def test_vanished_after_24h_is_recorded_and_pruned_by_the_box(self):
        self.box.index.update(add=["inbox/drafts/d-ghost.json"])
        self.ws.sync()
        p = os.path.join(self.dir, "relay-state.json")
        st = json.load(open(p))
        st["missing"]["inbox/drafts/d-ghost.json"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        json.dump(st, open(p, "w"))
        ws = self.new_worker()
        ws.sync()
        self.assertIn("vanished", ws.state["drafts"]["d-ghost"]["error"])
        self.box.pull(save_dir=os.path.join(self.root, "relay-out"))
        self.assertEqual(self.r.index_keys(), [])

    def test_bad_json_draft_does_not_block_the_sync(self):
        self.box.index.update()
        self.ws.sync()
        self.r.put("inbox/drafts/d-bad.json", "{not json")
        self.box.index.update(add=["inbox/drafts/d-bad.json"])
        self.box.cmd("status")
        self.ws.sync()
        self.assertEqual(self.ws.state["drafts"]["d-bad"]["queued"], 0)
        self.assertEqual(len(self.ran), 1)                                           # the command still ran
        self.assertEqual(self.r.inbox_data_keys(), [])

    def test_existing_contracts_unchanged(self):
        """Same results the callers saw before: queued/rejected counts in status, keys removed, show-cmd works."""
        self.box.submit([TR.draft(1), dict(TR.draft(2), state="ZZ")], "d-mix")
        cid = self.box.cmd("status")
        self.ws.sync()
        st = self.r.get_json("outbox/status.json")
        self.assertEqual((st["drafts"]["d-mix"]["submitted"], st["drafts"]["d-mix"]["queued"]), (2, 1))
        self.assertEqual(st["cmds"][cid]["rc"], 0)
        self.assertEqual(self.r.inbox_data_keys(), [])


class DayBudget(Base):
    def test_a_busy_send_day_stays_far_inside_the_free_plan(self):
        """288 syncs (every 5 min) + 8 hourly box runs (pull, submit, cmd) + after-send syncs."""
        self.box.index.update()                                                      # rollout: seed once
        self.ws.sync()                                                               # reconcile once
        self.r.mark()
        self.r.forbid_list = True
        # box ids have 1-second resolution and this simulated day runs in well under a second: number them
        seq = iter(range(1, 1000))
        idp = mock.patch.object(BR, "new_id", lambda prefix: "%s-sim-%03d" % (prefix, next(seq)))
        idp.start()
        self.addCleanup(idp.stop)
        n = 0
        for i in range(288):
            if i % 12 == 0 and 9 <= i // 12 <= 16:                                   # 9 AM-4 PM ET: hourly routine
                self.box.pull(save_dir=os.path.join(self.root, "relay-out"))
                n += 1
                self.box.submit([TR.draft(n)], "d-h%02d" % n)
                self.box.cmd("status")
            self.ws.sync()
            if i % 12 == 1 and 9 <= i // 12 <= 16:
                self.ws.sync()                                                       # extra sync after a send run
        lists = self.r.count("list")
        writes = self.r.count("put") + self.r.count("delete")
        reads = self.r.count("get")
        self.assertEqual(lists, 0)
        self.assertLess(writes, 200, writes)                                         # cap 1,000/day
        self.assertLess(reads, 5000, reads)                                          # cap 100,000/day
        self.assertEqual(len(self.queued()), 8)
        self.assertEqual(len(self.ran), 8)


class Client(unittest.TestCase):
    def test_list_source_parameter(self):
        urls = []

        class Resp:
            def read(self):
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(req, timeout=0):
            urls.append(req.full_url)
            return Resp()
        r = RC.Relay("tok-x", "https://relay.invalid", opener=opener)
        r.list("inbox/drafts/")
        r.list("inbox/", source="kv")
        self.assertEqual(urls, ["https://relay.invalid/v1/list?prefix=inbox%2Fdrafts%2F",
                                "https://relay.invalid/v1/list?prefix=inbox%2F&source=kv"])


# --------------------------------------------------------------------------- #
# deploy/relay/worker.js under Node with a fake KV (counts list ops)
# --------------------------------------------------------------------------- #
HARNESS = r"""
import worker from "./worker.mjs";
const enc = new TextEncoder(), dec = new TextDecoder();
async function sha(s) {
  const d = await crypto.subtle.digest("SHA-256", enc.encode(s));
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
}
const kv = new Map();
const calls = { list: 0, get: 0, put: 0, delete: 0 };
const RELAY = {
  async get(k, o) {
    calls.get++;
    if (!kv.has(k)) return null;
    const v = kv.get(k), t = (o && o.type) || "text";
    if (t === "json") return JSON.parse(dec.decode(v));
    if (t === "arrayBuffer") return v.slice().buffer;
    return dec.decode(v);
  },
  async put(k, v) { calls.put++; kv.set(k, new Uint8Array(v)); },
  async delete(k) { calls.delete++; kv.delete(k); },
  async list({ prefix, cursor }) {
    calls.list++;
    const all = [...kv.keys()].filter((k) => k.startsWith(prefix)).sort();
    const start = cursor ? Number(cursor) : 0, page = all.slice(start, start + 2);
    const done = start + 2 >= all.length;
    return { keys: page.map((name) => ({ name })), list_complete: done, cursor: done ? undefined : String(start + 2) };
  },
};
const env = { RELAY, BOX_TOKEN_SHA256: await sha("box-tok-test"), WORKER_TOKEN_SHA256: await sha("worker-tok-test") };
async function call(role, method, path, body) {
  const headers = role ? { Authorization: "Bearer " + (role === "box" ? "box-tok-test" : "worker-tok-test") } : {};
  const before = calls.list;
  const res = await worker.fetch(new Request("https://relay.test" + path, { method, headers, body }), env);
  const text = await res.text();
  let json = null;
  try { json = JSON.parse(text); } catch (e) {}
  return { status: res.status, json, lists: calls.list - before };
}
const idx = (keys) => JSON.stringify({ v: 1, keys });
const out = {};
out.put_d1 = await call("box", "PUT", "/v1/obj/inbox/drafts/d-1.json", "[]");
out.put_c1 = await call("box", "PUT", "/v1/obj/inbox/cmd/c-1.json", "{}");
out.put_d2 = await call("box", "PUT", "/v1/obj/inbox/drafts/d-2.json", "[]");
out.noindex_list = await call("worker", "GET", "/v1/list?prefix=inbox/drafts/");
out.put_index = await call("box", "PUT", "/v1/obj/inbox/index.json",
  idx(["inbox/drafts/d-1.json", "inbox/drafts/d-2.json", "inbox/cmd/c-1.json", "inbox/drafts/d-stale.json"]));
out.idx_drafts = await call("worker", "GET", "/v1/list?prefix=inbox/drafts/");
out.idx_cmd = await call("worker", "GET", "/v1/list?prefix=inbox/cmd/");
out.idx_inbox = await call("box", "GET", "/v1/list?prefix=inbox/");
out.kv_forced = await call("worker", "GET", "/v1/list?prefix=inbox/&source=kv");
out.outbox_list = await call("worker", "GET", "/v1/list?prefix=outbox/");
out.worker_put_index = await call("worker", "PUT", "/v1/obj/inbox/index.json", idx([]));
out.worker_del_index = await call("worker", "DELETE", "/v1/obj/inbox/index.json");
out.worker_del_d1 = await call("worker", "DELETE", "/v1/obj/inbox/drafts/d-1.json");
out.after_delete = await call("worker", "GET", "/v1/list?prefix=inbox/drafts/");
out.worker_put_inbox = await call("worker", "PUT", "/v1/obj/inbox/drafts/x.json", "[]");
out.worker_put_outbox = await call("worker", "PUT", "/v1/obj/outbox/status.json", "{}");
out.box_put_outbox = await call("box", "PUT", "/v1/obj/outbox/status.json", "{}");
out.bad_json = await call("box", "PUT", "/v1/obj/inbox/index.json", "{not json");
out.bad_entry = await call("box", "PUT", "/v1/obj/inbox/index.json", idx(["box/leads.csv"]));
out.bad_shape = await call("box", "PUT", "/v1/obj/inbox/index.json", JSON.stringify({ keys: "inbox/cmd/c-1.json" }));
out.still_valid = await call("worker", "GET", "/v1/list?prefix=inbox/cmd/");
out.unauth = await call(null, "GET", "/v1/list?prefix=inbox/");
out.get_c1 = await call("worker", "GET", "/v1/obj/inbox/cmd/c-1.json");
const many = Array.from({ length: 201 }, (_, i) => "inbox/drafts/m-" + i + ".json");
out.put_big = await call("box", "PUT", "/v1/obj/inbox/index.json", idx(many));
out.big_list = await call("worker", "GET", "/v1/list?prefix=inbox/drafts/");
kv.set("inbox/index.json", enc.encode("{corrupt"));
out.corrupt_list = await call("worker", "GET", "/v1/list?prefix=inbox/cmd/");
out.put_index2 = await call("box", "PUT", "/v1/obj/inbox/index.json", idx(["inbox/cmd/c-1.json"]));
out.box_del_index = await call("box", "DELETE", "/v1/obj/inbox/index.json");
out.gone_list = await call("worker", "GET", "/v1/list?prefix=inbox/cmd/");
console.log(JSON.stringify(out));
"""


class WorkerJs(unittest.TestCase):
    SRC = os.path.join(DEPLOY, "relay", "worker.js")

    def test_worker_js_serves_inbox_lists_from_the_index(self):
        node = shutil.which("node")
        if node is None:  # no Node on this machine: check the source instead (never skipped)
            src = open(self.SRC).read()
            self.assertIn('url.searchParams.get("source") !== "kv" && prefix.startsWith("inbox/")', src)
            self.assertEqual(src.count("env.RELAY.list("), 1)
            self.assertIn('if (key === INDEX_KEY) return r === "box";', src)
            return
        d = tempfile.mkdtemp(prefix="mnm-workerjs-")
        try:
            shutil.copyfile(self.SRC, os.path.join(d, "worker.mjs"))
            with open(os.path.join(d, "harness.mjs"), "w") as fh:
                fh.write(HARNESS)
            p = subprocess.run([node, "harness.mjs"], cwd=d, capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr[-2000:])
            o = json.loads(p.stdout)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        # rollout: no index yet -> real KV list (paginated), same answer as before
        self.assertEqual(o["noindex_list"]["json"], ["inbox/drafts/d-1.json", "inbox/drafts/d-2.json"])
        self.assertGreaterEqual(o["noindex_list"]["lists"], 1)
        # steady state: served from the index, zero KV list ops, stale entries filtered out
        self.assertEqual(o["put_index"]["status"], 200)
        self.assertEqual((o["idx_drafts"]["json"], o["idx_drafts"]["lists"]),
                         (["inbox/drafts/d-1.json", "inbox/drafts/d-2.json"], 0))
        self.assertEqual((o["idx_cmd"]["json"], o["idx_cmd"]["lists"]), (["inbox/cmd/c-1.json"], 0))
        self.assertEqual((o["idx_inbox"]["json"], o["idx_inbox"]["lists"]),
                         (["inbox/cmd/c-1.json", "inbox/drafts/d-1.json", "inbox/drafts/d-2.json", "inbox/index.json"], 0))
        # explicit source=kv and non-inbox prefixes still really list
        self.assertGreaterEqual(o["kv_forced"]["lists"], 1)
        self.assertIn("inbox/index.json", o["kv_forced"]["json"])
        self.assertEqual(o["outbox_list"]["lists"], 1)
        # roles: the worker can never write or delete the index; everything else unchanged
        self.assertEqual((o["worker_put_index"]["status"], o["worker_del_index"]["status"]), (403, 403))
        self.assertEqual(o["worker_del_d1"]["status"], 200)
        self.assertEqual((o["after_delete"]["json"], o["after_delete"]["lists"]), (["inbox/drafts/d-2.json"], 0))
        self.assertEqual((o["worker_put_inbox"]["status"], o["worker_put_outbox"]["status"],
                          o["box_put_outbox"]["status"]), (403, 200, 403))
        # only well-formed indexes are accepted; a rejected PUT leaves the old index in place
        self.assertEqual((o["bad_json"]["status"], o["bad_entry"]["status"], o["bad_shape"]["status"]), (400, 400, 400))
        self.assertEqual((o["still_valid"]["json"], o["still_valid"]["lists"]), (["inbox/cmd/c-1.json"], 0))
        self.assertEqual(o["unauth"]["status"], 401)
        self.assertEqual(o["get_c1"]["status"], 200)
        # safety valves: too many entries to check, a corrupt or a deleted index -> one real list instead
        self.assertEqual(o["put_big"]["status"], 200)
        self.assertEqual(o["big_list"]["lists"], 1)
        self.assertEqual((o["corrupt_list"]["json"], o["corrupt_list"]["lists"]), (["inbox/cmd/c-1.json"], 1))
        self.assertEqual(o["box_del_index"]["status"], 200)
        self.assertEqual((o["gone_list"]["json"], o["gone_list"]["lists"]), (["inbox/cmd/c-1.json"], 1))

    def test_worker_js_has_no_secrets_and_keeps_the_two_roles(self):
        src = open(self.SRC).read()
        self.assertIn("BOX_TOKEN_SHA256", src)
        self.assertIn("WORKER_TOKEN_SHA256", src)
        self.assertIsNone(__import__("re").search(r"[A-Fa-f0-9]{64}", src))         # no baked-in hash or token
        self.assertIn('return r === "box" ? key.startsWith("box/") || key.startsWith("inbox/") : key.startsWith("outbox/");',
                      src)                                                             # canWrite unchanged


if __name__ == "__main__":
    unittest.main()
