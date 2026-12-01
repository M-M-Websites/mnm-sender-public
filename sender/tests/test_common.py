import unittest
from datetime import date, datetime, timezone

from helpers import Sandbox, item  # noqa: F401
import mnm_common as C


def utc(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


class BusinessHours(unittest.TestCase):
    def test_weekday_ga(self):
        # Mon 2026-12-14 15:00 UTC = 10:00 ET
        self.assertTrue(C.in_business_hours(utc(2026, 12, 14, 15), "GA"))
        # 13:30 UTC = 8:30 ET -> too early
        self.assertFalse(C.in_business_hours(utc(2026, 12, 14, 13, 30), "GA"))

    def test_weekend(self):
        self.assertFalse(C.in_business_hours(utc(2026, 12, 12, 16), "GA"))  # Saturday

    def test_split_state_needs_both_zones(self):
        # 14:30 UTC = 9:30 ET but 8:30 CT -> TN not yet (Memphis is CT)
        self.assertFalse(C.in_business_hours(utc(2026, 12, 14, 14, 30), "TN"))
        self.assertTrue(C.in_business_hours(utc(2026, 12, 14, 15, 30), "TN"))
        # 21:15 UTC = 16:15 ET / 15:15 CT -> both ok; 21:45 = 16:45 ET -> closed
        self.assertTrue(C.in_business_hours(utc(2026, 12, 14, 21, 15), "TN"))
        self.assertFalse(C.in_business_hours(utc(2026, 12, 14, 21, 45), "TN"))

    def test_arizona_and_california(self):
        # 17:00 UTC = 10:00 Phoenix, 9:00 LA
        self.assertTrue(C.in_business_hours(utc(2026, 12, 14, 17), "AZ"))
        self.assertTrue(C.in_business_hours(utc(2026, 12, 14, 17), "CA"))
        self.assertFalse(C.in_business_hours(utc(2026, 12, 14, 16, 30), "CA"))

    def test_unknown_state_never_sends(self):
        self.assertFalse(C.in_business_hours(utc(2026, 12, 14, 17), ""))
        self.assertFalse(C.in_business_hours(utc(2026, 12, 14, 17), "ZZ"))

    def test_skip_dates(self):
        self.assertFalse(C.in_business_hours(utc(2026, 11, 26, 16), "GA", skip_dates=["2026-11-26"]))


class Ramp(unittest.TestCase):
    R = {"start": 10, "step": 3, "every_days": 3, "max": 30}

    def test_schedule(self):
        start = date(2026, 12, 14)  # Monday
        self.assertEqual(C.ramp_cap(start, start, self.R), 10)
        self.assertEqual(C.ramp_cap(start, date(2026, 12, 16), self.R), 10)
        self.assertEqual(C.ramp_cap(start, date(2026, 12, 17), self.R), 13)  # 3 business days in
        self.assertEqual(C.ramp_cap(start, date(2026, 12, 21), self.R), 13)  # 5 business days
        self.assertEqual(C.ramp_cap(start, date(2026, 12, 22), self.R), 16)  # weekend not counted
        self.assertEqual(C.ramp_cap(start, date(2027, 2, 1), self.R), 30)    # capped

    def test_never_exceeds_max(self):
        start = date(2026, 1, 1)
        for d in range(1, 400, 7):
            self.assertLessEqual(C.ramp_cap(start, date.fromordinal(start.toordinal() + d), self.R), 30)


class HistoryAndSuppression(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(
            leads=[{"business_name": "Perfection Maid Services, LLC", "email": "a@x.com", "state": "GA", "email_status": "sent"},
                   {"business_name": "Queued Only", "email": "q@x.com", "state": "GA", "email_status": "queued"}],
            legacy=[{"to": "old@y.com", "business": "Old Co", "status": "sent"}],
            suppression=["bad@z.com", "@blocked.com"])

    def tearDown(self):
        self.sb.cleanup()

    def test_history(self):
        h = C.History(self.sb.path("leads.csv"), self.sb.path("queue.json"), self.sb.path("sender", "send-log.csv"))
        self.assertTrue(h.contacted("A@X.com", "whatever"))
        self.assertTrue(h.contacted("new@n.com", "Perfection Maid Services"))  # LLC/comma normalised
        self.assertTrue(h.contacted("old@y.com", ""))
        self.assertIsNone(h.contacted("q@x.com", "Queued Only"))

    def test_suppression(self):
        s = C.load_suppression(self.sb.path("suppression.csv"))
        self.assertTrue(C.is_suppressed("BAD@z.com", s))
        self.assertTrue(C.is_suppressed("anyone@blocked.com", s))
        self.assertFalse(C.is_suppressed("ok@z.com", s))

    def test_add_suppression_dedupes(self):
        p = self.sb.path("suppression.csv")
        self.assertTrue(C.add_suppression(p, "New@Q.com", "opt-out reply", "2026-12-14"))
        self.assertFalse(C.add_suppression(p, "new@q.com", "opt-out reply", "2026-12-14"))
        self.assertEqual(len(self.sb.suppression()), 3)

    def test_email_case_and_whitespace(self):
        self.assertEqual(C.norm_email("  A@X.COM  "), "a@x.com")
        h = C.History(self.sb.path("leads.csv"), self.sb.path("queue.json"), self.sb.path("sender", "send-log.csv"))
        self.assertEqual(h.contacted("  A@X.COM  ", "other biz"), "email already contacted")

    def test_phone_and_business_city(self):
        sb = Sandbox(leads=[
            {"business_name": "Ace Plumbing LLC", "email": "ace@one.com", "state": "TX",
             "email_status": "sent", "city": "Dallas", "phone": "(214) 555-0100"},
            {"business_name": "Queued Only", "email": "q@x.com", "state": "GA", "email_status": "queued",
             "city": "Atlanta", "phone": "4045550199"},
        ])
        try:
            h = C.History(sb.path("leads.csv"), sb.path("queue.json"), sb.path("sender", "send-log.csv"))
            self.assertEqual(h.contacted("new@z.com", "Other Co", phone="1-214-555-0100"),
                             "phone already contacted")
            self.assertEqual(h.contacted("new@z.com", "Ace Plumbing", city="Dallas"),
                             "business already contacted")
            # queued-only phone/business must not block
            self.assertIsNone(h.contacted("fresh@z.com", "Queued Only", city="Atlanta", phone="4045550199"))
            # same name in a different city is still blocked by business name (safer)
            self.assertEqual(h.contacted("new@z.com", "Ace Plumbing", city="Houston"),
                             "business already contacted")
        finally:
            sb.cleanup()

    def test_norm_phone(self):
        self.assertEqual(C.norm_phone("(214) 555-0100"), "2145550100")
        self.assertEqual(C.norm_phone("1-214-555-0100"), "2145550100")
        self.assertEqual(C.norm_phone("555-01"), "")

    def test_bounced_lead_email_is_blocked_but_not_the_business(self):
        sb = Sandbox(leads=[{"business_name": "Gone Shop", "email": "gone@shop.com", "state": "GA",
                             "email_status": "bounced", "city": "Atlanta", "phone": "4045550111"}])
        try:
            h = C.History(sb.path("leads.csv"), sb.path("queue.json"), sb.path("sender", "send-log.csv"))
            self.assertEqual(h.contacted("gone@shop.com", "Other"), "email already contacted")
            self.assertIsNone(h.contacted("new@shop.com", "Gone Shop", city="Atlanta", phone="4045550111"))
        finally:
            sb.cleanup()


if __name__ == "__main__":
    unittest.main()
