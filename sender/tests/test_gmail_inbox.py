"""The business Gmail as the 10th sending inbox (Michael, 2026-12-02).

Covers: per-inbox SMTP/IMAP endpoint overrides, the Gmail inbox in the committed configs, live-mode skip of an
inbox with no credential (inert until its app password exists), auth failures, caps, persona/signature,
check_replies "imap_scope": "ours_only" (the Gmail inbox holds all other business mail), check_logins,
push_env_to_render --only, render.yaml. No network, no email, no real credentials.

Note (2026-12-03): the REAL Gmail inbox now uses "transport": "gmail_api" (OAuth; see test_gmail_api.py). The
GMAIL_INBOX dict below is kept as a synthetic SMTP inbox with per-inbox smtp/imap overrides: the generic override,
credential-skip and ours_only-over-IMAP code it exercises is still valid and still used by SMTP inboxes.
"""
import csv
import io
import json
import os
import random
import re
import smtplib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from email import message_from_bytes, policy
from unittest import mock

from helpers import Sandbox, _dump, _load, item
import check_replies as R
import mnm_common as C
import send as S

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DEPLOY = os.path.join(ROOT, "deploy")
sys.path.insert(0, DEPLOY)

import box_relay as BR      # noqa: E402
import check_logins as CL   # noqa: E402
import push_env_to_render as PE  # noqa: E402
import worker as W          # noqa: E402

GMAIL = "mnmwebsitesforyou@gmail.com"
GMAIL_KEY = "MNM_SMTP_PASSWORD_MNMWEBSITESFORYOU_GMAIL_COM"  # synthetic SMTP-style key (obsolete for the real inbox)
GMAIL_OAUTH_KEYS = ("MNM_GMAIL_CLIENT_ID", "MNM_GMAIL_CLIENT_SECRET", "MNM_GMAIL_REFRESH_TOKEN")
MON_10ET = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)   # Monday 10:00 ET
SECRET = "Fake-App-Pw-not-real"
GMAIL_INBOX = {"address": GMAIL, "from_name": "Michael Abate", "start_date": "2026-12-02", "auth": "app_password",
               "enabled": True, "persona": "michael", "smtp_host": "smtp.gmail.com", "smtp_port": 587,
               "imap_host": "imap.gmail.com", "imap_port": 993, "max_per_day": 10, "imap_scope": "ours_only"}


def gmail_sandbox(n_zoho=2, start_date="2026-12-14", queue=None, gmail_start=None, live_enabled=True):
    """Sandbox with n_zoho Zoho-style inboxes (global endpoints) + the Gmail inbox (own endpoints)."""
    sb = Sandbox(n_inboxes=n_zoho, start_date=start_date, live_enabled=live_enabled, queue=queue)
    cfg = _load(sb.cfg_path)
    cfg["inboxes"].append(dict(GMAIL_INBOX, start_date=gmail_start or start_date))
    _dump(cfg, sb.cfg_path)
    return sb


def sender(sb, mode, transport=None, start=MON_10ET, out=None):
    cfg = S.Config(sb.cfg_path)
    return S.Sender(cfg, mode=mode, clock=S.SimClock(start), transport=transport,
                    rng=random.Random(1), out=out if out is not None else (lambda *_: None))


class FakeSMTP:
    """Stands in for smtplib.SMTP inside SmtpTransport. Records host/port/user; never touches the network."""
    log = []
    bad_user = set()

    def __init__(self, host, port, timeout=0):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, user, pw):
        if user in FakeSMTP.bad_user:
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")
        self.user = user

    def send_message(self, msg):
        FakeSMTP.log.append((self.host, self.port, self.user, msg["To"]))
        return {}


def no_env(*addresses):
    """Make sure no real MNM_SMTP_PASSWORD_* env var for these inboxes leaks into a test."""
    keys = [S.secret_key({"address": a}) for a in addresses]
    return mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in keys}, clear=True)


