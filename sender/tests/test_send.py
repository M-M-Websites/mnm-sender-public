import smtplib
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from helpers import Sandbox, item
import send as S

MON_10ET = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)   # Monday 10:00 ET
SAT_NOON = datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc)
MON_8ET = datetime(2026, 12, 14, 13, 0, tzinfo=timezone.utc)


class NoSMTP(Exception):
    pass


def forbid_smtp(*a, **k):
    raise NoSMTP("smtplib.SMTP must never be constructed in dry-run")


class FakeTransport:
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail or {}

    def send(self, inbox, msg):
        exc = self.fail.get(msg["To"]) or self.fail.get(inbox["address"])
        if exc:
            raise exc
        self.sent.append((inbox["address"], msg))


def make(sb, mode="dry-run", start=MON_10ET, transport=None, seed=1):
    import random
    cfg = S.Config(sb.cfg_path)
    return S.Sender(cfg, mode=mode, clock=S.SimClock(start), transport=transport,
                    rng=random.Random(seed), out=lambda *_: None)


class DryRun(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(queue=[item(i) for i in range(20)])

    def tearDown(self):
        self.sb.cleanup()

    @mock.patch("smtplib.SMTP", side_effect=forbid_smtp)
    @mock.patch("smtplib.SMTP_SSL", side_effect=forbid_smtp)
    def test_dry_run_sends_nothing_and_leaves_queue(self, *_):
        before = self.sb.queue()
        s = make(self.sb)
        n = s.run(idle_exit_after=timedelta(hours=12))
        self.assertEqual(n, 20)
        self.assertEqual(self.sb.queue(), before)                # real queue statuses untouched
        self.assertTrue(all(r["mode"] == "dry-run" for r in self.sb.log()))
        self.assertEqual(len(s.transport.sent), 20)               # DryRunTransport only

    def test_dry_run_ignores_injected_real_transport(self):
        real = FakeTransport()
        s = make(self.sb, transport=real)
        s.run(max_sends=3)
        self.assertEqual(real.sent, [])

    def test_weekend_nothing(self):
        s = make(self.sb, start=SAT_NOON)
        self.assertEqual(s.run(idle_exit_after=timedelta(hours=1)), 0)

    def test_waits_for_business_hours(self):
        s = make(self.sb, start=MON_8ET)
        s.run(max_sends=1, idle_exit_after=timedelta(hours=3))
        self.assertGreaterEqual(s.clock.now(), datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc))


class CapsAndGaps(unittest.TestCase):
    def tearDown(self):
        self.sb.cleanup()

    def test_day_one_cap_is_10_per_inbox(self):
        self.sb = Sandbox(n_inboxes=9, queue=[item(i) for i in range(150)])
        s = make(self.sb)
        n = s.run(idle_exit_after=timedelta(hours=12))
        self.assertEqual(n, 90)
        per = {}
        for a, _ in s.transport.sent:
            per[a] = per.get(a, 0) + 1
        self.assertEqual(set(per.values()), {10})

    def test_ramped_inbox_and_total_cap(self):
        self.sb = Sandbox(n_inboxes=9, start_date="2026-10-01", queue=[item(i) for i in range(400)])
        s = make(self.sb)
        n = s.run(idle_exit_after=timedelta(hours=12))
        self.assertEqual(n, 270)  # 9 x 30 (daily_total_cap is 280 = 9 x 30 + the Gmail inbox's 10)

    def test_gap_3_to_9_minutes_per_inbox(self):
        self.sb = Sandbox(n_inboxes=1, queue=[item(i) for i in range(10)])
        s = make(self.sb)
        times = []
        orig = s.send_one

        def spy(i, it, ib):
            times.append(s.clock.now())
            return orig(i, it, ib)
        s.send_one = spy
        s.run(idle_exit_after=timedelta(hours=12))
        gaps = [(b - a).total_seconds() / 60 for a, b in zip(times, times[1:])]
        self.assertEqual(len(times), 10)
        self.assertTrue(all(3 <= g <= 10.5 for g in gaps), gaps)  # +1 min loop granularity

    def test_no_two_sends_within_20_seconds(self):
        self.sb = Sandbox(n_inboxes=9, queue=[item(i) for i in range(40)])
        s = make(self.sb)
        times = []
        orig = s.send_one

        def spy(i, it, ib):
            times.append(s.clock.now())
            return orig(i, it, ib)
        s.send_one = spy
        s.run(idle_exit_after=timedelta(hours=12))
        self.assertEqual(len(times), 40)
        self.assertTrue(all((b - a).total_seconds() >= 20 for a, b in zip(times, times[1:])))

    def test_dry_run_log_says_would_send(self):
        self.sb = Sandbox(queue=[item(1)])
        make(self.sb).run(idle_exit_after=timedelta(hours=1))
        self.assertEqual([r["result"] for r in self.sb.log()], ["would_send"])

    def test_future_start_date_sends_nothing(self):
        self.sb = Sandbox(start_date="2027-01-04", queue=[item(1)])
        self.assertEqual(make(self.sb).run(idle_exit_after=timedelta(hours=1)), 0)


