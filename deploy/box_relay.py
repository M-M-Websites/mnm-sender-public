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
        a lead answered (read in the Gmail inbox): suppress them permanently in box files AND on the worker.
  python3 deploy/box_relay.py capacity [--date YYYY-MM-DD]
        today's new-lead slots = inbox caps (ramp) minus already sent/submitted (caps go 100% to new leads).
  python3 deploy/box_relay.py purge-internal      drop our own test addresses from queue.json
  python3 deploy/box_relay.py show-cmd <ID>
  python3 deploy/box_relay.py index [--reseed]
        show / republish the relay index (inbox/index.json); --reseed rebuilds it with ONE KV list.

Relay index: every inbox/drafts|cmd key this box writes is recorded in a local, file-locked ledger
(relay-index.json next to leads.csv, 0600, key names only) and published as inbox/index.json right after the key
itself. The Render worker reads that one key per sync instead of listing KV (free plan: 1,000 list ops/day). `pull`
drops keys the worker reports as processed, re-checks entries older than 3 days, and republishes only on change
(or when the remote index is missing). The first run with no ledger seeds it with a single KV list.
"""
import argparse
import csv
import fcntl
import hashlib
import io
import json
import os
import shutil
import sys
from contextlib import contextmanager
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "sender"))
sys.path.insert(0, HERE)
import mnm_common as C  # noqa: E402
import cold_lint as COLD_LINT  # noqa: E402
from relay_client import DEFAULT_URL, Relay  # noqa: E402
from relay_sync import is_internal, is_system_sender, ID_RE, INDEX_KEY, INBOX_KEY_RE, read_index  # noqa: E402

LEDGER_NAME = "relay-index.json"
STALE_RECHECK_SECONDS = 3 * 24 * 3600

DRAFT_KEYS = ("to", "subject", "body", "business", "state")


def load_token(path):
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("MNM_RELAY_BOX_TOKEN="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("no MNM_RELAY_BOX_TOKEN in %s" % path)


def new_id(prefix):
    return "%s-%s" % (prefix, datetime.now().strftime("%Y%m%d-%H%M%S"))


class RelayIndex:
    """Owner of inbox/index.json. Only the box writes inbox/* keys, so only the box writes the index: no two writers,
    no read-modify-write race across Cloudflare locations, and the Render worker's role stays write-outbox-only.
    The local ledger (strongly consistent, flock-ed) is the truth; inbox/index.json is its published copy."""

    def __init__(self, root, relay, out=print, clock=None):
        self.path = os.path.join(root, LEDGER_NAME)
        self.relay, self.out = relay, out
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @contextmanager
    def _locked(self):
        fd = os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _now(self):
        return self.clock().isoformat(timespec="seconds")

    def load(self):
        if not os.path.exists(self.path):
            return None
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    def _save(self, led):
        _write600(self.path, json.dumps(led, indent=1, sort_keys=True).encode())

    def _seed(self):
        """No ledger yet (first run of this code, or the file was lost): ONE KV list of inbox/ plus whatever an
        existing remote index lists, so keys written before the index are never dropped."""
        keys = {k for k in self.relay.list("inbox/", source="kv") if INBOX_KEY_RE.match(k)}
        keys |= {k for k in (read_index(self.relay) or set()) if INBOX_KEY_RE.match(k)}
        self.out("relay index: seeded from one KV list (%d pending key(s))" % len(keys))
        now = self._now()
        return {"v": 1, "seeded_at": now, "keys": {k: now for k in sorted(keys)}, "published": ""}

    @staticmethod
    def _sha(keys):
        return hashlib.sha256(json.dumps(sorted(keys)).encode()).hexdigest()

    def update(self, add=(), processed=None, prune_stale=False, verify_remote=False, reseed=False):
        """Add keys, drop processed ones ({"drafts": ids, "cmd": ids}), optionally re-check entries older than
        3 days (dropped only if the key no longer exists), then publish if anything changed. Never raises on a
        failed publish: the ledger keeps the change and the next box command republishes it."""
        with self._locked():
            led = None if reseed else self.load()
            if led is None:
                old = self.load() if reseed else None
                led = self._seed()
                if old:  # a reseed never forgets what the ledger already knew
                    for k, at in old.get("keys", {}).items():
                        led["keys"].setdefault(k, at)
            now = self._now()
            for k in add:
                if INBOX_KEY_RE.match(k):
                    led["keys"].setdefault(k, now)
            dropped = 0
            for k in list(led["keys"]):
                kind, name = k.split("/")[1], k.rsplit("/", 1)[1][:-len(".json")]
                if processed and name in processed.get(kind, ()):
                    led["keys"].pop(k)
                    dropped += 1
                elif prune_stale:
                    age = (self.clock() - datetime.fromisoformat(led["keys"][k])).total_seconds()
                    if age >= STALE_RECHECK_SECONDS and self.relay.get(k) is None:
                        led["keys"].pop(k)
                        dropped += 1
            self._save(led)
            sha = self._sha(led["keys"])
            need = led.get("published") != sha or (verify_remote and read_index(self.relay) is None)
            if need:
                try:
                    self.relay.put_json(INDEX_KEY, {"v": 1, "updated_at": now, "keys": sorted(led["keys"])})
                    led["published"] = sha
                    self._save(led)
                except Exception as e:  # noqa: BLE001 - keep going; republished by the next box command
                    self.out("WARNING relay index publish failed (%s); it is retried on the next box command"
                             % type(e).__name__)
            return {"pending": len(led["keys"]), "dropped": dropped, "published": bool(need and led["published"] == sha)}


class Box:
    def __init__(self, root, relay, out=print):
        self.root, self.relay, self.out = root, relay, out
        self.leads = os.path.join(root, "leads.csv")
        self.queue = os.path.join(root, "queue.json")
        self.supp = os.path.join(root, "suppression.csv")
        self.index = RelayIndex(root, relay, out)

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
        self.index.update(add=["inbox/drafts/%s.json" % did])  # after the key itself
        self.push_history()
        self.out("submitted %d draft(s) as %s" % (len(drafts), did))
        return did

    def cmd(self, name, args=None):
        cid = new_id("c")
        body = dict(args or {})
        body["cmd"] = name
        self.relay.put_json("inbox/cmd/%s.json" % cid, body)
        self.index.update(add=["inbox/cmd/%s.json" % cid])  # after the key itself
        self.out("queued command %s (%s)" % (cid, name))
        return cid

    # ------------------------------------------------------------------ #
    def pull(self, save_dir=None):
        st = self.relay.get_json("outbox/status.json")
        if st is None:
            self.index.update(verify_remote=True)  # seed / republish the index even before the first status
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
        self.index.update(processed={"drafts": set(st.get("drafts") or {}), "cmd": set(st.get("cmds") or {})},
                          prune_stale=True, verify_remote=True)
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
        """Someone answered (read in the Gmail inbox): never email them again, and keep the reply visible.
        Box: suppression.csv + queue.json (replied) + leads.csv response_status. Worker: relay command."""
        emails = [C.norm_email(e) for e in emails if "@" in e]
        today = datetime.now().date().isoformat()
        for e in emails:
            C.add_suppression(self.supp, e, "replied (will not email again)", today)
        q = C.load_json(self.queue, [])
        n = 0
        for it in q:
            if C.norm_email(it.get("to")) in emails and not it.get("replied"):
                it["replied"] = True
                it.setdefault("followups_stopped", "replied (will not email again)")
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
        """New-lead slots for `today`: sum of inbox caps (ramp) minus sends already made today.
        Follow-ups were removed; caps go 100% to new leads. Pure read."""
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
        total_cap = min(sum(caps.values()), int(cfg.get("daily_total_cap", 280)))
        inboxes = set(caps)
        sent_today = pending = 0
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
        slots = max(0, total_cap - sent_today)
        res = {"date": today.isoformat(), "inbox_caps": sorted(set(caps.values())), "total_cap": total_cap,
               "followups_due_not_yet_sent": 0, "sent_today_by_new_sender": sent_today,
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
    ix = sub.add_parser("index", help="show / republish the relay index (inbox/index.json)")
    ix.add_argument("--reseed", action="store_true", help="rebuild from ONE KV list (keeps what the ledger knew)")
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
    elif a.cmd == "index":
        res = box.index.update(verify_remote=True, reseed=a.reseed)
        print("relay index: %d pending key(s), dropped %d, published %s" % (res["pending"], res["dropped"], res["published"]))
    elif a.cmd == "show-cmd":
        st = box.relay.get_json("outbox/status.json", {}) or {}
        r = (st.get("cmds") or {}).get(a.id)
        print(json.dumps(r, indent=1) if r else "not run yet (worker syncs every ~5 min)")


if __name__ == "__main__":
    main()
