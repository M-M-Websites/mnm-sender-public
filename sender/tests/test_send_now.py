"""One-off send_now override (Michael, 2026-12-01): bypasses ONLY the hours/weekday window.
Plus the optional per-draft "from" inbox pin."""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

from helpers import Sandbox, item, _dump, _load
import mnm_common as C
import send as S

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "deploy"))
import worker as W  # noqa: E402

# Tuesday 2026-12-01 23:30 UTC = 6:30 PM ET (after hours); recipients in GA / TX
NIGHT = datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc)
UNTIL = (NIGHT + timedelta(hours=6)).isoformat()


class FakeTransport:
    def __init__(self):
        self.sent = []

    def send(self, inbox, msg):
        self.sent.append((inbox["address"], msg))


def make(sb, when, transport):
    import random
    return S.Sender(S.Config(sb.cfg_path), mode="live", clock=S.SimClock(when), transport=transport,
                    rng=random.Random(1), out=lambda *_: None)


def sn(n, **kw):
    it = item(n)
    it.update(send_now=True, send_now_until=UNTIL)
    it.update(kw)
    return it


class SendNow(unittest.TestCase):
    def go(self, queue, when=NIGHT, n_inboxes=9, idle=2, **sbkw):
        sb = Sandbox(n_inboxes=n_inboxes, live_enabled=True, start_date="2026-12-01", queue=queue, **sbkw)
        self.addCleanup(sb.cleanup)
        t = FakeTransport()
        n = make(sb, when, t).run(idle_exit_after=timedelta(minutes=idle))
        return sb, t, n

    def test_normal_draft_waits_after_hours(self):
        sb, t, n = self.go([item(1)])
        self.assertEqual(n, 0)
        self.assertEqual(sb.queue()[0]["status"], "queued")

    def test_send_now_goes_after_hours_and_on_weekend(self):
        sb, t, n = self.go([sn(1)])
        self.assertEqual(n, 1)
        self.assertEqual(sb.queue()[0]["status"], "sent")
        sat = datetime(2026, 12, 5, 17, 0, tzinfo=timezone.utc)
        sb, t, n = self.go([sn(1, send_now_until=(sat + timedelta(hours=2)).isoformat())], when=sat)
        self.assertEqual(n, 1)

    def test_expired_or_malformed_override_does_not_bypass(self):
        for bad in ({"send_now_until": (NIGHT - timedelta(minutes=1)).isoformat()},
                    {"send_now_until": "2026-12-02T03:00:00"},          # no timezone
                    {"send_now_until": ""}, {"send_now": "yes"}, {"send_now": False}):
            sb, t, n = self.go([sn(1, **bad)])
            self.assertEqual(n, 0, bad)

    def test_only_flagged_drafts_bypass(self):
        sb, t, n = self.go([item(1), sn(2)])
        self.assertEqual([q["status"] for q in sb.queue()], ["queued", "sent"])

    def test_suppression_dedupe_lint_and_caps_still_apply(self):
        # suppressed
        sb, t, n = self.go([sn(1)], suppression=[item(1)["to"]])
        self.assertEqual((n, sb.queue()[0]["status"]), (0, "skipped"))
        # already contacted (leads.csv history)
        sb, t, n = self.go([sn(1)], leads=[{"business_name": "Test Biz 1", "email": "x@y.com", "state": "GA",
                                             "email_status": "sent"}])
        self.assertEqual((n, sb.queue()[0]["status"]), (0, "skipped"))
        # lint
        bad = sn(1)
        bad["body"] = bad["body"].replace("Want me", "Visit https://evil.example.com. Want me")
        sb, t, n = self.go([bad])
        self.assertEqual((n, sb.queue()[0]["status"]), (0, "skipped"))
        # per-inbox cap: 1 inbox, first-day cap from the ramp config -> the rest wait
        cap = S.Config(Sandbox(n_inboxes=1, start_date='2026-12-01').cfg_path).ramp['start']
        sb, t, n = self.go([sn(i) for i in range(1, cap + 4)], n_inboxes=1, idle=240)
        self.assertEqual(n, cap)

    def test_from_pins_the_inbox_one_each(self):
        sb = Sandbox(n_inboxes=9, live_enabled=True, start_date="2026-12-01")
        self.addCleanup(sb.cleanup)
        addrs = [i["address"] for i in _load(sb.cfg_path)["inboxes"]]
        q = [sn(i, **{"from": addrs[8 - (i - 1)]}) for i in range(1, 10)]   # reversed on purpose
        _dump(q, os.path.join(sb.sender, "queue-v2.json"))
        t = FakeTransport()
        n = make(sb, NIGHT, t).run(idle_exit_after=timedelta(minutes=2))
        self.assertEqual(n, 9)
        got = {m["To"]: a for a, m in t.sent}
        for i in range(1, 10):
            self.assertEqual(got[item(i)["to"]], addrs[8 - (i - 1)])
        self.assertEqual(len(set(a for a, _ in t.sent)), 9)
        self.assertEqual([x["sent_from"] for x in sb.queue()], [addrs[8 - j] for j in range(9)])

    def test_from_waits_for_its_inbox_not_another(self):
        sb = Sandbox(n_inboxes=2, live_enabled=True, start_date="2026-12-01")
        self.addCleanup(sb.cleanup)
        a0 = _load(sb.cfg_path)["inboxes"][0]["address"]
        _dump([sn(1, **{"from": a0}), sn(2, **{"from": a0})], os.path.join(sb.sender, "queue-v2.json"))
        t = FakeTransport()
        make(sb, NIGHT, t).run(idle_exit_after=timedelta(minutes=2))
        self.assertEqual({a for a, _ in t.sent}, {a0})

    def test_unknown_from_is_rejected_at_enqueue_and_blocks_send(self):
        sb = Sandbox(n_inboxes=2, live_enabled=True, start_date="2026-12-01")
        self.addCleanup(sb.cleanup)
        cfg = S.Config(sb.cfg_path)
        d = sn(1, **{"from": "nobody@nowhere.com"})
        self.assertTrue(any("'from'" in p for p in S.content_problems(d, cfg)))
        d2 = sn(2, send_now_until="")
        self.assertTrue(any("send_now" in p for p in S.content_problems(d2, cfg)))
        self.assertFalse(any("send_now" in p or "'from'" in p for p in S.content_problems(sn(3), cfg)))

    def test_worker_opens_the_loop_only_for_active_send_now(self):
        import tempfile
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        qp = os.path.join(d, "queue-v2.json")
        cfg = {"paths": {"queue_json": qp}}
        _dump([item(1)], qp)
        self.assertFalse(W.send_now_pending(cfg, NIGHT))
        _dump([item(1), sn(2)], qp)
        self.assertTrue(W.send_now_pending(cfg, NIGHT))
        self.assertFalse(W.send_now_pending(cfg, NIGHT + timedelta(hours=7)))      # expired
        done = sn(2)
        done["status"] = "sent"
        _dump([done], qp)
        self.assertFalse(W.send_now_pending(cfg, NIGHT))
        self.assertFalse(W.send_now_pending({"paths": {}}, NIGHT))
        # the normal window itself is unchanged
        et = lambda *a: datetime(*a, tzinfo=W.ET)
        self.assertFalse(W.in_send_window(et(2026, 12, 1, 18, 30), {"worker": {"window_et": ["09:00", "17:00"]}}))


if __name__ == "__main__":
    unittest.main()
