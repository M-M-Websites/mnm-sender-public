#!/usr/bin/env python3
"""Box-side relay CLI: hand drafts to the Render worker and pull send status back.

Run ON THE BOX from /workspace/mnm-outreach (needs secrets-backup/relay_tokens.env).
The box files leads.csv / queue.json / suppression.csv stay the source of truth for dedupe.

  python3 deploy/box_relay.py push-history
        upload leads.csv, queue.json, suppression.csv (the worker's history; also seeds its disk)
  python3 deploy/box_relay.py submit drafts.json [--id ID]
        drafts.json = JSON list of {"to","subject","body","business","state","batch_date"}
        (body WITHOUT footer). Adds them to queue.json as status "submitted", marks leads.csv
        email_status "queued", uploads inbox/drafts/<id>.json, then push-history.
  python3 deploy/box_relay.py pull
        download outbox/*, merge statuses into queue.json + leads.csv, union suppression
        (our own test addresses are never imported), save copies under relay-out/, push-history,
        print a summary.
  python3 deploy/box_relay.py cmd <check_replies|status|smoke_test|unsuppress_internal> [--arg k=v ...]
        queue a command for the worker (runs within ~5 min); see results with `pull` / `show-cmd`.
  python3 deploy/box_relay.py show-cmd <ID>
"""
import argparse
import csv
import io
import json
import os
import shutil
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "sender"))
sys.path.insert(0, HERE)
import mnm_common as C  # noqa: E402
import cold_lint as COLD_LINT  # noqa: E402
from relay_client import DEFAULT_URL, Relay  # noqa: E402
from relay_sync import is_internal, is_system_sender, ID_RE  # noqa: E402

DRAFT_KEYS = ("to", "subject", "body", "business", "state")