# --------------------------------------------------------------------------- #
# 1. per-inbox endpoints
# --------------------------------------------------------------------------- #
class Endpoints(unittest.TestCase):
    def setUp(self):
        self.sb = gmail_sandbox(n_zoho=1)
        self.cfg = S.Config(self.sb.cfg_path)

    def tearDown(self):
        self.sb.cleanup()

    def test_inbox_override_else_global(self):
        zoho, gm = self.cfg.inboxes
        self.assertEqual(S.smtp_endpoint(zoho, self.cfg), ("smtppro.zoho.com", 587))
        self.assertEqual(S.imap_endpoint(zoho, self.cfg), ("imappro.zoho.com", 993))
        self.assertEqual(S.smtp_endpoint(gm, self.cfg), ("smtp.gmail.com", 587))
        self.assertEqual(S.imap_endpoint(gm, self.cfg), ("imap.gmail.com", 993))
        self.assertEqual(S.smtp_endpoint({"address": "x@y.com", "smtp_port": "2525"}, self.cfg),
                         ("smtppro.zoho.com", 2525))  # port alone can be overridden too

    @mock.patch("smtplib.SMTP", FakeSMTP)
    def test_smtp_transport_connects_to_each_inbox_endpoint(self):
        FakeSMTP.log, FakeSMTP.bad_user = [], set()
        zoho, gm = self.cfg.inboxes
        secrets = {S.secret_key(zoho): SECRET, GMAIL_KEY: SECRET}
        with no_env(zoho["address"], GMAIL):
            tx = S.SmtpTransport(self.cfg, secrets)
            for ib in (zoho, gm):
                tx.send(ib, S.build_message(item(1), ib, self.cfg, MON_10ET))
        self.assertEqual([(h, p, u) for h, p, u, _ in FakeSMTP.log],
                         [("smtppro.zoho.com", 587, zoho["address"]), ("smtp.gmail.com", 587, GMAIL)])


# --------------------------------------------------------------------------- #
# 2. the Gmail inbox in the committed configs + persona / caps / 'from'
# --------------------------------------------------------------------------- #
class CommittedConfig(unittest.TestCase):
    def check(self, path, zoho_count):
        cfg = _load(path)
        self.assertEqual(cfg["daily_total_cap"], 280)
        gm = [i for i in cfg["inboxes"] if i["address"] == GMAIL]
        self.assertEqual(len(gm), 1)
        gm = gm[0]
        # 2026-12-03: Gmail API (OAuth) instead of SMTP + app password; the smtp_*/imap_*/auth overrides are gone.
        for k, v in (("from_name", "Michael Abate"), ("persona", "michael"), ("transport", "gmail_api"),
                     ("enabled", True), ("max_per_day", 10), ("imap_scope", "ours_only")):
            self.assertEqual(gm[k], v, k)
        self.assertFalse({"auth", "smtp_host", "smtp_port", "imap_host", "imap_port"} & set(gm))
        zoho = [i for i in cfg["inboxes"] if i["address"] != GMAIL]
        self.assertEqual(len(zoho), zoho_count)
        for ib in zoho:  # Zoho inboxes keep using the global endpoints and full ramp
            self.assertFalse({"smtp_host", "smtp_port", "imap_host", "imap_port", "max_per_day", "imap_scope"} & set(ib))
        self.assertEqual((cfg["smtp_host"], cfg["imap_host"]), ("smtppro.zoho.com", "imappro.zoho.com"))
        return gm

    def test_render_config(self):
        gm = self.check(os.path.join(DEPLOY, "config.render.json"), 9)
        self.assertEqual(gm["start_date"], "2026-12-02")
        # was: its secret key is MNM_SMTP_PASSWORD_MNMWEBSITESFORYOU_GMAIL_COM; now its credentials are the 3 OAuth values
        self.assertEqual(S.credential_keys(gm), ["MNM_GMAIL_CLIENT_ID", "MNM_GMAIL_CLIENT_SECRET", "MNM_GMAIL_REFRESH_TOKEN"])

    def test_example_config(self):
        self.check(os.path.join(os.path.dirname(HERE), "config.example.json"), 9)


