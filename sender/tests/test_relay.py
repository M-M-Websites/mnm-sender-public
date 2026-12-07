"""Tests for the box <-> worker relay (deploy/relay_sync.py, deploy/box_relay.py, deploy/smoke_test.py).
No network, no email: the relay is an in-memory fake and the email verifier is stubbed."""
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DEPLOY = os.path.join(ROOT, "deploy")
sys.path.insert(0, DEPLOY)
sys.path.insert(0, os.path.dirname(HERE))

import relay_sync as RS  # noqa: E402
import box_relay as BR  # noqa: E402
import relay_client as RC  # noqa: E402
import smoke_test as ST  # noqa: E402
import send  # noqa: E402
from helpers import BODY  # noqa: E402

LEADS_HDR = "business_name,owner_first_name,email,state,email_status,contact_date\r\n"


class FakeRelay:
    def __init__(self):
        self.d = {}

    def get(self, k):
        return self.d.get(k)

    def get_json(self, k, default=None):
        b = self.d.get(k)
        return default if b is None else json.loads(b)

    def put(self, k, b):
        self.d[k] = b.encode() if isinstance(b, str) else b

    def put_json(self, k, o):
        self.put(k, json.dumps(o))

    def delete(self, k):
        self.d.pop(k, None)

    def list(self, prefix="", source=None):  # source="kv": a real KV list (one-time seeding / reconciliation)
        return sorted(k for k in self.d if k.startswith(prefix))


def draft(n, state="GA", to=None):
    b = "Relay Biz %d" % n
    return {"to": to or "owner%d@relay%d.com" % (n, n), "subject": "relay biz site",
            "body": BODY.format(b=b, city="Atlanta"), "business": b, "state": state, "batch_date": "2026-12-01"}


def make_data_dir():
    d = tempfile.mkdtemp(prefix="mnm-relay-test-")
    with open(os.path.join(DEPLOY, "config.render.json")) as fh:
        cfg = json.load(fh)
    cfg["paths"] = {k: os.path.join(d, os.path.basename(v)) for k, v in cfg["paths"].items()}
    p = os.path.join(d, "config.json")
    with open(p, "w") as fh:
        json.dump(cfg, fh)
    return d, p


def ok_verify(addr, resolver=None):
    return {"status": "ok", "notes": []}


