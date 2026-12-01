import unittest
from email import message_from_string, policy

from helpers import Sandbox
import check_replies as R
import mnm_common as C


def msg(raw):
    return message_from_string(raw.lstrip(), policy=policy.default)


DSN = """
From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>
To: michael@spare1.com
Subject: Delivery Status Notification (Failure)
MIME-Version: 1.0
Content-Type: multipart/report; report-type=delivery-status; boundary="b1"

--b1
Content-Type: text/plain

Address not found. Your message wasn't delivered to gone@shop.com.

--b1
Content-Type: message/delivery-status

Reporting-MTA: dns; googlemail.com

Final-Recipient: rfc822; gone@shop.com
Action: failed
Status: 5.1.1

--b1--
"""

SOFT = DSN.replace("5.1.1", "4.2.2").replace("Address not found.", "Mailbox full.").replace(
    "wasn't delivered", "is delayed")

GMAIL_STYLE = """
From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>
Subject: Delivery Status Notification (Failure)
Content-Type: text/plain

Address not found
Your message wasn't delivered to stephen@bounced-example.test because the address couldn't be found.
"""


def reply(body, subject="Re: Website idea for Shiny Cars", frm="Owner <owner@shiny.com>", extra=""):
    return msg("From: %s\nTo: michael@spare1.com\nSubject: %s\n%sContent-Type: text/plain\n\n%s\n" % (frm, subject, extra, body))


QUOTE = "\n\nOn Mon, Dec 14, 2026 at 10:02 AM Michael <michael@spare1.com> wrote:\n> Not interested? Reply unsubscribe\n"


class Classify(unittest.TestCase):
    def test_hard_bounce(self):
        r = R.classify(msg(DSN))
        self.assertEqual((r["kind"], r["email"]), ("hard_bounce", "gone@shop.com"))

    def test_soft_bounce(self):
        self.assertEqual(R.classify(msg(SOFT))["kind"], "soft_bounce")

    def test_gmail_style_bounce_matches_sent_list(self):
        r = R.classify(msg(GMAIL_STYLE), our_sent={"stephen@bounced-example.test"})
        self.assertEqual((r["kind"], r["email"]), ("hard_bounce", "stephen@bounced-example.test"))

    def test_list_unsubscribe_mail(self):
        self.assertEqual(R.classify(reply("", subject="unsubscribe"))["kind"], "opt_out")

    def test_opt_out_phrases(self):
        for b in ["Please remove me from your list", "Not interested, thanks", "stop emailing me", "No thanks"]:
            self.assertEqual(R.classify(reply(b + QUOTE))["kind"], "opt_out", b)

    def test_interested(self):
        for b in ["Yes I'd like to see it", "Sure, what time works?", "Sounds good, call me at 555-1234",
                  "How much would it cost?"]:
            self.assertEqual(R.classify(reply(b + QUOTE))["kind"], "interested", b)

    def test_quoted_footer_does_not_count_as_opt_out(self):
        r = R.classify(reply("Who built this site for us?" + QUOTE))
        self.assertEqual(r["kind"], "reply")

    def test_auto_reply(self):
        r = R.classify(reply("I'm away", subject="Automatic reply: Website idea", extra="Auto-Submitted: auto-replied\n"))
        self.assertEqual(r["kind"], "auto_reply")


class Apply(unittest.TestCase):
    def test_writes_bounces_and_optouts_only(self):
        sb = Sandbox(suppression=["already@x.com"])
        try:
            p = sb.path("suppression.csv")
            res = [{"kind": "hard_bounce", "email": "gone@shop.com", "detail": "DSN 5.1.1"},
                   {"kind": "soft_bounce", "email": "full@shop.com", "detail": "DSN 4.2.2"},
                   {"kind": "opt_out", "email": "owner@shiny.com", "detail": "remove me"},
                   {"kind": "opt_out", "email": "already@x.com", "detail": "again"},
                   {"kind": "interested", "email": "yes@shop.com", "detail": "yes"}]
            self.assertEqual(R.apply_results(res, p, "2026-12-14", dry_run=True), 3)
            self.assertEqual(len(sb.suppression()), 1)            # dry run wrote nothing
            self.assertEqual(R.apply_results(res, p, "2026-12-14"), 2)
            rows = {r["email"]: r["reason"] for r in sb.suppression()}
            self.assertEqual(set(rows), {"already@x.com", "gone@shop.com", "owner@shiny.com"})
            self.assertTrue(rows["gone@shop.com"].startswith("bounce"))
            self.assertTrue(C.is_suppressed("GONE@shop.com", C.load_suppression(p)))
            self.assertFalse(C.is_suppressed("full@shop.com", C.load_suppression(p)))  # soft bounce stays off the list
            self.assertEqual(R.apply_results(res, p, "2026-12-14"), 0)  # idempotent, stays on the list
        finally:
            sb.cleanup()


