import json
import unittest
from datetime import datetime, timedelta, timezone

from helpers import Sandbox, item, _dump, _load
import check_replies as R
import cold_template as T
import mnm_common as C
import send as S

# Monday 2026-12-14 10:00 ET
MON = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
FIRST_SENT = "2026-12-14T10:05:00-05:00"


class FakeTransport:
    def __init__(self):
        self.sent = []

    def send(self, inbox, msg):
        self.sent.append((inbox["address"], msg))


def sent_item(n, sent_from="u0@spare0.com", sent_at=FIRST_SENT, **kw):
    it = item(n)
    it.update(status="sent", sent_at=sent_at, sent_from=sent_from, message_id="<orig%d@spare0.com>" % n)
    it.update(kw)
    return it


def make(sb, start, mode="live", transport=None):
    import random
    return S.Sender(S.Config(sb.cfg_path), mode=mode, clock=S.SimClock(start), transport=transport,
                    rng=random.Random(1), out=lambda *_: None)


def days(n):
    return MON + timedelta(days=n)


class Schedule(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(n_inboxes=2, live_enabled=True, queue=[sent_item(1)])

    def tearDown(self):
        self.sb.cleanup()

    def run_at(self, when, **kw):
        t = FakeTransport()
        n = make(self.sb, when, transport=t).run(idle_exit_after=timedelta(hours=1), **kw)
        return n, t

    def test_nothing_before_3_business_days(self):
        for d in (0, 1, 2):          # Mon, Tue, Wed
            n, t = self.run_at(days(d))
            self.assertEqual(n, 0, d)
        self.assertEqual(self.sb.queue()[0].get("followups"), None)

    def test_followup_1_on_business_day_3_then_followup_2_on_day_7(self):
        n, t = self.run_at(days(3))   # Thursday
        self.assertEqual(n, 1)
        addr, m = t.sent[0]
        self.assertEqual(addr, "u0@spare0.com")                      # same inbox as the first email
        self.assertEqual(m["To"], item(1)["to"])
        self.assertEqual(m["Subject"], "Re: test biz site")
        self.assertEqual(m["In-Reply-To"], "<orig1@spare0.com>")
        self.assertEqual(m["References"], "<orig1@spare0.com>")
        body = m.get_content()
        self.assertTrue(body.startswith(T.FOLLOWUP_TEXTS[1]))
        self.assertIn('Reply "no thanks"', body)
        self.assertIn("PO Box 1, Atlanta, GA 30301", body)
        q = self.sb.queue()[0]
        self.assertEqual([f["step"] for f in q["followups"]], [1])
        self.assertEqual(q["status"], "sent")
        # no second follow-up the same day, nor next day (needs 7 business days since the first email)
        self.assertEqual(self.run_at(days(3))[0], 0)
        self.assertEqual(self.run_at(days(4))[0], 0)
        n, t = self.run_at(days(8))    # Tue Dec 22 = 6 business days
        self.assertEqual(n, 0)
        n, t = self.run_at(days(9))    # Wed Dec 23 = 7 business days
        self.assertEqual(n, 1)
        self.assertTrue(t.sent[0][1].get_content().startswith(T.FOLLOWUP_TEXTS[2]))
        self.assertEqual([f["step"] for f in self.sb.queue()[0]["followups"]], [1, 2])
        # never a third
        self.assertEqual(self.run_at(days(20))[0], 0)

    def test_skip_dates_weekends_and_hours(self):
        self.assertEqual(self.run_at(days(5))[0], 0)                                # Saturday
        self.assertEqual(self.run_at(datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc))[0], 0)   # 7am ET

    def test_followups_count_against_the_inbox_cap_and_log(self):
        n, t = self.run_at(days(3))
        log = self.sb.log()
        self.assertEqual(log[-1]["result"], "sent")
        self.assertIn("followup 1", log[-1]["detail"])
        st = _load(self.sb.path("sender", "state.json"))
        self.assertEqual(st["inboxes"]["u0@spare0.com"]["sent_today"], 1)

    def test_dry_run_never_sends_or_writes(self):
        before = self.sb.queue()
        t = S.DryRunTransport()
        n = make(self.sb, days(3), mode="dry-run", transport=t).run(idle_exit_after=timedelta(hours=1))
        self.assertEqual(n, 1)
        self.assertEqual(self.sb.queue(), before)
        self.assertIn("followup 1", self.sb.log()[-1]["detail"])

    def test_disabled_in_config(self):
        cfg = _load(self.sb.cfg_path)
        cfg["followups"]["enabled"] = False
        _dump(cfg, self.sb.cfg_path)
        self.assertEqual(self.run_at(days(3))[0], 0)

    def test_old_gmail_era_items_are_never_followed_up(self):
        legacy = {"to": "old@x.com", "subject": "Website idea for Old Biz", "body": "x", "business": "Old Biz",
                  "state": "GA", "status": "sent", "sent_at": "2026-11-17T12:17:50-05:00", "message_id": "1a1ea83c4fb5efba"}
        _dump([legacy], self.sb.path("sender", "queue-v2.json"))
        self.assertEqual(self.run_at(days(3))[0], 0)