class WorkerSyncTests(unittest.TestCase):
    def setUp(self):
        self.dir, self.cfg = make_data_dir()
        self.r = FakeRelay()
        self.r.put("box/leads.csv", LEADS_HDR + "Old Biz,,old@biz.com,GA,sent,2026-11-20\r\n")
        self.r.put("box/queue.json", json.dumps([{"to": "old@biz.com", "business": "Old Biz", "status": "sent"}]))
        self.r.put("box/suppression.csv", "email,reason,date\nnope@x.com,opt-out,2026-11-21\n")
        self.logs = []
        self.ws = RS.WorkerSync(self.r, self.dir, self.cfg, "live", log=self.logs.append,
                                run_child=lambda args: (0, "ran " + " ".join(os.path.basename(a) for a in args)))

    def test_history_pull_seeds_disk_and_unions_suppression(self):
        self.ws.sync()
        for f in ("leads.csv", "queue.json", "suppression.csv"):
            self.assertTrue(os.path.exists(os.path.join(self.dir, f)))
            self.assertEqual(os.stat(os.path.join(self.dir, f)).st_mode & 0o777, 0o600)
        self.assertIn("nope@x.com", open(os.path.join(self.dir, "suppression.csv")).read())

    def test_bad_box_queue_is_not_installed(self):
        self.r.put("box/queue.json", "{not json")
        with self.assertRaises(ValueError):
            self.ws.pull_history()
        self.assertFalse(os.path.exists(os.path.join(self.dir, "queue.json")))

    def test_drafts_are_enqueued_deduped_and_deleted(self):
        self.r.put_json("inbox/drafts/d-1.json", [draft(1), draft(2, to="old@biz.com"), draft(3, to="nope@x.com")])
        with mock.patch.object(send.verify_email, "verify", ok_verify):
            self.ws.sync()
        self.assertEqual(self.r.list("inbox/"), [])
        q = json.load(open(os.path.join(self.dir, "queue-v2.json")))
        self.assertEqual([x["to"] for x in q], ["owner1@relay1.com"])
        self.assertEqual(q[0]["draft_id"], "d-1")
        st = self.r.get_json("outbox/status.json")
        self.assertEqual(st["drafts"]["d-1"]["queued"], 1)
        self.assertEqual(len(st["drafts"]["d-1"]["rejected"]), 2)
        self.assertNotIn("body", st["queue_v2"][0])  # status never carries bodies

    def test_same_draft_id_is_never_enqueued_twice(self):
        with mock.patch.object(send.verify_email, "verify", ok_verify):
            self.r.put_json("inbox/drafts/d-2.json", [draft(5)])
            self.ws.sync()
            self.r.put_json("inbox/drafts/d-2.json", [draft(6)])
            self.ws.sync()
        q = json.load(open(os.path.join(self.dir, "queue-v2.json")))
        self.assertEqual(len(q), 1)

    def test_commands_allow_list_and_internal_only_smoke(self):
        self.r.put_json("inbox/cmd/c-1.json", {"cmd": "rm -rf"})
        self.r.put_json("inbox/cmd/c-2.json", {"cmd": "smoke_test", "to": "lead@customer.com"})
        self.r.put_json("inbox/cmd/c-3.json", {"cmd": "smoke_test", "to": "mnmwebsitesforyou@gmail.com"})
        self.r.put_json("inbox/cmd/c-4.json", {"cmd": "check_replies", "days": 99})
        self.ws.sync()
        cmds = self.r.get_json("outbox/status.json")["cmds"]
        self.assertIn("refused", cmds["c-1"]["rc"])
        self.assertIn("refused", cmds["c-2"]["rc"])
        self.assertEqual(cmds["c-3"]["rc"], 0)
        self.assertIn("--days 14", cmds["c-4"]["output"])
        self.assertEqual(self.r.list("inbox/"), [])

    def test_check_replies_dry_run_unless_live_or_apply(self):
        ws = RS.WorkerSync(self.r, self.dir, self.cfg, "dry-run", log=self.logs.append,
                           run_child=lambda args: (0, " ".join(args)))
        self.assertIn("--dry-run", ws.run_cmd({"cmd": "check_replies"})["output"])
        self.assertNotIn("--dry-run", ws.run_cmd({"cmd": "check_replies", "apply": True})["output"])

    def test_unsuppress_internal_only_removes_our_addresses(self):
        p = os.path.join(self.dir, "suppression.csv")
        with open(p, "w") as fh:
            fh.write("email,reason,date\nmnmwebsitesforyou@gmail.com,opt-out reply,2026-12-01\n"
                     "x@trymnmwebsites.com,bounce,2026-12-01\nreal@lead.com,opt-out reply,2026-12-01\n")
        res = self.ws.run_cmd({"cmd": "unsuppress_internal"})
        self.assertEqual(res["removed"], 2)
        self.assertEqual([r["email"] for r in csv.DictReader(open(p))], ["real@lead.com"])

    def test_publish_only_when_changed(self):
        self.ws.sync()
        n = self.ws.publish()
        self.assertEqual(n, 0)


class BoxMergeTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="mnm-box-test-")
        with open(os.path.join(self.root, "leads.csv"), "w", newline="") as fh:
            fh.write(LEADS_HDR + "Relay Biz 1,,owner1@relay1.com,GA,,\r\nRelay Biz 2,,owner2@relay2.com,GA,,\r\n"
                     "Done Biz,,done@biz.com,GA,sent,2026-11-20\r\n")
        with open(os.path.join(self.root, "queue.json"), "w") as fh:
            json.dump([{"to": "done@biz.com", "business": "Done Biz", "status": "sent"}], fh)
        with open(os.path.join(self.root, "suppression.csv"), "w") as fh:
            fh.write("email,reason,date\n")
        self.r = FakeRelay()
        self.box = BR.Box(self.root, self.r, out=lambda s: None)

    def leads(self):
        return {r["email"]: r for r in csv.DictReader(open(os.path.join(self.root, "leads.csv"), newline=""))}

    def test_submit_marks_queued_and_uploads(self):
        did = self.box.submit([draft(1), draft(2)], "d-t1")
        self.assertEqual(did, "d-t1")
        self.assertEqual(len(self.r.get_json("inbox/drafts/d-t1.json")), 2)
        q = json.load(open(os.path.join(self.root, "queue.json")))
        self.assertEqual([x["status"] for x in q], ["sent", "submitted", "submitted"])
        self.assertEqual(self.leads()["owner1@relay1.com"]["email_status"], "queued")
        self.assertIn("box/leads.csv", self.r.d)
        self.assertTrue(open(os.path.join(self.root, "leads.csv"), newline="").read().endswith("\r\n"))

    def test_submit_rejects_incomplete_drafts(self):
        d = draft(1)
        d.pop("state")
        with self.assertRaises(SystemExit):
            self.box.submit([d], "d-bad")
        self.assertEqual(self.r.list("inbox/"), [])

    def test_submit_rejects_drafts_that_break_the_cold_email_rules(self):
        d = draft(1)
        d["body"] = "Hey there,\n\n" + d["body"] + "\nOnly $600 \u2014 see https://x.com"
        with self.assertRaises(SystemExit) as cm:
            self.box.submit([d], "d-badrules")
        self.assertIn("cold-email rules", str(cm.exception))
        self.assertEqual(self.r.list("inbox/"), [])

    def test_pull_merges_status_and_never_imports_internal_suppression(self):
        self.box.submit([draft(1), draft(2)], "d-t2")
        status = {"queue_v2": [
            {"to": "owner1@relay1.com", "business": "Relay Biz 1", "status": "sent", "sent_at": "2026-12-01T15:10:00-05:00",
             "sent_from": "michael@getmnmwebsites.com", "message_id": "<m1>", "draft_id": "d-t2"},
            {"to": "done@biz.com", "business": "Done Biz", "status": "skipped", "skip_reason": "x"}],
            "drafts": {"d-t2": {"queued": 1, "rejected": [{"to": "owner2@relay2.com", "why": ["verifier: bad"]}]}},
            "cmds": {}, "mode": "live", "updated_at": "now"}
        self.r.put_json("outbox/status.json", status)
        self.r.put("outbox/suppression.csv", "email,reason,date\nmnmwebsitesforyou@gmail.com,opt-out reply,2026-12-01\n"
                                             "gone@lead.com,bounce,2026-12-01\n")
        summary = self.box.pull(save_dir=os.path.join(self.root, "relay-out"))
        q = {x["to"]: x for x in json.load(open(os.path.join(self.root, "queue.json")))}
        self.assertEqual(q["owner1@relay1.com"]["status"], "sent")
        self.assertEqual(q["owner2@relay2.com"]["status"], "rejected")
        self.assertEqual(q["done@biz.com"]["status"], "sent")  # never downgraded
        L = self.leads()
        self.assertEqual((L["owner1@relay1.com"]["email_status"], L["owner1@relay1.com"]["contact_date"]), ("sent", "2026-12-01"))
        self.assertEqual(L["owner2@relay2.com"]["email_status"], "skipped")
        self.assertEqual(L["done@biz.com"]["email_status"], "sent")
        supp = open(os.path.join(self.root, "suppression.csv")).read()
        self.assertIn("gone@lead.com", supp)
        self.assertNotIn("mnmwebsitesforyou@gmail.com", supp)
        self.assertEqual(summary["suppression_added"], 1)


