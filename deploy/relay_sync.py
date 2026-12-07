#!/usr/bin/env python3
"""Worker-side sync with the relay (runs inside deploy/worker.py on Render, between send runs).

Relay key layout (see deploy/README.md):
  box/leads.csv, box/queue.json, box/suppression.csv   history snapshot pushed by the box
  inbox/drafts/<id>.json                               new drafts from the box (list of dicts)
  inbox/cmd/<id>.json                                  commands from the box: {"cmd": ..., ...}
  inbox/index.json                                     index of pending inbox/drafts|cmd keys, written ONLY by
                                                       the box (deploy/box_relay.py); read here with one GET
  outbox/status.json                                   worker snapshot (queue-v2 without bodies, results)
  outbox/suppression.csv, outbox/send-log.csv, outbox/replies-report.md

One sync():
  1. pull the box history -> /var/data/leads.csv + queue.json (this is also how the disk is seeded),
     and union box/suppression.csv into /var/data/suppression.csv;
  2. enqueue every inbox/drafts/* file through send.enqueue (verify + dedupe + content rules),
     then delete it from the relay;
  3. run allow-listed inbox/cmd/* commands, then delete them;
  4. publish outbox/* (only what changed).
Pending inbox keys come from inbox/index.json (one GET per sync), NOT from a KV list: Cloudflare's free plan allows
1,000 KV list ops/day and the old two lists per 5-minute sync used ~600-700 of them. A KV list is used only
  * while no index exists yet (rollout, before the box's first index write): one list of inbox/ per sync, and
  * once per worker disk (state "index_reconciled") with source=kv, to pick up keys written before the index.
A key listed in the index but not readable yet (KV is eventually consistent) is retried on later syncs, never treated
as processed; after 24 h it is recorded as vanished so the box can drop it from the index. Processed keys still in the
index (the box prunes them on its next pull) cost nothing: no repeated deletes or reads.
Prints counts and ids only, never lead data or secrets.
"""
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SENDER = os.path.join(os.path.dirname(HERE), "sender")
sys.path.insert(0, SENDER)
sys.path.insert(0, HERE)

import mnm_common as C  # noqa: E402

INTERNAL_DOMAINS = ("getmnmwebsites.com", "trymnmwebsites.com", "mnmwebsiteshq.com")
INTERNAL_ADDRESSES = (C.BUSINESS_EMAIL,)
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
ALLOWED_CMDS = ("check_replies", "status", "smoke_test", "unsuppress_internal", "mark_replied",
                "purge_internal", "simulate")
KEEP_RESULTS = 300
INDEX_KEY = "inbox/index.json"
INBOX_PREFIXES = ("inbox/drafts/", "inbox/cmd/")
INBOX_KEY_RE = re.compile(r"^inbox/(drafts|cmd)/[A-Za-z0-9._-]{1,120}\.json$")
MISSING_GIVE_UP_SECONDS = 24 * 3600
KEEP_DELETED = 600


def read_index(relay):
    """Keys listed in inbox/index.json, or None if there is no usable index (missing or malformed)."""
    try:
        idx = relay.get_json(INDEX_KEY, None)
    except ValueError:
        return None
    if not isinstance(idx, dict) or not isinstance(idx.get("keys"), list):
        return None
    return {k for k in idx["keys"] if isinstance(k, str) and k.startswith(INBOX_PREFIXES)}