class Stops(unittest.TestCase):
    def tearDown(self):
        self.sb.cleanup()

    def go(self, queue, suppression=None, when=None):
        self.sb = Sandbox(n_inboxes=2, live_enabled=True, queue=queue, suppression=suppression)
        t = FakeTransport()
        n = make(self.sb, when or days(3), transport=t).run(idle_exit_after=timedelta(hours=1))
        return n, t

    def test_opt_out_or_bounce_or_reply_in_suppression_stops_everything(self):
        to = item(1)["to"]
        n, t = self.go([sent_item(1)], suppression=[to])
        self.assertEqual(n, 0)
        self.assertEqual(t.sent, [])
        self.assertIn("followup 1 blocked", self.sb.log()[-1]["detail"])
        self.assertIn("suppressed", self.sb.log()[-1]["detail"])
        self.assertTrue(self.sb.queue()[0]["followups_stopped"])

    def test_stop_after_first_followup_if_they_reply_in_between(self):
        self.sb = Sandbox(n_inboxes=2, live_enabled=True, queue=[sent_item(1)])
        t = FakeTransport()
        self.assertEqual(make(self.sb, days(3), transport=t).run(idle_exit_after=timedelta(hours=1)), 1)
        C.add_suppression(self.sb.path("suppression.csv"), item(1)["to"], "replied (follow-ups stopped)", "2026-12-17")
        t2 = FakeTransport()
        self.assertEqual(make(self.sb, days(9), transport=t2).run(idle_exit_after=timedelta(hours=1)), 0)
        self.assertEqual(t2.sent, [])

    def test_bounced_or_replied_flags(self):
        n, t = self.go([sent_item(1, status="bounced"), sent_item(2, replied=True), sent_item(3, followups_stopped="x")])
        self.assertEqual(n, 0)

    def test_inbox_disabled_by_auth_failure_is_not_replaced(self):
        import smtplib
        self.sb = Sandbox(n_inboxes=2, live_enabled=True, queue=[sent_item(1, sent_from="u0@spare0.com")])

        class Bad(FakeTransport):
            def send(self, inbox, msg):
                raise smtplib.SMTPAuthenticationError(535, b"bad")
        t = Bad()
        n = make(self.sb, days(3), transport=t).run(idle_exit_after=timedelta(hours=1))
        self.assertEqual(n, 0)
        self.assertEqual(self.sb.queue()[0].get("followups"), None)

    def test_hard_bounce_on_followup_suppresses(self):
        import smtplib
        self.sb = Sandbox(n_inboxes=2, live_enabled=True, queue=[sent_item(1)])

        class Refuse(FakeTransport):
            def send(self, inbox, msg):
                raise smtplib.SMTPRecipientsRefused({msg["To"]: (550, b"no such user")})
        make(self.sb, days(3), transport=Refuse()).run(idle_exit_after=timedelta(hours=1))
        self.assertIn(item(1)["to"], [r["email"] for r in self.sb.suppression()])
        self.assertEqual(self.sb.queue()[0]["status"], "bounced")

    def test_followups_do_not_block_first_emails(self):
        q = [sent_item(1), item(2)]
        self.sb = Sandbox(n_inboxes=2, live_enabled=True, queue=q)
        t = FakeTransport()
        n = make(self.sb, days(3), transport=t).run(idle_exit_after=timedelta(hours=2))
        self.assertEqual(n, 2)
        subjects = sorted(m["Subject"] for _, m in t.sent)
        self.assertEqual(subjects, ["Re: test biz site", "test biz site"])