class FakeIMAP:
    """Stands in for imaplib.IMAP4_SSL; records that the mailbox was opened read-only."""
    store = []
    calls = []

    def __init__(self, host, port):
        FakeIMAP.calls.append(("connect", host, port))

    def login(self, u, p):
        FakeIMAP.calls.append(("login", u))

    def select(self, box, readonly=False):
        FakeIMAP.calls.append(("select", box, readonly))

    def search(self, *a):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.store)))]

    def fetch(self, num, what):
        FakeIMAP.calls.append(("fetch", what))
        return "OK", [(b"1 (BODY[] {n}", self.store[int(num) - 1])]

    def logout(self):
        pass


class Imap(unittest.TestCase):
    def test_fetch_readonly_peek_and_seen(self):
        FakeIMAP.store = [("Message-ID: <a@x>\n" + DSN.lstrip()).encode(),
                          b"Message-ID: <b@x>\nFrom: o@s.com\nSubject: Re: hi\n\nyes please\n"]
        FakeIMAP.calls = []
        got = R.fetch_inbox({"address": "m@spare1.com"}, "pw", 7, seen={"<b@x>"}, imap_cls=FakeIMAP)
        self.assertEqual([m for m, _ in got], ["<a@x>"])
        self.assertIn(("select", "INBOX", True), FakeIMAP.calls)
        self.assertTrue(all(c[1] == "(BODY.PEEK[])" for c in FakeIMAP.calls if c[0] == "fetch"))

    def test_imap_host_and_port_are_passed_through(self):
        seen_args = []

        class RecIMAP(FakeIMAP):
            def __init__(self, host, port):
                seen_args.append((host, port))
                super().__init__(host, port)

        FakeIMAP.store = []
        FakeIMAP.calls = []
        R.fetch_inbox({"address": "m@spare1.com"}, "pw", 7, seen=set(), imap_host="imappro.zoho.com",
                      imap_port=993, imap_cls=RecIMAP)
        self.assertEqual(seen_args, [("imappro.zoho.com", 993)])

    def test_config_imap_and_smtp_hosts(self):
        import json, os, tempfile
        import send as S
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config.json")
            with open(path, "w") as fh:
                json.dump({"smtp_host": "smtppro.zoho.com", "smtp_port": 587,
                           "imap_host": "imappro.zoho.com", "imap_port": 993, "inboxes": []}, fh)
            cfg = S.Config(path)
            self.assertEqual((cfg.smtp_host, cfg.smtp_port, cfg.imap_host, cfg.imap_port),
                             ("smtppro.zoho.com", 587, "imappro.zoho.com", 993))
            with open(path, "w") as fh:
                json.dump({"inboxes": []}, fh)
            cfg = S.Config(path)  # defaults stay Gmail so older configs keep working
            self.assertEqual((cfg.imap_host, cfg.imap_port), ("imap.gmail.com", 993))



class ClassifierHardening(unittest.TestCase):
    def test_service_senders_are_never_opt_outs(self):
        m = msg("""
From: Zoho Accounts <noreply@zohoaccounts.com>
To: michael@spare1.com
Subject: New sign-in to your Zoho account

If this wasn't you, report spam or unsubscribe from alerts.
""")
        self.assertEqual(R.classify(m)["kind"], "ignore")

    def test_lead_with_support_address_still_counts(self):
        m = msg("""
From: Shop Support <support@shop.com>
To: michael@spare1.com
Subject: Re: Website

Not interested, thanks.
""")
        self.assertEqual(R.classify(m)["kind"], "opt_out")

    def test_bounce_with_inline_status_code_is_hard(self):
        m = msg("""
From: Mail Delivery System <mailer-daemon@mx.zoho.com>
To: michael@spare1.com
Subject: Undelivered Mail Returned to Sender

This message was created automatically by mail delivery software.
A message that you sent could not be delivered to one or more of its recipients.
gone@shop.com, ERROR CODE :550 - 5.1.1 Mailbox does not exist
""")
        r = R.classify(m, {"gone@shop.com"})
        self.assertEqual((r["kind"], r["email"]), ("hard_bounce", "gone@shop.com"))
        self.assertIn("5.1.1", r["detail"])

    def test_unknown_bounce_detail_hides_addresses(self):
        m = msg("""
From: postmaster@mx.example.net
To: michael@spare1.com
Subject: Delivery has failed

We will retry later for gone@shop.com.
""")
        r = R.classify(m, {"gone@shop.com"})
        self.assertEqual(r["kind"], "soft_bounce")
        self.assertNotIn("gone@shop.com", r["detail"])

if __name__ == "__main__":
    unittest.main()
