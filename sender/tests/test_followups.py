"""Follow-ups were removed (2026-12-01): one cold email per person, never a second."""
import json
import random
import unittest
from datetime import datetime, timedelta, timezone

from helpers import Sandbox, item, _dump, _load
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
    return S.Sender(S.Config(sb.cfg_path), mode=mode, clock=S.SimClock(start), transport=transport,
                    rng=random.Random(1), out=lambda *_: None)


def days(n):
    return MON + timedelta(days=n)


class NoFollowups(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(n_inboxes=2, live_enabled=True, queue=[sent_item(1)])

    def tearDown(self):
        self.sb.cleanup()

    def run_at(self, when, **kw):
        t = FakeTransport()
        n = make(self.sb, when, transport=t).run(idle_exit_after=timedelta(hours=1), **kw)
        return n, t

    def test_never_sends_a_followup_on_day_3_7_or_later(self):
        for d in (0, 1, 2, 3, 4, 7, 9, 20):
            n, t = self.run_at(days(d))
            self.assertEqual((n, t.sent), (0, []), "unexpected send on day %d" % d)
        q = self.sb.queue()[0]
        self.assertFalse(q.get("followups"))
        self.assertTrue(q.get("followups_stopped", "").startswith("one-time emails only"))

    def test_cancels_leftover_pending_threads_and_ignores_old_config_flag(self):
        # A leftover enabled flag in a stale config must not bring follow-ups back.
        cfg = _load(self.sb.cfg_path)
        cfg["followups"] = {"enabled": True, "steps": [{"after_business_days": 3}, {"after_business_days": 7}]}
        _dump(cfg, self.sb.cfg_path)
        n, t = self.run_at(days(3))
        self.assertEqual((n, t.sent), (0, []))
        self.assertTrue(self.sb.queue()[0]["followups_stopped"].startswith("one-time emails only"))

    def test_caps_go_entirely_to_new_leads(self):
        # A sent thread that would have been "due" for a follow-up must not consume the inbox cap.
        q = [sent_item(1), item(2)]
        sb = Sandbox(n_inboxes=1, live_enabled=True, queue=q)
        try:
            t = FakeTransport()
            n = make(sb, days(3), transport=t).run(idle_exit_after=timedelta(hours=1))
            self.assertEqual(n, 1)
            self.assertEqual(t.sent[0][1]["To"], item(2)["to"])
            self.assertEqual(t.sent[0][1]["Subject"], "test biz site")
            self.assertIsNone(t.sent[0][1].get("In-Reply-To"))
        finally:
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