class PersonaCapsFrom(unittest.TestCase):
    def setUp(self):
        self.sb = gmail_sandbox(n_zoho=9, start_date="2026-10-01", queue=[item(i) for i in range(400)])
        self.cfg = S.Config(self.sb.cfg_path)

    def tearDown(self):
        self.sb.cleanup()

    def test_signature_and_headers_like_any_michael_inbox(self):
        gm = self.cfg.inboxes[-1]
        m = S.build_message(item(1), gm, self.cfg, MON_10ET)
        self.assertEqual(m["From"], "Michael Abate <%s>" % GMAIL)
        self.assertEqual(m["Reply-To"], GMAIL)
        self.assertEqual(m["List-Unsubscribe"], "<mailto:%s?subject=unsubscribe>" % GMAIL)
        self.assertTrue(m["Message-ID"].endswith("@gmail.com>"))
        body = m.get_content()
        self.assertIn("my partner Winston and I", body)
        self.assertIn("Michael Abate\nM&M Websites, Union City, GA\nmnmwebsitesforyou.com", body)
        self.assertEqual(S.L.lint_rendered(body), [])

    def test_gmail_cap_is_10_and_total_is_280(self):
        s = sender(self.sb, "dry-run")
        today = s._today()
        caps = {ib["address"]: s.inbox_cap(ib, today) for ib in self.cfg.inboxes}
        self.assertEqual(caps[GMAIL], 10)
        self.assertEqual({v for a, v in caps.items() if a != GMAIL}, {30})
        n = s.run(idle_exit_after=timedelta(hours=12))
        self.assertEqual(n, 280)  # 9 x 30 + 10 = the new daily_total_cap
        per = {}
        for a, _ in s.transport.sent:
            per[a] = per.get(a, 0) + 1
        self.assertEqual(per[GMAIL], 10)

    def test_ramp_day_one_is_5_like_the_others(self):
        sb = gmail_sandbox(n_zoho=1, start_date="2026-12-14")
        try:
            cfg = S.Config(sb.cfg_path)
            cfg.ramp = {"start": 5, "step": 3, "every_days": 3, "max": 30}
            s = S.Sender(cfg, mode="dry-run", clock=S.SimClock(MON_10ET), out=lambda *_: None)
            self.assertEqual([s.inbox_cap(ib, date(2026, 12, 14)) for ib in cfg.inboxes], [5, 5])
            self.assertEqual(s.inbox_cap(cfg.inboxes[-1], date(2027, 3, 1)), 10)   # never above max_per_day
            self.assertEqual(s.inbox_cap(cfg.inboxes[0], date(2027, 3, 1)), 30)
        finally:
            sb.cleanup()

    def test_from_pin_accepts_gmail_inbox(self):
        it = dict(item(1), **{"from": GMAIL.upper()})
        self.assertNotIn("'from' is not one of our enabled inboxes", S.content_problems(it, self.cfg))
        it = dict(item(1), **{"from": "someone@gmail.com"})
        self.assertIn("'from' is not one of our enabled inboxes", S.content_problems(it, self.cfg))


