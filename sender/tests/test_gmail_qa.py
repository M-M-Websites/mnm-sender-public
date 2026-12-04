"""Adversarial QA for the Gmail API inbox (2026-12-03): the committed production config end to end, worker/status/
check_logins output, the reply checker's read-only Gmail API use, and secret-leak paths with hostile responses.
No network (fake opener; smtplib.SMTP replaced), no email, no real credentials, temp files only."""
import csv
import io
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from unittest import mock

from helpers import _dump, _load, item
import check_replies as R
import gmail_api as G
import send as S
import test_gmail_api as T

HERE = os.path.dirname(os.path.abspath(__file__))
DEPLOY = os.path.join(os.path.dirname(os.path.dirname(HERE)), "deploy")
sys.path.insert(0, DEPLOY)
import check_logins as CL  # noqa: E402
import gmail_oauth_setup as OS  # noqa: E402
import worker as W  # noqa: E402

GMAIL = T.GMAIL
SECRETS = T.SECRETS + (T.CLIENT_ID,)
ZOHO = ["michael@getmnmwebsites.com", "winston@getmnmwebsites.com", "team@getmnmwebsites.com",
        "michael@trymnmwebsites.com", "winston@trymnmwebsites.com", "team@trymnmwebsites.com",
        "michael@mnmwebsiteshq.com", "winston@mnmwebsiteshq.com", "team@mnmwebsiteshq.com"]


def et10(y, m, d):
    """10:00 America/New_York (EST in Dec-Feb) as UTC."""
    return datetime(y, m, d, 15, 0, tzinfo=timezone.utc)


def resolver(domain):
    return {"mx": [(10, "mx." + domain)], "has_a": False, "nxdomain": False, "checked": True}


def draft(i, **kw):
    d = {k: v for k, v in item(i, **kw).items() if k not in ("status", "verify_status")}
    return d


class Leak(unittest.TestCase):
    def assertClean(self, text, secrets=SECRETS, window=10):
        """No secret, and no 10-char slice of any secret, appears in text."""
        for s in secrets:
            for i in range(0, max(1, len(s) - window + 1)):
                self.assertNotIn(s[i:i + window], text, "secret fragment leaked")
        self.assertNotIn("Bearer ", text)