class Gates(unittest.TestCase):
    def tearDown(self):
        self.sb.cleanup()

    def test_one_per_business_and_suppression(self):
        q = [item(1, to="dup@a.com", business="Shiny Cars LLC"),
             item(2, to="other@a.com", business="Shiny Cars"),          # same business
             item(3, to="sent@before.com"),                             # in leads.csv as sent
             item(4, to="x@blocked.com"),                               # domain suppressed
             item(5, to="optout@a.com"),                                # email suppressed
             item(6, business="Already Emailed Co"),                    # business in legacy queue
             item(7)]
        self.sb = Sandbox(queue=q, suppression=["@blocked.com", "optout@a.com"],
                          leads=[{"business_name": "Prev", "email": "sent@before.com", "state": "GA", "email_status": "sent"}],
                          legacy=[{"to": "zzz@q.com", "business": "Already Emailed Co.", "status": "sent"}])
        s = make(self.sb)
        s.run(idle_exit_after=timedelta(hours=12))
        to = [m["To"] for _, m in s.transport.sent]
        self.assertEqual(to, ["dup@a.com", item(7)["to"]])

    def test_content_guard(self):
        bad = [dict(item(1), body=item(1)["body"] + "\nHere is your preview."),
               dict(item(2), body=item(2)["body"] + "\nOnly $600."),
               dict(item(3), body=item(3)["body"] + "\nhttps://their-site.com"),
               dict(item(4), body="Hi, we make websites."),
               dict(item(5), state="")]
        self.sb = Sandbox(queue=bad)
        s = make(self.sb)
        self.assertEqual(s.run(idle_exit_after=timedelta(hours=12)), 0)
        reasons = [r["detail"] for r in self.sb.log() if r["result"] == "skipped"]
        self.assertEqual(len(reasons), 5)
        self.assertIn("preview", reasons[0])
        self.assertIn("price", reasons[1])
        self.assertIn("their-site.com", reasons[2])

    def test_opt_out_added_mid_run_is_honoured(self):
        self.sb = Sandbox(n_inboxes=1, queue=[item(1), item(2, to="late@optout.com")])
        s = make(self.sb)
        s.run(max_sends=1)
        import mnm_common as C
        C.add_suppression(self.sb.path("suppression.csv"), "late@optout.com", "opt-out reply", "2026-12-14")
        s.run(idle_exit_after=timedelta(hours=1))
        self.assertEqual([m["To"] for _, m in s.transport.sent], [item(1)["to"]])

    def test_live_refused_without_flag_address(self):
        self.sb = Sandbox(queue=[item(1)], live_enabled=False)
        with self.assertRaises(SystemExit):
            make(self.sb, mode="live", transport=FakeTransport()).run()
        self.sb.cleanup()
        self.sb = Sandbox(queue=[item(1)], live_enabled=True, address="{MAILING_ADDRESS}")
        with self.assertRaises(SystemExit):
            make(self.sb, mode="live", transport=FakeTransport()).run()


class MessageFormat(unittest.TestCase):
    def test_headers_and_footer(self):
        sb = Sandbox()
        try:
            cfg = S.Config(sb.cfg_path)
            m = S.build_message(item(1), {"address": "michael@spare1.com"}, cfg, MON_10ET)
            self.assertEqual(m["Reply-To"], "mnmwebsitesforyou@gmail.com")
            self.assertEqual(m["List-Unsubscribe"], "<mailto:michael@spare1.com?subject=unsubscribe>")
            self.assertIn("@spare1.com>", m["Message-ID"])
            self.assertIn("michael@spare1.com", m["From"])
            body = m.get_content()
            self.assertIn("PO Box 1, Atlanta, GA 30301", body)
            self.assertIn('Reply "no thanks" and I won\'t email you again.', body)
            self.assertIn("Michael Abate\nM&M Websites, Union City, GA\nmnmwebsitesforyou.com", body)
            self.assertNotIn("{MAILING_ADDRESS}", body)
            self.assertEqual(m.get_content_type(), "text/plain")
        finally:
            sb.cleanup()