# --------------------------------------------------------------------------- #
# 3. live safety: no credential -> inbox silently skipped; wrong password -> existing auth path
# --------------------------------------------------------------------------- #
class LiveCredentialSkip(unittest.TestCase):
    def setUp(self):
        FakeSMTP.log, FakeSMTP.bad_user = [], set()
        self.sb = gmail_sandbox(n_zoho=2, queue=[item(i) for i in range(6)])
        self.cfg = S.Config(self.sb.cfg_path)
        self.zoho = [i["address"] for i in self.cfg.inboxes if i["address"] != GMAIL]
        self.zoho_secrets = {S.secret_key({"address": a}): SECRET for a in self.zoho}

    def tearDown(self):
        self.sb.cleanup()

    @mock.patch("smtplib.SMTP", FakeSMTP)
    def test_missing_gmail_credential_is_skipped_silently(self):
        out = []
        with no_env(GMAIL, *self.zoho):
            s = sender(self.sb, "live", transport=S.SmtpTransport(self.cfg, self.zoho_secrets), out=out.append)
            n = s.run(idle_exit_after=timedelta(hours=12))
        self.assertEqual(n, 6)
        self.assertEqual({u for _, _, u, _ in FakeSMTP.log}, set(self.zoho))       # nothing via Gmail
        self.assertEqual(s.disabled, set())                                         # nothing disabled
        self.assertFalse([r for r in self.sb.log() if r["result"] == "error"])      # no error rows
        self.assertFalse([o for o in out if "AUTH" in o or GMAIL in o])
        self.assertTrue(all(q["status"] == "sent" and q["sent_from"] != GMAIL for q in self.sb.queue()))

    @mock.patch("smtplib.SMTP", FakeSMTP)
    def test_gmail_activates_once_env_var_appears(self):
        with no_env(*self.zoho):
            with mock.patch.dict(os.environ, {GMAIL_KEY: SECRET}):
                s = sender(self.sb, "live", transport=S.SmtpTransport(self.cfg, self.zoho_secrets))
                s.run(idle_exit_after=timedelta(hours=12))
        gm = [x for x in FakeSMTP.log if x[2] == GMAIL]
        self.assertGreaterEqual(len(gm), 1)                  # joins the least-used rotation
        self.assertEqual({(h, p) for h, p, _, _ in gm}, {("smtp.gmail.com", 587)})

    @mock.patch("smtplib.SMTP", FakeSMTP)
    def test_wrong_gmail_password_disables_it_for_the_run_only(self):
        FakeSMTP.bad_user = {GMAIL}
        secrets = dict(self.zoho_secrets, **{GMAIL_KEY: "wrong"})
        with no_env(GMAIL, *self.zoho):
            s = sender(self.sb, "live", transport=S.SmtpTransport(self.cfg, secrets))
            n = s.run(idle_exit_after=timedelta(hours=12))
        self.assertIn(GMAIL, s.disabled)
        self.assertEqual(n, 6)
        errs = [r for r in self.sb.log() if r["result"] == "error"]
        self.assertEqual([r["inbox"] for r in errs], [GMAIL])
        self.assertIn("auth problem", errs[0]["detail"])
        self.assertNotIn("wrong", json.dumps(self.sb.log()))

    @mock.patch("smtplib.SMTP", side_effect=AssertionError("dry-run must never open SMTP"))
    def test_dry_run_rotation_includes_gmail_without_credential(self, _):
        with no_env(GMAIL, *self.zoho):
            s = sender(self.sb, "dry-run")
            self.assertEqual(s.run(idle_exit_after=timedelta(hours=12)), 6)
        self.assertEqual({a for a, _ in s.transport.sent}, set(self.zoho) | {GMAIL})

    def test_injected_fake_transport_is_not_filtered(self):
        class Fake:
            def __init__(self):
                self.sent = []

            def send(self, inbox, msg):
                self.sent.append(inbox["address"])
        t = Fake()
        with no_env(GMAIL, *self.zoho):
            sender(self.sb, "live", transport=t).run(idle_exit_after=timedelta(hours=12))
        self.assertIn(GMAIL, t.sent)

    def test_status_shows_missing_credential(self):
        out = []
        with no_env(GMAIL, *self.zoho):
            S.status(self.cfg, out=out.append)
        line = [o for o in out if GMAIL in o][0]
        self.assertIn("creds MISSING", line)
        self.assertNotIn(SECRET, "\n".join(out))


# --------------------------------------------------------------------------- #
# 4. check_replies with "imap_scope": "ours_only"
# --------------------------------------------------------------------------- #
OUR_MID = "<abc123@getmnmwebsites.com>"
OUR_SENT = {"owner@shiny.com", "gone@shop.com", "full@shop.com"}
SENT_BY_MID = {OUR_MID: "owner@shiny.com"}

NEWSLETTER = b"""Message-ID: <n1@stripe.com>
From: Stripe <notifications@stripe.com>
To: mnmwebsitesforyou@gmail.com
Subject: Your receipt - please do not reply, unsubscribe any time

Not interested in these emails? Unsubscribe. Payment of $45.00 received.
"""

CLIENT = b"""Message-ID: <c1@client.com>
From: Happy Client <boss@client.com>
To: mnmwebsitesforyou@gmail.com
Subject: Re: our website

No thanks, the colors are fine. Please stop emailing me about the logo though.
"""

DSN_TMPL = """Message-ID: <%s@mx.google.com>
From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>
To: mnmwebsitesforyou@gmail.com
Subject: Delivery Status Notification (Failure)
MIME-Version: 1.0
Content-Type: multipart/report; report-type=delivery-status; boundary="b1"

--b1
Content-Type: text/plain

Address not found. Your message wasn't delivered to %s.

--b1
Content-Type: message/delivery-status

Reporting-MTA: dns; googlemail.com

Final-Recipient: rfc822; %s
Action: failed
Status: %s

--b1--
"""