# --------------------------------------------------------------------------- #
# 2. production path with the committed deploy/config.render.json
# --------------------------------------------------------------------------- #
class ProdConfig(Leak):
    def setUp(self):
        T.FakeSMTP.log = []
        self.d = tempfile.mkdtemp(prefix="mnm-prod-")
        cfg = _load(os.path.join(DEPLOY, "config.render.json"))
        self.committed = json.loads(json.dumps(cfg))
        cfg["paths"] = {k: os.path.join(self.d, os.path.basename(v)) for k, v in cfg["paths"].items()}
        self.cfg_path = os.path.join(self.d, "config.json")
        _dump(cfg, self.cfg_path)
        with open(os.path.join(self.d, "leads.csv"), "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["business_name", "email", "state", "email_status", "city", "phone"])
            w.writerow(["Already Sent Co", "sent@prior.com", "GA", "sent", "Atlanta", "(404) 555-0100"])
        _dump([], os.path.join(self.d, "queue.json"))
        _dump([], os.path.join(self.d, "queue-v2.json"))
        with open(os.path.join(self.d, "suppression.csv"), "w") as fh:
            fh.write("email,reason,date\nblocked@supp.com,opt-out reply,2026-12-01\n")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def config(self):
        return S.Config(self.cfg_path)

    def queue(self):
        return _load(os.path.join(self.d, "queue-v2.json"))

    def log_rows(self):
        p = os.path.join(self.d, "send-log.csv")
        return T.csv_rows(p) if os.path.exists(p) else []

    def enqueue(self, drafts):
        return S.enqueue(self.config(), drafts, resolver=resolver, out=lambda *_: None)

    def run_live(self, when, fake, env, out=None):
        cfg = self.config()
        zoho = {S.secret_key(i): "zoho-fake-pw" for i in cfg.inboxes if S.transport_name(i) == "smtp"}
        with env(), mock.patch("smtplib.SMTP", T.FakeSMTP), \
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("real network")):
            s = S.Sender(cfg, mode="live", clock=S.SimClock(when), transport=S.TransportRouter(cfg, zoho, opener=fake),
                         rng=random.Random(7), out=out.append if out is not None else (lambda *_: None))
            n = s.run(idle_exit_after=timedelta(hours=12))
        return s, n

    def test_committed_config_shape(self):
        cfg = self.config()
        self.assertTrue(cfg.live_enabled)
        self.assertEqual(cfg.daily_total_cap, 280)
        self.assertEqual([i["address"] for i in cfg.inboxes], ZOHO + [GMAIL])
        gm = cfg.inboxes[-1]
        self.assertEqual((S.transport_name(gm), gm["max_per_day"], gm["imap_scope"], gm["persona"], gm["start_date"]),
                         ("gmail_api", 10, "ours_only", "michael", "2026-12-02"))
        self.assertTrue(all(S.transport_name(i) == "smtp" for i in cfg.inboxes[:9]))
        self.assertEqual(self.committed["ramp"], {"start": 5, "step": 3, "every_days": 3, "max": 30})

    def test_no_gmail_credentials_zoho_only_zero_http(self):
        added, rejected = self.enqueue([draft(i) for i in range(60)])
        self.assertEqual((added, rejected), (60, []))
        fake, out = T.FakeGoogle(), []
        s, n = self.run_live(et10(2026, 12, 2), fake, T.clean_env, out)
        self.assertEqual(n, 45)                                     # 9 Zoho x 5 on their 2nd day; Gmail skipped
        self.assertEqual(fake.calls, [])
        self.assertEqual({u for _, u, _ in T.FakeSMTP.log}, set(ZOHO))
        self.assertEqual(s.disabled, set())
        self.assertFalse([r for r in self.log_rows() if r["result"] == "error"])
        self.assertFalse([o for o in out if "AUTH" in o or GMAIL in o])
        self.assertFalse([q for q in self.queue() if q.get("sent_from") == GMAIL])

    def test_fake_credentials_gmail_api_ramp_and_total_cap(self):
        self.assertEqual(self.enqueue([draft(i) for i in range(420)])[0], 420)
        fake = T.FakeGoogle()
        fake.stored_mid = "<CAgmail-stored-id@mail.gmail.com>"
        got = []
        for when, gm_cap, zoho_cap in ((et10(2026, 12, 2), 5, 5), (et10(2026, 12, 7), 8, 8),
                                       (et10(2026, 12, 10), 10, 11)):
            T.FakeSMTP.log = []
            before = len(fake.sent_raw)
            s, n = self.run_live(when, fake, T.with_creds)
            gm = len(fake.sent_raw) - before
            per = {}
            for _, u, _ in T.FakeSMTP.log:
                per[u] = per.get(u, 0) + 1
            got.append((gm, sorted(set(per.values())), n))
            self.assertEqual(s.inbox_cap(s.cfg.inboxes[-1], s._today()), gm_cap)
        self.assertEqual(got, [(5, [5], 50), (8, [8], 80), (10, [11], 109)])
        # Gmail-sent items carry the Message-ID Gmail stored; Zoho ones keep ours
        for q in self.queue():
            if q.get("sent_from") == GMAIL:
                self.assertEqual(q["message_id"], fake.stored_mid)
            elif q.get("status") == "sent":
                self.assertTrue(q["message_id"].endswith("@%s>" % q["sent_from"].split("@")[1]))
        rows = [r for r in self.log_rows() if r["result"] == "sent"]
        self.assertTrue(all(r["detail"] == "gmail id 18c0ffee0001" for r in rows if r["inbox"] == GMAIL))
        self.assertTrue(all(r["detail"] == "" for r in rows if r["inbox"] != GMAIL))
        # only send + metadata read-back on the Gmail API; one token refresh per run
        self.assertEqual({(m, urllib.parse.urlsplit(u).path.rsplit("/", 1)[-1] if m == "POST" else "get")
                          for m, u in fake.api_calls()}, {("POST", "send"), ("GET", "get")})
        self.assertEqual(len(fake.token_posts()), 3)
        self.assertClean("\n".join(json.dumps(r) for r in self.log_rows()) + json.dumps(self.queue()))

    def test_full_ramp_total_cap_280(self):
        self.assertEqual(self.enqueue([draft(i) for i in range(300)])[0], 300)
        fake, out = T.FakeGoogle(), []
        s, n = self.run_live(et10(2027, 2, 1), fake, T.with_creds, out)
        self.assertEqual(n, 280)
        self.assertEqual(len(fake.sent_raw), 10)
        self.assertEqual(len(T.FakeSMTP.log), 270)
        self.assertIn("daily total cap reached (280)", out)

    def test_dedupe_suppression_lint_one_email_per_person_no_followups(self):
        lint_bad = draft(90)
        lint_bad["body"] = lint_bad["body"].replace("10-minute call?", "10-minute call? Only $99.")
        drafts = [dict(draft(1), **{"from": GMAIL}), draft(2), draft(3),
                  draft(4, to="SENT@Prior.com"),                        # already emailed (leads.csv), case differs
                  dict(draft(5, business="Already Sent Co")),            # same business
                  dict(draft(6), phone="404.555.0100"),                  # same phone as the sent lead
                  draft(7, to="blocked@supp.com"),                       # suppressed
                  dict(draft(8), **{"from": "someone@gmail.com"}),       # not one of our inboxes
                  dict(lint_bad, **{"from": GMAIL})]                     # breaks the cold-email rules
        added, rejected = self.enqueue(drafts)
        self.assertEqual(added, 3)
        why = {t: " ".join(w) for t, w in rejected}
        self.assertIn("email already contacted", why["SENT@Prior.com"])
        self.assertIn("business already contacted", why["owner5@example5.com"])
        self.assertIn("phone already contacted", why["owner6@example6.com"])
        self.assertIn("suppressed", why["blocked@supp.com"])
        self.assertIn("'from' is not one of our enabled inboxes", why["owner8@example8.com"])
        self.assertIn("price", why["owner90@example90.com"])
        # send-time enforcement for drafts pinned to Gmail that bypass enqueue
        q = self.queue()
        q += [dict(item(11, to="blocked@supp.com"), **{"from": GMAIL}),
              dict(item(12, business="Already Sent Co"), **{"from": GMAIL}),
              dict(item(13), **{"from": GMAIL}, phone="(404) 555-0100"),
              dict(lint_bad, status="queued", verify_status="ok", **{"from": GMAIL})]
        _dump(q, os.path.join(self.d, "queue-v2.json"))
        fake = T.FakeGoogle()
        s, n = self.run_live(et10(2026, 12, 2), fake, T.with_creds)
        self.assertEqual(n, 3)
        st = {x["to"]: x for x in self.queue()}
        self.assertEqual((st["owner1@example1.com"]["status"], st["owner1@example1.com"]["sent_from"]), ("sent", GMAIL))
        for to in ("blocked@supp.com", "owner12@example12.com", "owner13@example13.com", "owner90@example90.com"):
            self.assertEqual(st[to]["status"], "skipped", to)
        self.assertEqual([message_from_bytes(G.b64url_decode(r), policy=policy.default)["To"] for r in fake.sent_raw],
                         ["owner1@example1.com"])
        # one email per person across inboxes: re-queue a Gmail-sent person pinned to Zoho and a Zoho-sent
        # person pinned to Gmail -> both blocked at send, and at enqueue
        zoho_sent = next(x for x in self.queue() if x["status"] == "sent" and x["sent_from"] != GMAIL)
        self.assertEqual(self.enqueue([dict(draft(1), to="Owner1@Example1.com", business="New Name 1")])[0], 0)
        q = self.queue()
        q += [dict(item(1, to="OWNER1@example1.com", business="Other Name"), **{"from": ZOHO[0]}),
              dict(item(2, to=zoho_sent["to"].upper(), business="Other Name 2"), **{"from": GMAIL})]
        _dump(q, os.path.join(self.d, "queue-v2.json"))
        T.FakeSMTP.log = []
        before = len(fake.sent_raw)
        s, n = self.run_live(et10(2026, 12, 3), fake, T.with_creds)
        self.assertEqual(n, 0)
        self.assertEqual((len(fake.sent_raw), T.FakeSMTP.log), (before, []))
        self.assertTrue(all(x["status"] == "skipped" for x in self.queue()[-2:]))
        # follow-ups are never created; nobody is sent to twice
        sent_to = [r["to"].lower() for r in self.log_rows() if r["result"] == "sent"]
        self.assertEqual(len(sent_to), len(set(sent_to)))
        for x in self.queue():
            self.assertFalse(x.get("followups"))
            if x["status"] == "sent":
                self.assertTrue(x["followups_stopped"].startswith("one-time emails only"))