class LiveWithFakeTransport(unittest.TestCase):
    """Exercises the live code path with an injected fake transport. No network."""

    def tearDown(self):
        self.sb.cleanup()

    @mock.patch("smtplib.SMTP", side_effect=forbid_smtp)
    def test_live_marks_queue_and_never_resends(self, _):
        self.sb = Sandbox(n_inboxes=2, live_enabled=True, queue=[item(1), item(2), item(3)])
        t = FakeTransport()
        self.assertEqual(make(self.sb, mode="live", transport=t).run(idle_exit_after=timedelta(hours=12)), 3)
        q = self.sb.queue()
        self.assertTrue(all(x["status"] == "sent" and x["message_id"] for x in q))
        # Re-queue the same business by hand: history must block it.
        q.append(dict(item(1), status="queued"))
        from helpers import _dump
        _dump(q, self.sb.path("sender", "queue-v2.json"))
        t2 = FakeTransport()
        self.assertEqual(make(self.sb, mode="live", transport=t2).run(idle_exit_after=timedelta(hours=1)), 0)
        self.assertEqual(self.sb.queue()[-1]["status"], "skipped")

    def test_hard_refusal_goes_to_suppression(self):
        self.sb = Sandbox(n_inboxes=1, live_enabled=True, queue=[item(1, to="gone@a.com"), item(2)])
        t = FakeTransport(fail={"gone@a.com": smtplib.SMTPRecipientsRefused({"gone@a.com": (550, b"no such user")})})
        make(self.sb, mode="live", transport=t).run(idle_exit_after=timedelta(hours=12))
        self.assertIn("gone@a.com", [r["email"] for r in self.sb.suppression()])
        self.assertEqual(self.sb.queue()[0]["status"], "bounced")
        self.assertEqual(len(t.sent), 1)

    def test_auth_failure_disables_inbox_only(self):
        self.sb = Sandbox(n_inboxes=2, live_enabled=True, queue=[item(i) for i in range(4)])
        t = FakeTransport(fail={"u0@spare0.com": smtplib.SMTPAuthenticationError(535, b"bad")})
        make(self.sb, mode="live", transport=t).run(idle_exit_after=timedelta(hours=12))
        self.assertEqual({a for a, _ in t.sent}, {"u1@spare0.com"})
        self.assertEqual(len(t.sent), 4)


class LeadsCsv(unittest.TestCase):
    def test_update_leads_off_by_default_and_on_when_set(self):
        import json
        from helpers import _rows
        sb = Sandbox(n_inboxes=1, live_enabled=True, queue=[item(1, to="lead@a.com")],
                     leads=[{"business_name": "Test Biz 1", "email": "lead@a.com", "state": "GA", "email_status": "queued"}])
        try:
            make(sb, mode="live", transport=FakeTransport()).run(idle_exit_after=timedelta(hours=1))
            self.assertEqual(_rows(sb.path("leads.csv"))[0]["email_status"], "queued")
            self.assertTrue(S.mark_lead_sent(sb.path("leads.csv"), "LEAD@a.com", "2026-12-14"))
            self.assertEqual(_rows(sb.path("leads.csv"))[0]["email_status"], "sent")
        finally:
            sb.cleanup()


class Enqueue(unittest.TestCase):
    def test_enqueue_filters(self):
        sb = Sandbox(suppression=["no@a.com"])
        try:
            cfg = S.Config(sb.cfg_path)
            good = {k: v for k, v in item(1).items() if k not in ("status", "verify_status")}
            drafts = [good, dict(good), dict(item(2), to="no@a.com"), dict(item(3), to="x@gmial.com"),
                      dict(item(4), to="y@nomx.com")]

            def resolver(d):
                return {"mx": [] if d == "nomx.com" else [(10, "mx." + d)], "has_a": False,
                        "nxdomain": False, "checked": True}
            added, rejected = S.enqueue(cfg, drafts, resolver=resolver, out=lambda *_: None)
            self.assertEqual(added, 1)
            self.assertEqual(len(rejected), 4)
            self.assertEqual(sb.queue()[0]["status"], "queued")
        finally:
            sb.cleanup()