def load_token(path):
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("MNM_RELAY_BOX_TOKEN="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("no MNM_RELAY_BOX_TOKEN in %s" % path)


def new_id(prefix):
    return "%s-%s" % (prefix, datetime.now().strftime("%Y%m%d-%H%M%S"))


class Box:
    def __init__(self, root, relay, out=print):
        self.root, self.relay, self.out = root, relay, out
        self.leads = os.path.join(root, "leads.csv")
        self.queue = os.path.join(root, "queue.json")
        self.supp = os.path.join(root, "suppression.csv")

    # ------------------------------------------------------------------ #
    def push_history(self):
        for name, path in (("leads.csv", self.leads), ("queue.json", self.queue), ("suppression.csv", self.supp)):
            if os.path.exists(path):
                with open(path, "rb") as fh:
                    self.relay.put("box/" + name, fh.read())
        self.out("pushed history (leads.csv, queue.json, suppression.csv)")

    def submit(self, drafts, did=None):
        did = did or new_id("d")
        if not ID_RE.match(did):
            raise SystemExit("bad id")
        bad = [i for i, d in enumerate(drafts) if any(not (d.get(k) or "").strip() for k in DRAFT_KEYS)]
        if bad:
            raise SystemExit("drafts missing required keys at index %s" % bad)
        rules = ["%s: %s" % (d.get("to"), e) for d in drafts for e in COLD_LINT.lint_draft(d)[0]]
        if rules:  # same hard rules the worker enforces (TEMPLATE.md v3); fail here, before anything is uploaded
            raise SystemExit("drafts break the cold-email rules (see TEMPLATE.md):\n  " + "\n  ".join(rules))
        q = C.load_json(self.queue, [])
        have = {C.norm_email(x.get("to")) for x in q}
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        for d in drafts:
            if C.norm_email(d["to"]) in have:
                continue
            e = dict(d)
            e.update(status="submitted", draft_id=did, submitted_at=now)
            q.append(e)
        self._backup(self.queue)
        C.save_json_atomic(self.queue, q)
        self._set_lead_status({C.norm_email(d["to"]): ("queued", None) for d in drafts}, only_from=("", "new", "drafted", "queued"))
        self.relay.put_json("inbox/drafts/%s.json" % did, drafts)
        self.push_history()
        self.out("submitted %d draft(s) as %s" % (len(drafts), did))
        return did

    def cmd(self, name, args=None):
        cid = new_id("c")
        body = dict(args or {})
        body["cmd"] = name
        self.relay.put_json("inbox/cmd/%s.json" % cid, body)
        self.out("queued command %s (%s)" % (cid, name))
        return cid

    # ------------------------------------------------------------------ #
    def pull(self, save_dir=None):
        st = self.relay.get_json("outbox/status.json")
        if st is None:
            self.out("no status from the worker yet")
            return None
        save_dir = save_dir or os.path.join(self.root, "relay-out")
        os.makedirs(save_dir, mode=0o700, exist_ok=True)
        _write600(os.path.join(save_dir, "status.json"), json.dumps(st, indent=1, ensure_ascii=False).encode())
        for name in ("suppression.csv", "send-log.csv", "replies-report.md"):
            b = self.relay.get("outbox/" + name)
            if b is not None:
                _write600(os.path.join(save_dir, name), b)
        summary = self.merge(st, self.relay.get("outbox/suppression.csv"))
        self.push_history()
        self.out("worker status updated_at %s (UTC) mode=%s" % (st.get("updated_at"), st.get("mode")))
        self.out("merge: %s" % summary)
        return summary

    def merge(self, st, supp_bytes):
        q = C.load_json(self.queue, [])
        idx = {}
        for i, x in enumerate(q):
            idx.setdefault(C.norm_email(x.get("to")), i)
        counts = {"sent": 0, "bounced": 0, "skipped": 0, "rejected": 0, "queued": 0, "suppression_added": 0}
        lead_updates = {}
        changed = False
        for it in st.get("queue_v2", []):
            e = C.norm_email(it.get("to"))
            if is_internal(e):
                continue
            s = it.get("status", "queued")
            counts[s] = counts.get(s, 0) + 1
            upd = {k: it[k] for k in ("sent_at", "sent_from", "message_id", "skip_reason", "bounce_note", "draft_id")
                   if it.get(k)}
            upd["status"] = s
            if e in idx:
                cur = q[idx[e]]
                if cur.get("status") == "sent" and s != "sent":
                    continue  # never downgrade a recorded send
                if any(cur.get(k) != v for k, v in upd.items()):
                    cur.update(upd)
                    changed = True
            else:
                new = dict(it)
                new.update(upd)
                q.append(new)
                idx[e] = len(q) - 1
                changed = True
            if s == "sent":
                lead_updates[e] = ("sent", (it.get("sent_at") or "")[:10])
            elif s == "bounced":
                lead_updates[e] = ("bounced", None)
            elif s == "skipped":
                lead_updates[e] = ("skipped", None)
        for did, res in (st.get("drafts") or {}).items():
            for rj in res.get("rejected", []):
                e = C.norm_email(rj.get("to"))
                if e in idx and q[idx[e]].get("status") == "submitted":
                    q[idx[e]].update(status="rejected", reject_reason="; ".join(rj.get("why") or []))
                    counts["rejected"] += 1
                    lead_updates.setdefault(e, ("skipped", None))
                    changed = True
        if changed:
            self._backup(self.queue)
            C.save_json_atomic(self.queue, q)
        self._set_lead_status(lead_updates)
        if supp_bytes:
            for r in csv.DictReader(io.StringIO(supp_bytes.decode("utf-8"))):
                e = C.norm_email(r.get("email"))
                if e and not is_internal(e) and not is_system_sender(e) and C.add_suppression(self.supp, e, r.get("reason") or "worker", r.get("date") or ""):
                    counts["suppression_added"] += 1
        return counts

    # ------------------------------------------------------------------ #
    def _set_lead_status(self, updates, only_from=None):
        if not updates:
            return 0
        rows = C.read_csv(self.leads)
        if not rows:
            return 0
        n = 0
        for r in rows:
            u = updates.get(C.norm_email(r.get("email")))
            if not u:
                continue
            status, date = u
            cur = (r.get("email_status") or "").strip().lower()
            if cur == "sent" and status != "sent":
                continue
            if only_from is not None and cur not in only_from:
                continue
            if cur != status or (date and not r.get("contact_date")):
                r["email_status"] = status
                if date and not r.get("contact_date"):
                    r["contact_date"] = date
                n += 1
        if n:
            self._backup(self.leads)
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
            _write600(self.leads, buf.getvalue().encode())
        return n

    @staticmethod
    def _backup(path):
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak-relay")


def _write600(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=ROOT if os.path.exists(os.path.join(ROOT, "leads.csv")) else "/workspace/mnm-outreach")
    ap.add_argument("--tokens", default=None)
    ap.add_argument("--url", default=os.environ.get("MNM_RELAY_URL", DEFAULT_URL))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("push-history")
    s = sub.add_parser("submit")
    s.add_argument("drafts")
    s.add_argument("--id")
    sub.add_parser("pull")
    c = sub.add_parser("cmd")
    c.add_argument("name")
    c.add_argument("--arg", action="append", default=[], help="k=v (v parsed as JSON when possible)")
    sc = sub.add_parser("show-cmd")
    sc.add_argument("id")
    a = ap.parse_args(argv)
    tokens = a.tokens or os.path.join(a.root, "secrets-backup", "relay_tokens.env")
    box = Box(a.root, Relay(load_token(tokens), a.url))
    if a.cmd == "push-history":
        box.push_history()
    elif a.cmd == "submit":
        box.submit(C.load_json(a.drafts, []), a.id)
    elif a.cmd == "pull":
        box.pull()
    elif a.cmd == "cmd":
        args = {}
        for kv in a.arg:
            k, v = kv.split("=", 1)
            try:
                args[k] = json.loads(v)
            except ValueError:
                args[k] = v
        box.cmd(a.name, args)
    elif a.cmd == "show-cmd":
        st = box.relay.get_json("outbox/status.json", {}) or {}
        r = (st.get("cmds") or {}).get(a.id)
        print(json.dumps(r, indent=1) if r else "not run yet (worker syncs every ~5 min)")


if __name__ == "__main__":
    main()