def dsn(mid, rcpt, status="5.1.1"):
    return (DSN_TMPL % (mid, rcpt, rcpt, status)).encode()


def reply(mid, frm, body, subject="Re: shiny cars site", threaded=True):
    hdr = "In-Reply-To: %s\nReferences: %s\n" % (OUR_MID, OUR_MID) if threaded else ""
    return ("Message-ID: <%s@mail.com>\nFrom: %s\nTo: %s\nSubject: %s\n%sContent-Type: text/plain\n\n%s\n"
            % (mid, frm, GMAIL, subject, hdr, body)).encode()


class ScopedIMAP:
    """imaplib.IMAP4_SSL stand-in. Only the read-only calls exist: any store/copy/move/expunge/append call
    would raise AttributeError, so a test passing proves nothing is written to the mailbox."""
    store = []
    calls = []

    def __init__(self, host, port):
        ScopedIMAP.calls.append(("connect", host, port))

    def login(self, u, p):
        ScopedIMAP.calls.append(("login", u))

    def select(self, box, readonly=False):
        ScopedIMAP.calls.append(("select", box, readonly))

    def search(self, *a):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.store)))]

    def fetch(self, num, what):
        ScopedIMAP.calls.append(("fetch", int(num), what))
        raw = self.store[int(num) - 1]
        if what == "(BODY.PEEK[HEADER])":
            raw = raw.split(b"\n\n", 1)[0] + b"\n\n"
        return "OK", [(b"1 (BODY[] {n}", raw)]

    def logout(self):
        pass