def is_internal(addr):
    a = C.norm_email(addr)
    if a.startswith("mnmwebsitesforyou+") and a.endswith("@gmail.com"):  # Gmail plus-tags land in our own inbox
        a = C.BUSINESS_EMAIL
    return a in INTERNAL_ADDRESSES or C.email_domain(a) in INTERNAL_DOMAINS


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _write_private(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def merge_suppression(dst_path, rows, skip_internal=False):
    """Union rows (dicts email,reason,date) into dst. Returns number added."""
    n = 0
    for r in rows:
        e = C.norm_email(r.get("email"))
        if not e or (skip_internal and is_internal(e)):
            continue
        if C.add_suppression(dst_path, e, r.get("reason") or "from box", r.get("date") or ""):
            n += 1
    return n


def is_system_sender(addr):
    from check_replies import SYSTEM_SENDER_RE
    return bool(SYSTEM_SENDER_RE.search(C.norm_email(addr)))


def _emails_arg(v):
    if isinstance(v, str):
        v = re.split(r"[,\s]+", v)
    return [C.norm_email(x) for x in (v or []) if "@" in str(x)][:50]


def mark_replied(queue_path, supp_path, emails, today):
    """A human replied: suppress the address permanently (never email again). Returns (suppressed_new, queue_items_flagged)."""
    emails = set(emails)
    added = sum(1 for e in sorted(emails) if C.add_suppression(supp_path, e, "replied (will not email again)", today))
    q = C.load_json(queue_path, [])
    n = 0
    for it in q:
        if C.norm_email(it.get("to")) in emails and not it.get("replied"):
            it["replied"] = True
            it.setdefault("followups_stopped", "replied (will not email again)")
            n += 1
    if n:
        C.save_json_atomic(queue_path, q)
    return added, n


def purge_internal_queue(queue_path):
    q = C.load_json(queue_path, [])
    keep = [it for it in q if not is_internal(it.get("to"))]
    if len(keep) != len(q):
        C.save_json_atomic(queue_path, keep)
    return len(q) - len(keep)


def remove_internal_suppression(path):
    """Drop our own addresses (test replies/bounces) and service senders mis-read as opt-outs."""
    rows = C.read_csv(path)
    keep = [r for r in rows if not (is_internal(r.get("email")) or is_system_sender(r.get("email")))]
    if len(keep) == len(rows):
        return 0
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=C.SUPPRESSION_FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(keep)
    _write_private(path, buf.getvalue().encode())
    return len(rows) - len(keep)


def _read(path):
    with open(path, "rb") as fh:
        return fh.read()


def _csv_rows(b):
    return list(csv.DictReader(io.StringIO(b.decode("utf-8")))) if b else []


class WorkerSync:
    def __init__(self, relay, data_dir, cfg_path, mode, log=print, run_child=None):
        self.relay, self.dir, self.cfg_path, self.mode, self.log = relay, data_dir, cfg_path, mode, log
        self.run_child = run_child or self._run_child
        self.state_path = os.path.join(data_dir, "relay-state.json")
        self.state = C.load_json(self.state_path, {"drafts": {}, "cmds": {}, "published": {}})
        for k in ("drafts", "cmds", "published", "deleted", "missing"):
            self.state.setdefault(k, {})
        self.list_calls = 0  # KV-list requests made by this object (tests + the sync log line)

    def p(self, name):
        return os.path.join(self.dir, name)

    def _save(self):
        for k in ("drafts", "cmds"):
            d = self.state.get(k, {})
            if len(d) > KEEP_RESULTS:
                for old in sorted(d, key=lambda x: d[x].get("at", ""))[:len(d) - KEEP_RESULTS]:
                    d.pop(old)
        dl = self.state.get("deleted", {})
        if len(dl) > KEEP_DELETED:
            for old in sorted(dl, key=lambda x: dl[x])[:len(dl) - KEEP_DELETED]:
                dl.pop(old)
        C.save_json_atomic(self.state_path, self.state)

    # ---- inbox keys: index first, KV list only for rollout / one-time reconciliation ----------
    def _list(self, prefix, source=None):
        self.list_calls += 1
        return self.relay.list(prefix, source=source) if source else self.relay.list(prefix)

    def inbox_keys(self):
        """(keys, listed): pending inbox/drafts|cmd keys, and the subset a KV list just confirmed to exist.
        Steady state = one GET of inbox/index.json and no list at all."""
        idx = read_index(self.relay)
        if idx is None:  # rollout: the box has not written an index yet -> one list (was two per sync)
            listed = {k for k in self._list("inbox/") if k.startswith(INBOX_PREFIXES)}
            return set(listed), listed
        listed = set()
        if not self.state.get("index_reconciled"):  # once per worker disk: keys written before the index
            listed = {k for k in self._list("inbox/", source="kv") if k.startswith(INBOX_PREFIXES)}
            self._reconciling = True
        return idx | listed, listed

    def _delete(self, key, listed):
        """Delete a processed key once. Keys only known from the index are not deleted again (or even read):
        a stale index entry must not cost a KV write on every sync."""
        if key in listed or key not in self.state["deleted"]:
            self.relay.delete(key)
            self.state["deleted"][key] = _now()
            self._save()

    def _missing(self, key, kind, item_id):
        """Listed but not readable (yet). Retry later; give up after 24 h and record it so the box prunes it."""
        first = self.state["missing"].setdefault(key, _now())
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(first)).total_seconds()
        if age >= MISSING_GIVE_UP_SECONDS:
            self.state["missing"].pop(key, None)
            if kind == "drafts":
                self.state["drafts"][item_id] = {"at": _now(), "submitted": 0, "queued": 0, "rejected": [],
                                                 "error": "draft key vanished before it could be read"}
            else:
                self.state["cmds"][item_id] = {"at": _now(), "cmd": None, "rc": "missing (key vanished before it could be read)"}
            self.log("relay: %s %s vanished; recorded" % (kind, item_id))
        self._save()

    # ---- 1. history --------------------------------------------------------
    def pull_history(self):
        got = []
        for name in ("leads.csv", "queue.json"):
            b = self.relay.get("box/" + name)
            if not b:
                continue
            if name == "queue.json":
                json.loads(b.decode("utf-8"))  # refuse to install a broken file
            elif not b.startswith(b"business_name"):
                raise ValueError("box/leads.csv has an unexpected header")
            if not os.path.exists(self.p(name)) or _sha(_read(self.p(name))) != _sha(b):
                _write_private(self.p(name), b)
                got.append("%s(%d bytes)" % (name, len(b)))
        if not os.path.exists(self.p("suppression.csv")):
            _write_private(self.p("suppression.csv"), b"email,reason,date\n")
        b = self.relay.get("box/suppression.csv")
        added = merge_suppression(self.p("suppression.csv"), _csv_rows(b)) if b else 0
        if got or added:
            self.log("relay: history updated %s; suppression +%d" % (", ".join(got) or "-", added))
        return got, added

    # ---- 2. drafts ---------------------------------------------------------
    def process_drafts(self, keys=None, listed=None):
        import send  # sender/send.py
        if keys is None:
            keys, listed = self.inbox_keys()
        listed = listed or set()
        n = 0
        for key in sorted(k for k in keys if k.startswith("inbox/drafts/")):
            did = key.rsplit("/", 1)[1].rsplit(".json", 1)[0]
            if not ID_RE.match(did):
                self._delete(key, listed)
                continue
            if did in self.state["drafts"]:
                self._delete(key, listed)
                continue
            try:
                drafts = self.relay.get_json(key, None)
            except ValueError:
                drafts = []  # unreadable JSON: recorded as an empty submission and removed (it used to abort
                #              every sync forever, blocking commands and status too)
            if drafts is None:
                self._missing(key, "drafts", did)
                continue
            self.state["missing"].pop(key, None)
            if not isinstance(drafts, list):
                drafts = []
            cfg = send.Config(self.cfg_path)
            buf = io.StringIO()
            for d in drafts:
                d["draft_id"] = did
            added, rejected = send.enqueue(cfg, drafts, out=lambda s: buf.write(s + "\n"))
            self.state["drafts"][did] = {"at": _now(), "submitted": len(drafts), "queued": added,
                                         "rejected": [{"to": t, "why": w} for t, w in rejected]}
            self._save()
            self._delete(key, listed | {key})
            self.log("relay: drafts %s -> queued %d, rejected %d" % (did, added, len(rejected)))
            n += 1
        return n

    # ---- 3. commands -------------------------------------------------------
    def process_cmds(self, keys=None, listed=None):
        if keys is None:
            keys, listed = self.inbox_keys()
        listed = listed or set()
        n = 0
        for key in sorted(k for k in keys if k.startswith("inbox/cmd/")):
            cid = key.rsplit("/", 1)[1].rsplit(".json", 1)[0]
            if not ID_RE.match(cid) or cid in self.state["cmds"]:
                self._delete(key, listed)
                continue
            raw = self.relay.get(key)
            if raw is None:
                self._missing(key, "cmds", cid)
                continue
            self.state["missing"].pop(key, None)
            try:
                c = json.loads(raw.decode("utf-8")) or {}
            except (ValueError, UnicodeDecodeError):
                c = {}
            self._delete(key, listed | {key})  # delete first: a command never runs twice
            res = self.run_cmd(c if isinstance(c, dict) else {})
            res["at"] = _now()
            self.state["cmds"][cid] = res
            self._save()
            self.log("relay: cmd %s %s -> rc=%s" % (cid, c.get("cmd") if isinstance(c, dict) else None, res.get("rc")))
            n += 1
        return n

    def run_cmd(self, c):
        cmd = c.get("cmd")
        if cmd not in ALLOWED_CMDS:
            return {"cmd": cmd, "rc": "refused (not allow-listed)"}
        if cmd == "unsuppress_internal":
            return {"cmd": cmd, "rc": 0, "removed": remove_internal_suppression(self.p("suppression.csv"))}
        if cmd == "mark_replied":
            em = _emails_arg(c.get("emails"))
            if not em:
                return {"cmd": cmd, "rc": "refused (no emails)"}
            added, flagged = mark_replied(self.p("queue-v2.json"), self.p("suppression.csv"), em,
                                          datetime.now().date().isoformat())
            return {"cmd": cmd, "rc": 0, "suppressed_new": added, "queue_flagged": flagged}
        if cmd == "purge_internal":
            return {"cmd": cmd, "rc": 0, "removed": purge_internal_queue(self.p("queue-v2.json"))}
        if cmd == "simulate":
            # Dry-run only (send.py --simulate refuses --live): shows what would go out at a future date.
            start = str(c.get("start", ""))
            if not re.match(r"^\d{4}-\d{2}-\d{2}(T[\d:]+)?([+-]\d{2}:\d{2})?$", start):
                return {"cmd": cmd, "rc": "refused (start must be an ISO date)"}
            if "T" not in start:
                start += "T10:00:00-05:00"
            args = ["send.py", "--config", self.cfg_path, "run", "--simulate", "--start", start,
                    "--max", str(max(1, min(int(c.get("max", 20)), 100)))]
        elif cmd == "status":
            args = ["send.py", "--config", self.cfg_path, "status"]
        elif cmd == "check_replies":
            days = max(1, min(int(c.get("days", 2)), 14))
            args = ["check_replies.py", "--config", self.cfg_path, "--days", str(days)]
            # apply=true lets an internal reply test write suppression.csv even in dry-run mode
            # (suppression writes never send anything)
            if self.mode != "live" and not c.get("apply"):
                args.append("--dry-run")
        else:  # smoke_test: only ever to internal addresses (smoke_test.py enforces this too)
            to = c.get("to", C.BUSINESS_EMAIL)
            if not is_internal(to):
                return {"cmd": cmd, "rc": "refused (recipient is not internal)"}
            args = [os.path.join(HERE, "smoke_test.py"), "--config", self.cfg_path, "--to", to,
                    "--tag", re.sub(r"[^A-Za-z0-9-]", "", str(c.get("tag", "")))[:40] or "test"]
            if c.get("bounce"):
                args.append("--bounce")
            if c.get("only"):
                args += ["--only", str(c["only"])]
        rc, out = self.run_child(args)
        return {"cmd": cmd, "rc": rc, "output": out[-6000:]}

    def _run_child(self, args):
        p = subprocess.run([sys.executable] + args, cwd=SENDER, capture_output=True, text=True, timeout=1800)
        return p.returncode, (p.stdout + ("\n[stderr]\n" + p.stderr[-1500:] if p.stderr else ""))

    # ---- 4. publish ----------------------------------------------------------
    def publish(self):
        q = C.load_json(self.p("queue-v2.json"), [])
        slim = [{k: v for k, v in it.items() if k != "body"} for it in q]
        status = {"queue_v2": slim, "drafts": self.state.get("drafts", {}), "cmds": self.state.get("cmds", {}),
                  "mode": self.mode, "worker_state": C.load_json(self.p("worker-state.json"), {}),
                  "send_state": C.load_json(self.p("state.json"), {})}
        files = {"outbox/status.json": json.dumps(status, indent=1, ensure_ascii=False, sort_keys=True).encode()}
        for name in ("suppression.csv", "send-log.csv", "replies-report.md"):
            if os.path.exists(self.p(name)):
                files["outbox/" + name] = _read(self.p(name))
        pub = self.state.setdefault("published", {})
        n = 0
        for key, data in files.items():
            h = _sha(data)
            if pub.get(key) != h:
                body = data
                if key == "outbox/status.json":
                    s = json.loads(data)
                    s["updated_at"] = _now()
                    body = json.dumps(s, indent=1, ensure_ascii=False).encode()
                self.relay.put(key, body)
                pub[key] = h
                n += 1
        self._save()
        return n

    def sync(self):
        self.pull_history()
        keys, listed = self.inbox_keys()
        d = self.process_drafts(keys, listed)
        c = self.process_cmds(keys, listed)
        if getattr(self, "_reconciling", False):
            # the one-time source=kv listing above was processed in full: never list again on this disk
            self._reconciling = False
            self.state["index_reconciled"] = _now()
            self._save()
        n = self.publish()
        return {"drafts": d, "cmds": c, "published": n}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