# --------------------------------------------------------------------------- #
# 3. worker startup line, check_logins and status with the committed config
# --------------------------------------------------------------------------- #
ZOHO_ENV = {"MNM_SMTP_PASSWORD_" + re.sub(r"[^A-Z0-9]", "_", a.upper()): "zoho-fake-pw" for a in ZOHO}


class WorkerAndLogins(Leak):
    def worker_startup(self, env):
        d = tempfile.mkdtemp(prefix="mnm-worker-")
        buf = io.StringIO()
        old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            with T.clean_env(dict(env, MNM_DATA_DIR=d, MNM_MODE="dry-run")), \
                    mock.patch.dict(os.environ, {"MNM_RELAY_TOKEN": ""}), redirect_stdout(buf):
                W.STOP = True                                   # skip the loop: startup + shutdown lines only
                W.main()
        finally:
            W.STOP = False
            for s, h in old.items():
                signal.signal(s, h)
            shutil.rmtree(d, ignore_errors=True)
        return buf.getvalue()

    def test_worker_startup_counts(self):
        for env, want in (({}, "0/10"), (ZOHO_ENV, "9/10"), (dict(ZOHO_ENV, **T.CREDS), "10/10"),
                          (dict(ZOHO_ENV, MNM_GMAIL_CLIENT_ID="x", MNM_GMAIL_CLIENT_SECRET="y"), "9/10")):
            with self.subTest(want=want, keys=len(env)):
                text = self.worker_startup(env)
                self.assertIn("worker up: mode=dry-run live_enabled=True", text)
                self.assertIn("creds_present=%s" % want, text)
                self.assertClean(text)
                self.assertNotIn("zoho-fake-pw", text)

    def run_logins(self, secrets, fake):
        class Imap:
            def __init__(self, host, port, timeout=0):
                self.host = host

            def login(self, u, p):
                pass

            def logout(self):
                pass
        out = []
        cfg = _load(os.path.join(DEPLOY, "config.render.json"))
        with T.clean_env():
            ok = CL.run(cfg, secrets, smtp_cls=T.FakeSMTP, imap_cls=Imap, out=out.append, pause=0, http_opener=fake)
        return ok, out

    def test_check_logins_committed_config(self):
        ok, out = self.run_logins(dict(ZOHO_ENV), T.FakeGoogle())
        self.assertFalse(ok)
        self.assertEqual(len([o for o in out if o.endswith("smtp=ok imap=ok")]), 9)
        self.assertEqual(out[-1].split(None, 1), [GMAIL, "gmail_api=FAIL(no credential: MNM_GMAIL_CLIENT_ID, "
                                                         "MNM_GMAIL_CLIENT_SECRET, MNM_GMAIL_REFRESH_TOKEN missing)"])
        fake = T.FakeGoogle()
        fake.token = [(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})]
        ok, out = self.run_logins(dict(ZOHO_ENV, **T.CREDS), fake)
        self.assertFalse(ok)
        self.assertEqual(out[-1].split(None, 1)[1], "gmail_api=FAIL(invalid_grant: refresh token expired or revoked: "
                                                    "re-run deploy/gmail_oauth_setup.py)")
        self.assertEqual(fake.api_calls(), [])
        self.assertClean("\n".join(out))
        ok, out = self.run_logins(dict(ZOHO_ENV, **T.CREDS), T.FakeGoogle())
        self.assertTrue(ok)
        self.assertEqual(out[-1].split(), [GMAIL, "gmail_api=ok"])

    def test_status_committed_config_missing_and_invalid_grant(self):
        d = tempfile.mkdtemp(prefix="mnm-status-")
        try:
            cfg = _load(os.path.join(DEPLOY, "config.render.json"))
            cfg["paths"] = {k: os.path.join(d, os.path.basename(v)) for k, v in cfg["paths"].items()}
            _dump(cfg, os.path.join(d, "config.json"))
            _dump({"inboxes": {}, "days": {}, "auth_problems": {GMAIL: {"reason": "invalid_grant", "at": "2026-12-10T10:00"}}},
                  os.path.join(d, "state.json"))
            lines = []
            with T.clean_env(ZOHO_ENV):
                S.status(S.Config(os.path.join(d, "config.json")), out=lines.append)
            gm = [ln for ln in lines if ln.strip().startswith(GMAIL)][0]
            self.assertIn("creds MISSING  (gmail api)", gm)
            self.assertEqual(len([ln for ln in lines if "creds yes" in ln]), 9)
            self.assertIn("!! %s: refresh token expired or revoked: re-run deploy/gmail_oauth_setup.py "
                          "(last failed send 2026-12-10T10:00)" % GMAIL, lines)
            self.assertIn("/ 280", lines[0])
        finally:
            shutil.rmtree(d, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 4. reply checker: extra adversarial cases
# --------------------------------------------------------------------------- #
class RepliesAdversarial(Leak):
    def setUp(self):
        self.fake = T.FakeGoogle()
        box = dict(T.MAILBOX)
        box.update({
            "b01-cloudflare": (T.raw_msg("cf1@cloudflare.com", "Cloudflare <noreply@notify.cloudflare.com>",
                                         "Your domain renews soon", "Unsubscribe from these emails"), ["INBOX"]),
            "b02-search-console": (T.raw_msg("sc1@google.com", "Google Search Console <sc-noreply@google.com>",
                                             "New coverage issue", "remove me from this list"), ["INBOX"]),
            "b03-zoho-own-threaded": (T.raw_msg("z1@getmnmwebsites.com", "michael@getmnmwebsites.com",
                                                "Re: shiny cars site", "stop", T.THREAD), ["INBOX"]),
            # (ids must not contain endpoint words like "trash": the URL-path check would flag them)
            "b04-unsub-binned": (T.raw_msg("u9@mail.com", "gone@shop.com", "unsubscribe", ""), ["TRASH"]),
            "b05-reply-junked": (T.raw_msg("r9@mail.com", "Owner Three <owner3@shiny.com>", "Re: shiny cars site",
                                           "No thanks", T.THREAD), ["SPAM"]),
        })
        self.fake.store = box
        self.own = [GMAIL] + ZOHO

    def run_check(self, **kw):
        client = G.GmailClient(T.CREDS, opener=self.fake)
        return R.check_gmail_inbox(dict(T.GMAIL_API_INBOX), client, 7, set(), T.OUR_SENT, T.SENT_BY_MID,
                                   own_addresses=self.own, **kw)

    def test_spam_trash_searched_own_addresses_never_kept_notifications_never_fetched(self):
        res = self.run_check()
        api = self.fake.api_calls()
        self.assertEqual({m for m, _ in api}, {"GET"})
        for _, u in api:
            self.assertFalse(any(w in urllib.parse.urlsplit(u).path for w in T.WRITE_WORDS))
        lists = [urllib.parse.parse_qs(urllib.parse.urlsplit(u).query) for _, u in api
                 if urllib.parse.urlsplit(u).path.endswith("/users/me/messages")]
        self.assertTrue(lists and all(q.get("includeSpamTrash") == ["true"] for q in lists))
        self.assertTrue(all("in:anywhere" in q["q"][0] for q in lists))
        raw = {urllib.parse.urlsplit(u).path.rsplit("/", 1)[1] for _, u in api if "format=raw" in u}
        self.assertFalse(raw & {"b01-cloudflare", "b02-search-console", "b03-zoho-own-threaded", "a01-newsletter",
                                "a02-client", "a10-our-own-reply", "a11-own-from-inbox", "a08-unsub-stranger"})
        kept = {(r["kind"], r["email"]) for r in res if r["kind"] != "ignore"}
        self.assertIn(("opt_out", "gone@shop.com"), kept)           # unsubscribe found in Trash
        self.assertIn(("opt_out", "owner3@shiny.com"), kept)        # threaded "no thanks" found in Spam
        d = tempfile.mkdtemp(prefix="mnm-supp-")
        try:
            p = os.path.join(d, "suppression.csv")
            with open(p, "w") as fh:
                fh.write("email,reason,date\n")
            R.apply_results(res, p, "2026-12-14")
            R.apply_replied(res, p, "2026-12-14", self.own)
            rows = {r["email"] for r in T.csv_rows(p)}
        finally:
            shutil.rmtree(d, ignore_errors=True)
        self.assertFalse(rows & {a.lower() for a in self.own})
        self.assertFalse(rows & {"boss@client.com", "notify.cloudflare.com", "full@shop.com", "client-typo@client.com"})
        self.assertTrue({"gone@shop.com", "owner2@shiny.com", "owner3@shiny.com", "owner@shiny.com"} <= rows)

    def test_listing_is_bounded(self):
        self.assertEqual(R.GMAIL_MAX_MESSAGES, 500)
        client = G.GmailClient(T.CREDS, opener=self.fake)
        R.fetch_gmail(dict(T.GMAIL_API_INBOX), client, 7, set(), header_filter=lambda hm: False, max_messages=3)
        self.assertEqual(len([u for _, u in self.fake.api_calls() if "format=metadata" in u]), 3)

    def test_scopes_are_exactly_send_and_readonly(self):
        self.assertEqual(G.SCOPES, ("https://www.googleapis.com/auth/gmail.send",
                                    "https://www.googleapis.com/auth/gmail.readonly"))
        self.assertIs(OS.SCOPES, G.SCOPES)


# --------------------------------------------------------------------------- #
# 6. secret leaks with hostile / echoing responses
# --------------------------------------------------------------------------- #
HOSTILE_API = T.api_err(400, "echo " + T.ACCESS + " " + T.REFRESH, [T.ACCESS, T.CLIENT_SECRET], T.REFRESH)


class SecretLeaks(Leak):
    def test_token_endpoint_echoing_secrets(self):
        for body in ({"error": T.REFRESH, "error_description": T.ACCESS},
                     {"error": "invalid_grant", "error_description": T.REFRESH + " " + T.CLIENT_SECRET},
                     {"error": {"message": T.ACCESS}}):
            with self.subTest(body=list(body)):
                fake = T.FakeGoogle()
                fake.token = [(400, body)]
                with self.assertRaises(G.GmailAuthError) as cm:
                    G.GmailClient(T.CREDS, opener=fake).profile_email()
                self.assertClean(str(cm.exception) + repr(cm.exception) + cm.exception.label())

    def test_api_errors_echoing_secrets(self):
        for status in (400, 403, 404, 429, 500):
            with self.subTest(status=status):
                fake = T.FakeGoogle()
                fake.send = (status, HOSTILE_API)
                with self.assertRaises(G.GmailError) as cm:
                    G.GmailClient(T.CREDS, opener=fake).send_raw(b"x")
                self.assertClean(str(cm.exception) + repr(cm.exception))

    def test_send_path_logs_and_output_with_hostile_responses(self):
        for status in (400, 401, 403, 500):
            with self.subTest(status=status):
                sb = T.api_sandbox(n_smtp=0, queue=[item(1)])
                fake, out = T.FakeGoogle(), []
                fake.send = (status, HOSTILE_API)
                try:
                    with T.with_creds():
                        s = T.live_sender(sb, fake, out=out.append)
                        s.send_one(0, s.queue[0], s.cfg.inboxes[0])
                    self.assertClean(T.log_text(sb) + "\n".join(out) + json.dumps(s.state) + json.dumps(sb.queue()))
                finally:
                    sb.cleanup()

    def test_check_logins_and_replies_with_hostile_responses(self):
        fake = T.FakeGoogle()
        fake.token = [(401, {"error": T.REFRESH, "error_description": T.ACCESS})]
        self.assertClean(CL.check_gmail_api({"address": GMAIL}, dict(T.CREDS), opener=fake))
        fake = T.FakeGoogle()
        fake.store = {"x": T.MAILBOX["a01-newsletter"]}
        real = fake.__call__

        def hostile(req, timeout=0):
            if "/users/me/messages" in req.full_url and "format" not in req.full_url:
                fake.calls.append((req.get_method(), req.full_url, req.data, {}))
                raise T.urllib.error.HTTPError(req.full_url, 500, "x", {}, io.BytesIO(json.dumps(HOSTILE_API).encode()))
            return real(req, timeout)
        self.assertClean(CL.check_gmail_api({"address": GMAIL}, dict(T.CREDS), opener=hostile))
        d = tempfile.mkdtemp(prefix="mnm-cr-")
        try:
            cfg = _load(os.path.join(os.path.dirname(HERE), "config.example.json"))
            cfg["inboxes"] = [dict(T.GMAIL_API_INBOX)]
            cfg["paths"] = {k: os.path.join(d, os.path.basename(v)) for k, v in cfg["paths"].items()}
            _dump(cfg, os.path.join(d, "config.json"))
            with open(os.path.join(d, "suppression.csv"), "w") as fh:
                fh.write("email,reason,date\n")
            buf = io.StringIO()
            with T.with_creds(), mock.patch.object(R, "gmail_client", lambda c: G.GmailClient(c, opener=hostile)), \
                    redirect_stdout(buf):
                R.main(["--config", os.path.join(d, "config.json"), "--dry-run"])
            self.assertIn("ERROR %s: server error (HTTP 500)" % GMAIL, buf.getvalue())
            self.assertClean(buf.getvalue())
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_objects_never_show_credentials(self):
        cfg_dir = tempfile.mkdtemp(prefix="mnm-repr-")
        try:
            sb = T.api_sandbox(n_smtp=1)
            try:
                with T.with_creds():
                    cfg = S.Config(sb.cfg_path)
                    router = S.TransportRouter(cfg, dict(T.CREDS), opener=T.FakeGoogle())
                    client = router.gmail.client()
                    client.access_token()
                    self.assertClean(repr(router) + repr(router.gmail) + repr(client) + str(client)
                                     + repr(S.SendResult("id", "<m@x>")))
            finally:
                sb.cleanup()
        finally:
            shutil.rmtree(cfg_dir, ignore_errors=True)

    def test_oauth_setup_errors_echoing_secrets(self):
        client = {"client_id": T.CLIENT_ID, "client_secret": T.CLIENT_SECRET, "token_uri": G.TOKEN_URL}
        fake = T.FakeGoogle()
        fake.token = [(400, {"error": T.REFRESH, "error_description": T.CLIENT_SECRET})]
        with self.assertRaises(SystemExit) as cm:
            OS.exchange_code(client, "4/FAKE-CODE-1234567", "v" * 50, "http://127.0.0.1:1/", fake)
        self.assertClean(str(cm.exception))
        with self.assertRaises(SystemExit) as cm:
            OS.parse_redirect("http://127.0.0.1:1/?error=" + urllib.parse.quote(T.REFRESH))
        self.assertClean(str(cm.exception))


# --------------------------------------------------------------------------- #
# 5. OAuth helper loopback robustness + push_env CLI dry run
# --------------------------------------------------------------------------- #
class HelperCli(Leak):
    def test_loopback_survives_an_idle_browser_preconnection(self):
        """Browsers open idle speculative connections; the receiver must not hang on one (local 127.0.0.1 only)."""
        import http.client
        uri, wait = OS.start_loopback(idle_timeout=1)
        port = urllib.parse.urlsplit(uri).port
        got = {}
        t = threading.Thread(target=lambda: got.setdefault("q", wait(20)))
        t.start()
        idle = socket.create_connection(("127.0.0.1", port), timeout=5)   # connects first, never sends
        time.sleep(0.2)
        t0 = time.time()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/?code=4%2FFAKE-CODE-xyz&state=s1")
        conn.getresponse().read()
        conn.close()
        t.join(15)
        idle.close()
        self.assertFalse(t.is_alive())
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(OS.parse_redirect(got["q"])["code"], "4/FAKE-CODE-xyz")

    def test_push_env_cli_dry_run_only_three_gmail_keys(self):
        d = tempfile.mkdtemp(prefix="mnm-push-")
        try:
            sec = os.path.join(d, "secrets.env")
            with open(sec, "w") as fh:
                fh.write("MNM_SMTP_PASSWORD_A_X_COM=zoho-fake-pw\n")
                fh.write("".join("%s=%s\n" % (k, v) for k, v in T.CREDS.items()))
            os.chmod(sec, 0o600)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("MNM_", "RENDER"))}
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            p = subprocess.run([sys.executable, os.path.join(DEPLOY, "push_env_to_render.py"), "--service-id",
                                "srv-dc7ibn17lnhs73a9uojg", "--secrets", sec, "--key-file", os.path.join(d, "nokey"),
                                "--dry-run", "--only", "MNM_GMAIL_CLIENT_ID", "--only", "MNM_GMAIL_CLIENT_SECRET",
                                "--only", "MNM_GMAIL_REFRESH_TOKEN"], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr[-300:])
            self.assertEqual(p.stdout.splitlines(), ["would set %s (value hidden)" % k for k in sorted(G.CRED_KEYS)])
            self.assertClean(p.stdout + p.stderr)
            self.assertNotIn("zoho-fake-pw", p.stdout + p.stderr)
            p = subprocess.run([sys.executable, os.path.join(DEPLOY, "push_env_to_render.py"), "--service-id",
                                "srv-dc7ibn17lnhs73a9uojg", "--secrets", sec, "--dry-run", "--only",
                                "MNM_GMAIL_NOT_A_KEY"], capture_output=True, text=True, env=env, timeout=60)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("nothing pushed", p.stderr)
            self.assertClean(p.stdout + p.stderr)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_oauth_setup_cli_refuses_open_client_file_without_reading_secrets(self):
        d = tempfile.mkdtemp(prefix="mnm-setup-cli-")
        try:
            cj = os.path.join(d, "client.json")
            with open(cj, "w") as fh:
                json.dump({"installed": {"client_id": T.CLIENT_ID, "client_secret": T.CLIENT_SECRET}}, fh)
            os.chmod(cj, 0o644)
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            p = subprocess.run([sys.executable, os.path.join(DEPLOY, "gmail_oauth_setup.py"), "--client-json", cj,
                                "--secrets", os.path.join(d, "secrets.env"), "--backup-dir", os.path.join(d, "bk"),
                                "--no-browser", "--timeout", "1"], capture_output=True, text=True, env=env, timeout=60)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("chmod 600 %s" % cj, p.stderr)
            self.assertClean(p.stdout + p.stderr)
            self.assertFalse(os.path.exists(os.path.join(d, "secrets.env")))
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