class OursOnlyScope(unittest.TestCase):
    def setUp(self):
        self.sb = gmail_sandbox(n_zoho=1)
        self.cfg = S.Config(self.sb.cfg_path)
        self.zoho, self.gm = self.cfg.inboxes
        self.supp = self.sb.path("suppression.csv")
        ScopedIMAP.calls = []

    def tearDown(self):
        self.sb.cleanup()

    def run_inbox(self, ib, msgs, seen=None):
        ScopedIMAP.store = msgs
        seen = set() if seen is None else seen
        res = R.check_inbox(ib, "pw", 7, seen, self.cfg, OUR_SENT, SENT_BY_MID, imap_cls=ScopedIMAP)
        return res, seen

    def apply(self, res):
        a = R.apply_results(res, self.supp, "2026-12-14")
        b = R.apply_replied(res, self.supp, "2026-12-14", [i["address"] for i in self.cfg.inboxes])
        return a + b, {r["email"]: r["reason"] for r in self.sb.suppression()}

    def test_gmail_uses_its_own_imap_endpoint_read_only(self):
        self.run_inbox(self.gm, [NEWSLETTER])
        self.assertIn(("connect", "imap.gmail.com", 993), ScopedIMAP.calls)
        self.assertIn(("select", "INBOX", True), ScopedIMAP.calls)
        self.assertTrue(all(c[2].startswith("(BODY.PEEK[") for c in ScopedIMAP.calls if c[0] == "fetch"))

    def test_random_newsletter_and_client_mail_ignored_and_never_downloaded(self):
        res, seen = self.run_inbox(self.gm, [NEWSLETTER, CLIENT])
        self.assertEqual(res, [])                                   # nothing kept, nothing reported
        self.assertEqual({c[2] for c in ScopedIMAP.calls if c[0] == "fetch"}, {"(BODY.PEEK[HEADER])"})
        self.assertEqual(seen, set())                               # unrelated Message-IDs are not stored
        n, rows = self.apply(res)
        self.assertEqual((n, rows), (0, {}))

    def test_dsn_for_our_recipient_is_suppressed(self):
        res, seen = self.run_inbox(self.gm, [dsn("d1", "gone@shop.com")])
        self.assertEqual([(r["kind"], r["email"]) for r in res], [("hard_bounce", "gone@shop.com")])
        self.assertEqual(seen, {"<d1@mx.google.com>"})
        n, rows = self.apply(res)
        self.assertEqual(n, 1)
        self.assertTrue(rows["gone@shop.com"].startswith("bounce"))

    def test_dsn_for_an_address_we_never_mailed_is_ignored(self):
        res, _ = self.run_inbox(self.gm, [dsn("d2", "client-typo@client.com")])
        self.assertEqual([r["kind"] for r in res], ["ignore"])
        n, rows = self.apply(res)
        self.assertEqual((n, rows), (0, {}))

    def test_soft_bounce_for_our_recipient_is_reported_not_suppressed(self):
        res, _ = self.run_inbox(self.gm, [dsn("d3", "full@shop.com", "4.2.2")])
        self.assertEqual([(r["kind"], r["email"]) for r in res], [("soft_bounce", "full@shop.com")])
        n, rows = self.apply(res)
        self.assertEqual((n, rows), (0, {}))

    def test_reply_threaded_to_our_message_id_is_suppressed(self):
        res, _ = self.run_inbox(self.gm, [reply("r1", "Owner Two <owner2@shiny.com>", "Sure, what time works?")])
        self.assertEqual([(r["kind"], r["email"], r["thread_to"]) for r in res],
                         [("interested", "owner2@shiny.com", "owner@shiny.com")])
        n, rows = self.apply(res)
        self.assertEqual(set(rows), {"owner2@shiny.com", "owner@shiny.com"})  # replier + the address we emailed
        self.assertNotIn(GMAIL, rows)

    def test_threaded_opt_out_is_suppressed(self):
        res, _ = self.run_inbox(self.gm, [reply("r2", "owner@shiny.com", "No thanks.")])
        self.assertEqual([r["kind"] for r in res], ["opt_out"])
        _, rows = self.apply(res)
        self.assertEqual(rows["owner@shiny.com"], "opt-out reply")

    def test_unthreaded_reply_is_ignored(self):
        res, _ = self.run_inbox(self.gm, [reply("r3", "owner@shiny.com", "Not interested", threaded=False),
                                          reply("r4", "stranger@else.com", "Yes, call me", threaded=False)])
        self.assertTrue(all(r["kind"] == "ignore" for r in res))
        n, rows = self.apply(res)
        self.assertEqual((n, rows), (0, {}))

    def test_list_unsubscribe_mail_only_from_someone_we_emailed(self):
        res, _ = self.run_inbox(self.gm, [reply("u1", "owner@shiny.com", "", subject="unsubscribe", threaded=False),
                                          reply("u2", "boss@client.com", "", subject="unsubscribe", threaded=False)])
        self.assertEqual([(r["kind"], r["email"]) for r in res if r["kind"] != "ignore"],
                         [("opt_out", "owner@shiny.com")])
        _, rows = self.apply(res)
        self.assertEqual(set(rows), {"owner@shiny.com"})

    def test_zoho_inbox_behaviour_unchanged(self):
        """No imap_scope: full fetch of every message (no header pre-fetch) and the classic classifier."""
        msgs = [CLIENT, dsn("d4", "client-typo@client.com"), reply("r5", "stranger@else.com", "Yes, call me", threaded=False)]
        res, seen = self.run_inbox(self.zoho, msgs)
        self.assertIn(("connect", "imappro.zoho.com", 993), ScopedIMAP.calls)
        self.assertEqual({c[2] for c in ScopedIMAP.calls if c[0] == "fetch"}, {"(BODY.PEEK[])"})
        want = [R.classify(message_from_bytes(m, policy=policy.default), OUR_SENT)["kind"] for m in msgs]
        self.assertEqual([r["kind"] for r in res], want)
        self.assertEqual(want, ["opt_out", "hard_bounce", "interested"])
        self.assertEqual(len(seen), 3)

    def test_main_skips_gmail_without_credential(self):
        buf = io.StringIO()
        with no_env(GMAIL, self.zoho["address"]), \
                mock.patch.object(R, "fetch_inbox", side_effect=AssertionError("no IMAP without a credential")), \
                redirect_stdout(buf):
            R.main(["--config", self.sb.cfg_path, "--dry-run"])
        self.assertIn("skip %s: no credential" % GMAIL, buf.getvalue())


