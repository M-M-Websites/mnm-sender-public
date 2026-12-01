#!/usr/bin/env python3
"""Worker-side sync with the relay (runs inside deploy/worker.py on Render, between send runs).

Relay key layout (see deploy/README.md):
  box/leads.csv, box/queue.json, box/suppression.csv   history snapshot pushed by the box
  inbox/drafts/<id>.json                               new drafts from the box (list of dicts)
  inbox/cmd/<id>.json                                  commands from the box: {"cmd": ..., ...}
  outbox/status.json                                   worker snapshot (queue-v2 without bodies, results)
  outbox/suppression.csv, outbox/send-log.csv, outbox/replies-report.md

One sync():
  1. pull the box history -> /var/data/leads.csv + queue.json (this is also how the disk is seeded),
     and union box/suppression.csv into /var/data/suppression.csv;
  2. enqueue every inbox/drafts/* file through send.enqueue (verify + dedupe + content rules),
     then delete it from the relay;
  3. run allow-listed inbox/cmd/* commands, then delete them;
  4. publish outbox/* (only what changed).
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
    """A human replied: suppress the address and stop its follow-ups. Returns (suppressed_new, queue_items_flagged)."""
    emails = set(emails)
    added = sum(1 for e in sorted(emails) if C.add_suppression(supp_path, e, "replied (follow-ups stopped)", today))
    q = C.load_json(queue_path, [])
    n = 0
    for it in q:
        if C.norm_email(it.get("to")) in emails and not it.get("replied"):
            it["replied"] = True
            it.setdefault("followups_stopped", "replied")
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

    def p(self, name):
        return os.path.join(self.dir, name)

    def _save(self):
        for k in ("drafts", "cmds"):
            d = self.state.get(k, {})
            if len(d) > KEEP_RESULTS:
                for old in sorted(d, key=lambda x: d[x].get("at", ""))[:len(d) - KEEP_RESULTS]:
                    d.pop(old)
        C.save_json_atomic(self.state_path, self.state)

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
    def process_drafts(self):
        import send  # sender/send.py
        n = 0
        for key in sorted(self.relay.list("inbox/drafts/")):
            did = key.rsplit("/", 1)[1].rsplit(".json", 1)[0]
            if not ID_RE.match(did):
                self.relay.delete(key)
                continue
            if did in self.state["drafts"]:
                self.relay.delete(key)
                continue
            drafts = self.relay.get_json(key, [])
            cfg = send.Config(self.cfg_path)
            buf = io.StringIO()
            for d in drafts:
                d["draft_id"] = did
            added, rejected = send.enqueue(cfg, drafts, out=lambda s: buf.write(s + "\n"))
            self.state["drafts"][did] = {"at": _now(), "submitted": len(drafts), "queued": added,
                                         "rejected": [{"to": t, "why": w} for t, w in rejected]}
            self._save()
            self.relay.delete(key)
            self.log("relay: drafts %s -> queued %d, rejected %d" % (did, added, len(rejected)))
            n += 1
        return n

    # ---- 3. commands -------------------------------------------------------
    def process_cmds(self):
        n = 0
        for key in sorted(self.relay.list("inbox/cmd/")):
            cid = key.rsplit("/", 1)[1].rsplit(".json", 1)[0]
            try:
                c = self.relay.get_json(key, {}) or {}
            except ValueError:
                c = {}
            self.relay.delete(key)  # delete first: a command never runs twice
            if not ID_RE.match(cid) or cid in self.state["cmds"]:
                continue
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
            if c.get("followup"):
                args.append("--followup")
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
        d = self.process_drafts()
        c = self.process_cmds()
        n = self.publish()
        return {"drafts": d, "cmds": c, "published": n}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

