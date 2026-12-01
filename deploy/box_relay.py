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
  python3 deploy/box_relay.py cmd <check_replies|status|smoke_test|unsuppress_internal|mark_replied|
                                   purge_internal|simulate> [--arg k=v ...]
        queue a command for the worker (runs within ~5 min); see results with `pull` / `show-cmd`.
  python3 deploy/box_relay.py mark-replied EMAIL... [--note TEXT]
        a lead answered (read in the Gmail inbox): suppress + stop follow-ups in box files AND on the worker.
  python3 deploy/box_relay.py capacity [--date YYYY-MM-DD]
        today's new-lead slots = inbox caps (ramp) - follow-ups due - already sent/submitted.
  python3 deploy/box_relay.py purge-internal      drop our own test addresses from queue.json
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
            upd = {k: it[k] for k in ("sent_at", "sent_from", "message_id", "skip_reason", "bounce_note", "draft_id",
                                      "followups", "followups_stopped", "replied")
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
                if e in idx and q[idx[e]].get("status") == "submitted" and q[idx[e]].get("draft_id") in (did, None):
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
    def mark_replied(self, emails, note=""):
        """Someone answered (read in the Gmail inbox): stop their follow-ups everywhere and keep the reply visible.
        Box: suppression.csv + queue.json (replied) + leads.csv response_status. Worker: relay command."""
        emails = [C.norm_email(e) for e in emails if "@" in e]
        today = datetime.now().date().isoformat()
        for e in emails:
            C.add_suppression(self.supp, e, "replied (follow-ups stopped)", today)
        q = C.load_json(self.queue, [])
        n = 0
        for it in q:
            if C.norm_email(it.get("to")) in emails and not it.get("replied"):
                it["replied"] = True
                it.setdefault("followups_stopped", "replied")
                n += 1
        if n:
            self._backup(self.queue)
            C.save_json_atomic(self.queue, q)
        rows = C.read_csv(self.leads)
        m = 0
        for r in rows:
            if C.norm_email(r.get("email")) in emails and not (r.get("response_status") or "").strip():
                r["response_status"] = ("replied " + today + (": " + note if note else ""))[:200]
                m += 1
        if m:
            self._backup(self.leads)
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
            _write600(self.leads, buf.getvalue().encode())
        self.push_history()
        cid = self.cmd("mark_replied", {"emails": emails})
        self.out("marked replied: %d address(es); queue rows %d, lead rows %d" % (len(emails), n, m))
        return cid

    def purge_internal(self):
        """Remove our own test addresses from the box queue.json (they are never real leads)."""
        q = C.load_json(self.queue, [])
        keep = [x for x in q if not is_internal(x.get("to"))]
        if len(keep) != len(q):
            self._backup(self.queue)
            C.save_json_atomic(self.queue, keep)
        self.out("removed %d internal test row(s) from queue.json" % (len(q) - len(keep)))
        return len(q) - len(keep)

    def capacity(self, today=None, cfg_path=None):
        """New-lead slots for `today`: sum of inbox caps (ramp) minus the follow-ups due today. Pure read."""
        cfg = C.load_json(cfg_path or os.path.join(HERE, "config.render.json"), {})
        today = today or datetime.now().date()
        ramp = cfg.get("ramp", {"start": 5, "step": 3, "every_days": 3, "max": 30})
        caps = {}
        for ib in cfg.get("inboxes", []):
            if not ib.get("enabled", True):
                continue
            start = datetime.strptime(ib.get("start_date", today.isoformat()), "%Y-%m-%d").date()
            r = dict(ramp)
            r["max"] = min(r["max"], int(ib.get("max_per_day", r["max"])))
            caps[ib["address"]] = 0 if today < start else C.ramp_cap(start, today, r)
        total_cap = min(sum(caps.values()), int(cfg.get("daily_total_cap", 270)))
        inboxes = set(caps)
        steps = (cfg.get("followups") or {}).get("steps") or [{"after_business_days": 3}, {"after_business_days": 7}]
        enabled = bool((cfg.get("followups") or {}).get("enabled", False))
        min_gap = int((cfg.get("followups") or {}).get("min_gap_business_days", 2))
        due = sent_today = pending = 0
        q = C.load_json(self.queue, [])
        for it in q:
            st = it.get("status")
            if st == "submitted" or st == "queued":
                pending += 1
            if st != "sent" or it.get("sent_from") not in inboxes or not it.get("sent_at"):
                continue
            d0 = datetime.fromisoformat(it["sent_at"]).date()
            if d0 == today:
                sent_today += 1
            for f in it.get("followups") or []:
                if (f.get("sent_at") or "")[:10] == today.isoformat():
                    sent_today += 1
            if not enabled or it.get("replied") or it.get("followups_stopped"):
                continue
            fus = it.get("followups") or []
            step = len(fus) + 1
            if step > len(steps):
                continue
            if C.business_days_between(d0, today) < int(steps[step - 1].get("after_business_days", 3)):
                continue
            if fus and C.business_days_between(datetime.fromisoformat(fus[-1]["sent_at"]).date(), today) < min_gap:
                continue
            due += 1
        slots = max(0, total_cap - due - sent_today)
        res = {"date": today.isoformat(), "inbox_caps": sorted(set(caps.values())), "total_cap": total_cap,
               "followups_due_not_yet_sent": due, "sent_today_by_new_sender": sent_today,
               "already_submitted_waiting": pending, "new_lead_slots_left_today": slots,
               "find_this_many_new_leads": max(0, slots - pending)}
        self.out("capacity: %s" % json.dumps(res))
        return res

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
    mr = sub.add_parser("mark-replied", help="a lead replied: stop follow-ups (box + worker)")
    mr.add_argument("emails", nargs="+")
    mr.add_argument("--note", default="")
    sub.add_parser("purge-internal")
    cp = sub.add_parser("capacity", help="how many new leads to find today (after follow-ups)")
    cp.add_argument("--date")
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
    elif a.cmd == "mark-replied":
        box.mark_replied(a.emails, a.note)
    elif a.cmd == "purge-internal":
        box.purge_internal()
    elif a.cmd == "capacity":
        box.capacity(datetime.strptime(a.date, "%Y-%m-%d").date() if a.date else None)
    elif a.cmd == "show-cmd":
        st = box.relay.get_json("outbox/status.json", {}) or {}
        r = (st.get("cmds") or {}).get(a.id)
        print(json.dumps(r, indent=1) if r else "not run yet (worker syncs every ~5 min)")


if __name__ == "__main__":
    main()