# --------------------------------------------------------------------------- #
# 5. deploy: check_logins endpoints, push_env --only, render.yaml, worker cred count, box capacity
# --------------------------------------------------------------------------- #
class LoginEndpoints(unittest.TestCase):
    def test_each_inbox_checked_on_its_own_servers(self):
        FakeSMTP.bad_user = set()
        seen = []

        class Smtp(FakeSMTP):
            def __init__(self, host, port, timeout=0):
                seen.append(("smtp", host, port))

        class Imap:
            def __init__(self, host, port, timeout=0):
                seen.append(("imap", host, port))

            def login(self, u, p):
                pass

            def logout(self):
                pass
        cfg = {"smtp_host": "smtppro.zoho.com", "smtp_port": 587, "imap_host": "imappro.zoho.com", "imap_port": 993,
               "inboxes": [{"address": "a@x.com"}, dict(GMAIL_INBOX)]}
        out = []
        with no_env("a@x.com", GMAIL):
            ok = CL.run(cfg, {"MNM_SMTP_PASSWORD_A_X_COM": SECRET, GMAIL_KEY: SECRET}, smtp_cls=Smtp, imap_cls=Imap,
                        out=out.append, pause=0)
        self.assertTrue(ok)
        self.assertEqual(seen, [("smtp", "smtppro.zoho.com", 587), ("imap", "imappro.zoho.com", 993),
                                ("smtp", "smtp.gmail.com", 587), ("imap", "imap.gmail.com", 993)])
        self.assertNotIn(SECRET, "\n".join(out))

    def test_gmail_without_credential_reported_not_crashing(self):
        out = []
        with no_env(GMAIL):
            ok = CL.run({"inboxes": [dict(GMAIL_INBOX)]}, {}, smtp_cls=FakeSMTP, out=out.append, pause=0)
        self.assertFalse(ok)
        self.assertIn("no credential", out[0])