class AllTimeDedupeAndBounces(unittest.TestCase):
    """Send-time enforcement (not only enqueue) plus permanent bounce suppression."""

    def tearDown(self):
        if getattr(self, "sb", None):
            self.sb.cleanup()

    def test_send_log_and_casefold_email_block_at_send_time(self):
        # Already sitting in the queue (as if enqueue had been skipped); the live send log
        # has a prior send to the same address in a different case, from another inbox.
        self.sb = Sandbox(n_inboxes=1, live_enabled=True, queue=[item(1, to="Owner@Biz.com")])
        from helpers import _dump
        logp = self.sb.path("sender", "send-log.csv")
        with open(logp, "w", newline="") as fh:
            import csv
            w = csv.DictWriter(fh, fieldnames=S.LOG_FIELDS)
            w.writeheader()
            w.writerow({k: "" for k in S.LOG_FIELDS})
            w.writerow({"timestamp": "2026-11-02T10:00:00-05:00", "mode": "live",
                        "inbox": "u0@spare0.com", "to": "owner@biz.com", "business": "Some Other Name",
                        "state": "GA", "subject": "old site", "message_id": "<old@x>",
                        "result": "sent", "detail": ""})
        t = FakeTransport()
        n = make(self.sb, mode="live", transport=t).run(idle_exit_after=timedelta(hours=1))
        self.assertEqual((n, t.sent), (0, []))
        self.assertEqual(self.sb.queue()[0]["status"], "skipped")
        self.assertIn("email already contacted", self.sb.queue()[0]["skip_reason"])

    def test_same_phone_blocks_a_different_email_at_send_time(self):
        self.sb = Sandbox(
            n_inboxes=1, live_enabled=True,
            queue=[dict(item(1, to="new@other.com", business="Brand New Co"), phone="214-555-0100", city="Dallas")],
            leads=[{"business_name": "Ace Plumbing LLC", "email": "ace@one.com", "state": "TX",
                    "email_status": "sent", "city": "Dallas", "phone": "(214) 555-0100"}],
        )
        t = FakeTransport()
        n = make(self.sb, mode="live", transport=t).run(idle_exit_after=timedelta(hours=1))
        self.assertEqual((n, t.sent), (0, []))
        self.assertIn("phone already contacted", self.sb.queue()[0]["skip_reason"])

    def test_hard_bounce_is_permanent_and_soft_refusal_is_not(self):
        self.sb = Sandbox(n_inboxes=1, live_enabled=True,
                          queue=[item(1, to="gone@a.com"), item(2, to="ok@a.com")])
        t = FakeTransport(fail={"gone@a.com": smtplib.SMTPRecipientsRefused({"gone@a.com": (550, b"no such user")})})
        make(self.sb, mode="live", transport=t).run(idle_exit_after=timedelta(hours=12))
        q = {x["to"]: x for x in self.sb.queue()}
        self.assertEqual(q["gone@a.com"]["status"], "bounced")
        self.assertEqual(q["ok@a.com"]["status"], "sent")
        emails = [r["email"] for r in self.sb.suppression()]
        self.assertIn("gone@a.com", emails)
        # A 4xx refusal is not a permanent bounce: the item stays queued and is not suppressed.
        sb2 = Sandbox(n_inboxes=1, live_enabled=True, queue=[item(3, to="temp@a.com")])
        try:
            s = make(sb2, mode="live", transport=FakeTransport(
                fail={"temp@a.com": smtplib.SMTPRecipientsRefused({"temp@a.com": (450, b"mailbox busy")})}))
            self.assertFalse(s.send_one(0, s.queue[0], s.cfg.inboxes[0]))
            self.assertEqual(sb2.queue()[0]["status"], "queued")
            self.assertNotIn("temp@a.com", [r["email"] for r in sb2.suppression()])
        finally:
            sb2.cleanup()
        # Re-queue the bounced address: must be blocked, never mailed again.
        from helpers import _dump
        qlist = self.sb.queue()
        qlist.append(dict(item(9, to="gone@a.com", business="Fresh Name"), status="queued"))
        _dump(qlist, self.sb.path("sender", "queue-v2.json"))
        t2 = FakeTransport()
        n = make(self.sb, mode="live", transport=t2).run(idle_exit_after=timedelta(hours=1))
        self.assertEqual(n, 0)
        self.assertTrue(any(x.get("status") == "skipped" and x["to"] == "gone@a.com" for x in self.sb.queue()))


if __name__ == "__main__":
    unittest.main()