class SmokeAndClientTests(unittest.TestCase):
    def test_smoke_refuses_non_internal_recipient(self):
        with self.assertRaises(SystemExit):
            ST.main(["--config", "/nonexistent.json", "--to", "someone@customer.com"])

    def test_internal_detection(self):
        self.assertTrue(RS.is_internal("MNMWebsitesForYou@gmail.com"))
        self.assertTrue(RS.is_internal("x@mnmwebsiteshq.com"))
        self.assertFalse(RS.is_internal("owner@gmail.com"))
        self.assertTrue(RS.is_internal("mnmwebsitesforyou+e2e2@gmail.com"))
        self.assertFalse(RS.is_internal("someoneelse+mnmwebsitesforyou@gmail.com"))

    def test_client_never_shows_token(self):
        r = RC.Relay("tok-SECRET-123")
        self.assertNotIn("SECRET", repr(r))
        with self.assertRaises(RC.RelayError):
            RC.Relay("")

    def test_client_sends_bearer_and_maps_404(self):
        import urllib.error
        seen = {}

        def opener(req, timeout=None):
            seen["auth"] = req.get_header("Authorization")
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b""))
        r = RC.Relay("tok", "https://relay.invalid", opener=opener)
        self.assertIsNone(r.get("box/x.json"))
        self.assertEqual(seen["auth"], "Bearer tok")



class FollowupRelayTests(unittest.TestCase):
    def setUp(self):
        self.dir, self.cfg = make_data_dir()
        self.r = FakeRelay()
        self.calls = []
        self.ws = RS.WorkerSync(self.r, self.dir, self.cfg, "live", log=lambda s: None,
                                run_child=lambda args: (self.calls.append(args) or (0, "ok")))
        with open(os.path.join(self.dir, "suppression.csv"), "w") as fh:
            fh.write("email,reason,date\n")
        with open(os.path.join(self.dir, "queue-v2.json"), "w") as fh:
            json.dump([{"to": "lead@biz.com", "business": "B", "status": "sent"},
                       {"to": "mnmwebsitesforyou@gmail.com", "business": "T", "status": "sent"}], fh)

    def test_mark_replied_suppresses_and_flags_queue(self):
        res = self.ws.run_cmd({"cmd": "mark_replied", "emails": "Lead@Biz.com, junk"})
        self.assertEqual((res["rc"], res["suppressed_new"], res["queue_flagged"]), (0, 1, 1))
        q = json.load(open(os.path.join(self.dir, "queue-v2.json")))
        self.assertTrue(q[0]["replied"])
        self.assertIn("lead@biz.com", open(os.path.join(self.dir, "suppression.csv")).read())
        self.assertIn("refused", self.ws.run_cmd({"cmd": "mark_replied", "emails": ""})["rc"])

    def test_purge_internal_keeps_real_leads(self):
        self.assertEqual(self.ws.run_cmd({"cmd": "purge_internal"})["removed"], 1)
        q = json.load(open(os.path.join(self.dir, "queue-v2.json")))
        self.assertEqual([x["to"] for x in q], ["lead@biz.com"])

    def test_simulate_is_dry_run_only_and_validates_start(self):
        self.ws.run_cmd({"cmd": "simulate", "start": "2026-12-08"})
        args = self.calls[-1]
        self.assertIn("--simulate", args)
        self.assertNotIn("--live", args)
        self.assertIn("2026-12-08T10:00:00-05:00", args)
        self.assertIn("refused", self.ws.run_cmd({"cmd": "simulate", "start": "x; rm -rf /"})["rc"])


class BoxFollowupTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="mnm-box-fu-")
        with open(os.path.join(self.root, "leads.csv"), "w", newline="") as fh:
            fh.write(LEADS_HDR.rstrip() + ",response_status\r\nBiz One,,one@biz.com,GA,sent,2026-12-01,\r\n")
        with open(os.path.join(self.root, "queue.json"), "w") as fh:
            json.dump([{"to": "one@biz.com", "business": "Biz One", "status": "sent", "sent_from": "michael@getmnmwebsites.com",
                        "sent_at": "2026-12-01T10:00:00-05:00", "message_id": "<a@x>"},
                       {"to": "mnmwebsitesforyou@gmail.com", "business": "T", "status": "submitted"}], fh)
        with open(os.path.join(self.root, "suppression.csv"), "w") as fh:
            fh.write("email,reason,date\n")
        self.r = FakeRelay()
        self.box = BR.Box(self.root, self.r, out=lambda s: None)

    def test_mark_replied_box_and_relay(self):
        cid = self.box.mark_replied(["One@Biz.com"], "wants a look")
        q = json.load(open(os.path.join(self.root, "queue.json")))
        self.assertTrue(q[0]["replied"])
        self.assertIn("one@biz.com", open(os.path.join(self.root, "suppression.csv")).read())
        self.assertIn("replied", open(os.path.join(self.root, "leads.csv")).read())
        self.assertEqual(self.r.get_json("inbox/cmd/%s.json" % cid)["emails"], ["one@biz.com"])
        self.assertIn("box/suppression.csv", self.r.d)

    def test_pull_carries_followups_and_stops(self):
        st = {"queue_v2": [{"to": "one@biz.com", "business": "Biz One", "status": "sent",
                            "followups": [{"step": 1, "sent_at": "2026-12-04T10:00:00-05:00", "message_id": "<f@x>"}],
                            "followups_stopped": "replied"}], "drafts": {}, "cmds": {}, "mode": "live", "updated_at": "n"}
        self.r.put_json("outbox/status.json", st)
        self.box.pull(save_dir=os.path.join(self.root, "relay-out"))
        q = json.load(open(os.path.join(self.root, "queue.json")))
        self.assertEqual(q[0]["followups"][0]["step"], 1)
        self.assertEqual(q[0]["followups_stopped"], "replied")

    def test_capacity_ignores_followups_and_gives_caps_to_new_leads(self):
        from datetime import date
        cfg = os.path.join(DEPLOY, "config.render.json")
        # A sent thread on 12/01 would have been "due" on 12/04; follow-ups are gone, so due is always 0
        # and that slot stays available for a new lead. 12/04 is 3 business days after the Zoho start: 9 * 8 = 72,
        # plus the Gmail inbox (started 12/02, 2 business days in, still 5) = 77.
        res = self.box.capacity(date(2026, 12, 4), cfg)
        self.assertEqual(res["followups_due_not_yet_sent"], 0)
        self.assertEqual(res["total_cap"], 77)
        self.assertEqual(res["sent_today_by_new_sender"], 0)
        self.assertEqual(res["new_lead_slots_left_today"], 77)
        self.assertEqual(res["already_submitted_waiting"], 1)
        self.assertEqual(res["find_this_many_new_leads"], 76)
        day0 = self.box.capacity(date(2026, 12, 1), cfg)
        self.assertEqual(day0["followups_due_not_yet_sent"], 0)
        self.assertEqual(day0["total_cap"], 45)
        self.assertEqual(day0["sent_today_by_new_sender"], 1)  # the 12/01 send in the fixture
        self.assertEqual(day0["new_lead_slots_left_today"], 44)

    def test_rejection_from_another_draft_never_touches_a_submitted_row(self):
        self.box.submit([draft(1)], "d-new")
        st = {"queue_v2": [], "drafts": {"d-old": {"rejected": [{"to": "owner1@relay1.com", "why": ["x"]}]}},
              "cmds": {}, "mode": "live", "updated_at": "n"}
        self.r.put_json("outbox/status.json", st)
        self.box.pull(save_dir=os.path.join(self.root, "relay-out"))
        q = {x["to"]: x for x in json.load(open(os.path.join(self.root, "queue.json")))}
        self.assertEqual(q["owner1@relay1.com"]["status"], "submitted")

    def test_purge_internal_rows(self):
        self.assertEqual(self.box.purge_internal(), 1)
        self.assertEqual(len(json.load(open(os.path.join(self.root, "queue.json")))), 1)

if __name__ == "__main__":
    unittest.main()