class PushEnvOnly(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="mnm-pe-")
        self.sec = os.path.join(self.d, "secrets.env")
        with open(self.sec, "w") as fh:
            fh.write("MNM_SMTP_PASSWORD_A_X_COM=%s\n%s=%s\n" % (SECRET, GMAIL_KEY, SECRET))
            # 2026-12-03: the Gmail inbox's real keys are now the three MNM_GMAIL_* OAuth values
            fh.write("".join("%s=%s\n" % (k, SECRET) for k in GMAIL_OAUTH_KEYS))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.d, ignore_errors=True)

    def test_expected_keys_come_from_config(self):
        want = PE.expected_keys(_load(os.path.join(DEPLOY, "config.render.json")))
        # was: 10 keys incl. MNM_SMTP_PASSWORD_MNMWEBSITESFORYOU_GMAIL_COM; now 9 SMTP passwords + 3 Gmail OAuth values
        self.assertEqual(len(want), 12)
        self.assertNotIn(GMAIL_KEY, want)
        self.assertTrue(set(GMAIL_OAUTH_KEYS) <= set(want))
        self.assertEqual(len([k for k in want if k.startswith("MNM_SMTP_PASSWORD_")]), 9)
        self.assertEqual(PE.expected_keys({"inboxes": [{"address": "a@x.com"}, {"address": "b@x.com", "enabled": False}]}),
                         ["MNM_SMTP_PASSWORD_A_X_COM"])

    def test_only_pushes_just_that_key(self):
        calls, out = [], []

        class Resp:
            status = 200

            def read(self):
                return SECRET.encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(req, timeout=0):
            calls.append((req.get_method(), req.full_url))
            return Resp()
        pw = PE.select_keys(PE.read_pw_vars(self.sec), [GMAIL_KEY])
        self.assertEqual(list(pw), [GMAIL_KEY])
        self.assertTrue(PE.push("srv-abc", "k", pw, deploy=True, opener=opener, out=out.append, pause=0))
        self.assertEqual(calls, [("PUT", "https://api.render.com/v1/services/srv-abc/env-vars/" + GMAIL_KEY),
                                 ("POST", "https://api.render.com/v1/services/srv-abc/deploys")])
        self.assertNotIn(SECRET, "\n".join(out))

    def test_only_missing_key_pushes_nothing(self):
        with self.assertRaises(SystemExit) as cm:
            PE.select_keys({"MNM_SMTP_PASSWORD_A_X_COM": SECRET}, [GMAIL_KEY])
        self.assertNotIn(SECRET, str(cm.exception))
        with self.assertRaises(SystemExit):
            PE.select_keys({"OTHER": "x"}, ["OTHER"])

    def test_dry_run_main_lists_names_and_warns_from_config(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            PE.main(["--service-id", "srv-abc", "--secrets", self.sec, "--dry-run",
                     "--config", os.path.join(DEPLOY, "config.render.json")])
        text = buf.getvalue()
        self.assertIn("warning: expected 12", text)  # was 10 (9 Zoho + Gmail SMTP); now 9 Zoho + 3 Gmail OAuth values
        self.assertIn("would set %s (value hidden)" % GMAIL_KEY, text)
        for k in GMAIL_OAUTH_KEYS:
            self.assertIn("would set %s (value hidden)" % k, text)
        self.assertNotIn(SECRET, text)
        buf = io.StringIO()
        with redirect_stdout(buf):
            PE.main(["--service-id", "srv-abc", "--secrets", self.sec, "--dry-run", "--only", GMAIL_KEY])
        self.assertEqual(buf.getvalue().strip(), "would set %s (value hidden)" % GMAIL_KEY)
        buf = io.StringIO()
        with redirect_stdout(buf):
            PE.main(["--service-id", "srv-abc", "--secrets", self.sec, "--dry-run"]
                    + [x for k in GMAIL_OAUTH_KEYS for x in ("--only", k)])
        self.assertEqual(buf.getvalue().strip().splitlines(), ["would set %s (value hidden)" % k for k in sorted(GMAIL_OAUTH_KEYS)])
        self.assertNotIn(SECRET, buf.getvalue())


class DeployMisc(unittest.TestCase):
    def test_render_yaml_declares_gmail_key_without_value(self):
        # /workspace/mnm-outreach keeps it at deploy/render.yaml; the git mirrors keep it at the repo root.
        paths = [os.path.join(DEPLOY, "render.yaml"), os.path.join(os.path.dirname(DEPLOY), "render.yaml")]
        found = [p for p in paths if os.path.exists(p)]
        self.assertTrue(found, "render.yaml not found in %s" % paths)
        with open(found[0]) as fh:
            y = fh.read()
        # 2026-12-03: the Gmail SMTP password key is obsolete (Gmail API now); the 3 OAuth values replace it.
        self.assertNotIn(GMAIL_KEY, y)
        for k in GMAIL_OAUTH_KEYS:
            self.assertIsNone(re.search(r"- key: %s\n\s+value:" % k, y))
            self.assertRegex(y, r"- key: %s\n\s+sync: false\n" % k)
        self.assertEqual(len(re.findall(r"- key: MNM_SMTP_PASSWORD_\w+\n\s+sync: false", y)), 9)
        self.assertEqual(len(re.findall(r"- key: MNM_GMAIL_\w+\n\s+sync: false", y)), 3)

    def test_worker_counts_gmail_credential(self):
        cfg = {"inboxes": [{"address": "a@x.com"}, dict(GMAIL_INBOX)]}
        with no_env("a@x.com", GMAIL):
            self.assertEqual(W.count_creds(cfg), 0)
            with mock.patch.dict(os.environ, {GMAIL_KEY: SECRET}):
                self.assertEqual(W.count_creds(cfg), 1)

    def test_box_capacity_includes_gmail_at_its_own_cap(self):
        root = tempfile.mkdtemp(prefix="mnm-cap-")
        try:
            with open(os.path.join(root, "queue.json"), "w") as fh:
                json.dump([], fh)
            box = BR.Box(root, relay=None, out=lambda s: None)
            cfg = os.path.join(DEPLOY, "config.render.json")
            late = box.capacity(date(2027, 3, 1), cfg)        # everyone fully ramped
            self.assertEqual(late["inbox_caps"], [10, 30])
            self.assertEqual(late["total_cap"], 280)
            first = box.capacity(date(2026, 12, 2), cfg)      # Gmail's first day: 5, like any new inbox
            self.assertEqual(first["total_cap"], 9 * 5 + 5)
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