class ReplyCapture(unittest.TestCase):
    def test_apply_replied_adds_repliers_not_autoreplies_or_ourselves(self):
        sb = Sandbox()
        try:
            p = sb.path("suppression.csv")
            res = [{"kind": "reply", "email": "owner@a.com", "detail": "who?", "thread_to": "other@a.com"},
                   {"kind": "interested", "email": "yes@b.com", "detail": "yes"},
                   {"kind": "auto_reply", "email": "ooo@c.com", "detail": "away"},
                   {"kind": "soft_bounce", "email": "full@d.com", "detail": "4.2.2"},
                   {"kind": "reply", "email": "mnmwebsitesforyou@gmail.com", "detail": "us"},
                   {"kind": "reply", "email": "u0@spare0.com", "detail": "us"}]
            self.assertEqual(R.apply_replied(res, p, "2026-12-14", ["u0@spare0.com"], dry_run=True), 3)
            self.assertEqual(len(sb.suppression()), 0)
            self.assertEqual(R.apply_replied(res, p, "2026-12-14", ["u0@spare0.com"]), 3)
            rows = {r["email"]: r["reason"] for r in sb.suppression()}
            self.assertEqual(set(rows), {"owner@a.com", "other@a.com", "yes@b.com"})
            self.assertTrue(all(v.startswith("replied") for v in rows.values()))
            self.assertEqual(R.apply_replied(res, p, "2026-12-14", ["u0@spare0.com"]), 0)
        finally:
            sb.cleanup()

    def test_new_optout_wording_is_captured(self):
        quote = '\n\nOn Mon, Dec 14, 2026 at 10:02 AM Michael <michael@spare1.com> wrote:\n> Not interested? Reply "no thanks" and I won\'t email you again.\n'
        from test_check_replies import reply
        for b in ("no thanks", "No thanks.", "Not interested", "stop", "Stop!", "Please stop emailing me", "unsubscribe"):
            self.assertEqual(R.classify(reply(b + quote))["kind"], "opt_out", b)
        # our own footer line pasted UNquoted (Outlook-style top posting) is not an opt-out by itself
        footer = 'Not interested? Reply "no thanks" and I won\'t email you again.'
        self.assertEqual(R.classify(reply("Who built this for us?\n\n" + footer))["kind"], "reply")
        # but a real "no thanks" above the pasted footer still is
        self.assertEqual(R.classify(reply("No thanks\n\n" + footer))["kind"], "opt_out")

    def test_mark_replied_cli(self):
        import io
        from contextlib import redirect_stdout
        sb = Sandbox()
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                S.main(["--config", sb.cfg_path, "mark-replied", "Owner@Shop.com"])
            self.assertIn("owner@shop.com", [r["email"] for r in sb.suppression()])
            self.assertIn("replied", sb.suppression()[0]["reason"])
        finally:
            sb.cleanup()


class SafetyNet(unittest.TestCase):
    def test_bad_followup_text_is_blocked_before_sending(self):
        sb = Sandbox(n_inboxes=2, live_enabled=True, queue=[sent_item(1)])
        try:
            old = T.FOLLOWUP_TEXTS[1]
            T.FOLLOWUP_TEXTS[1] = "Just checking in \u2014 any thoughts?"
            t = FakeTransport()
            n = make(sb, days(3), transport=t).run(idle_exit_after=timedelta(hours=1))
            T.FOLLOWUP_TEXTS[1] = old
            self.assertEqual((n, t.sent), (0, []))
            self.assertIn("lint", sb.log()[-1]["detail"])
        finally:
            T.FOLLOWUP_TEXTS[1] = old
            sb.cleanup()

    def test_enqueue_rejects_old_template_drafts(self):
        sb = Sandbox()
        try:
            cfg = S.Config(sb.cfg_path)
            old = {"to": "o@x.com", "business": "Old Biz", "state": "GA", "subject": "Website idea for Old Biz",
                   "body": "Hey there,\n\nWe're Michael Abate and Winston Moore, and we build professional websites. We've already built a full website for Old Biz. "
                           "There's no obligation to buy anything \u2014 we'll work out a price that works for both of us.\n\nWebsite: https://mnmwebsitesforyou.com\n"
                           "Michael: https://www.linkedin.com/in/michael-abate-tsu/"}

            def resolver(d):
                return {"mx": [(10, "mx." + d)], "has_a": False, "nxdomain": False, "checked": True}
            added, rejected = S.enqueue(cfg, [old], resolver=resolver, out=lambda *_: None)
            self.assertEqual(added, 0)
            why = " | ".join(rejected[0][1])
            for needle in ("Hey", "obligation", "price", "dash", "linkedin", "link", "words"):
                self.assertIn(needle.lower(), why.lower(), needle)
        finally:
            sb.cleanup()


if __name__ == "__main__":
    unittest.main()
