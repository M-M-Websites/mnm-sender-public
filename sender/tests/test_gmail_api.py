"""The business Gmail inbox through the Gmail API with an OAuth2 refresh token (Michael, 2026-12-03:
no app password, no 2-Step Verification, never a password change).

All HTTP is faked with an injected opener (FakeGoogle); smtplib.SMTP is replaced by a recorder. No network, no email,
no real credentials. The fake secrets below must never appear in any output, log or exception text.
"""
import csv
import io
import json
import os
import random
import smtplib
import sys
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from email import message_from_bytes, policy
from unittest import mock

from helpers import Sandbox, _dump, _load, item
import check_replies as R
import gmail_api as G
import mnm_common as C
import send as S

HERE = os.path.dirname(os.path.abspath(__file__))
DEPLOY = os.path.join(os.path.dirname(os.path.dirname(HERE)), "deploy")
sys.path.insert(0, DEPLOY)
import check_logins as CL  # noqa: E402
import smoke_test as ST  # noqa: E402
import worker as W  # noqa: E402

GMAIL = "mnmwebsitesforyou@gmail.com"
CLIENT_ID = "fake-client-id-123.apps.googleusercontent.com"
CLIENT_SECRET = "FAKE-CLIENT-SECRET-q8w7e6"
REFRESH = "1//FAKE-REFRESH-TOKEN-z9y8x7"
ACCESS = "ya29.FAKE-ACCESS-TOKEN-a1b2c3"
SECRETS = (CLIENT_SECRET, REFRESH, ACCESS)
CREDS = {"MNM_GMAIL_CLIENT_ID": CLIENT_ID, "MNM_GMAIL_CLIENT_SECRET": CLIENT_SECRET, "MNM_GMAIL_REFRESH_TOKEN": REFRESH}
MON_10ET = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)   # Monday 10:00 ET
GMAIL_API_INBOX = {"address": GMAIL, "from_name": "Michael Abate", "persona": "michael", "transport": "gmail_api",
                   "start_date": "2026-12-14", "enabled": True, "max_per_day": 10, "imap_scope": "ours_only"}
WRITE_WORDS = ("modify", "trash", "untrash", "labels", "batch", "delete", "import", "insert", "drafts", "watch")


def clean_env(extra=None):
    """No real MNM_SMTP_PASSWORD_* / MNM_GMAIL_* from the host environment can leak into a test."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MNM_SMTP_PASSWORD_", "MNM_GMAIL_"))}
    env.update(extra or {})
    return mock.patch.dict(os.environ, env, clear=True)


def with_creds():
    return clean_env(CREDS)


class Resp:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def api_err(code, message="", reasons=(), status=""):
    return {"error": {"code": code, "message": message, "status": status,
                      "errors": [{"reason": r, "message": message} for r in reasons]}}


class FakeGoogle:
    """Stands in for urllib.request.urlopen: OAuth token endpoint + the Gmail API calls we use."""

    def __init__(self):
        self.calls = []
        self.token = [(200, {"access_token": ACCESS, "expires_in": 3600, "token_type": "Bearer"})]
        self.send = (200, {"id": "18c0ffee0001", "threadId": "t1"})
        self.sent_raw = []
        self.profile = GMAIL
        self.stored_mid = None       # Message-ID Gmail reports for a sent message (None = keep ours)
        self.store = {}              # gmail id -> (raw bytes, labelIds)
        self.page_size = 2
        self.network_down = False

    def __call__(self, req, timeout=0):
        url, method = req.full_url, req.get_method()
        self.calls.append((method, url, req.data, dict(req.header_items())))
        if self.network_down:
            raise urllib.error.URLError("unreachable")
        u = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(u.query)
        if url == G.TOKEN_URL:
            status, body = self.token[0] if len(self.token) == 1 else self.token.pop(0)
        elif u.path.endswith("/users/me/messages/send"):
            status, body = self.send() if callable(self.send) else self.send
            if 200 <= status < 300:
                self.sent_raw.append(json.loads(req.data)["raw"])
        elif u.path.endswith("/users/me/profile"):
            status, body = 200, {"emailAddress": self.profile, "messagesTotal": 1}
        elif u.path.endswith("/users/me/messages"):
            ids = sorted(self.store)
            start = int(q.get("pageToken", ["0"])[0])
            page = ids[start:start + self.page_size]
            body = {"messages": [{"id": i, "threadId": i} for i in page], "resultSizeEstimate": len(ids)}
            if start + self.page_size < len(ids):
                body["nextPageToken"] = str(start + self.page_size)
            status = 200
        elif "/users/me/messages/" in u.path:
            gid = urllib.parse.unquote(u.path.rsplit("/", 1)[1])
            fmt = q.get("format", [""])[0]
            if gid not in self.store:  # a message we just sent: only metadata (Message-ID) is asked for
                mid = self.stored_mid
                status, body = (200, {"id": gid, "payload": {"headers": [{"name": "Message-ID", "value": mid}]
                                                             if mid else []}}) if mid != "ERR" else (500, {})
            else:
                raw, labels = self.store[gid]
                if fmt == "raw":
                    status, body = 200, {"id": gid, "raw": G.b64url(raw), "labelIds": labels}
                else:
                    m = message_from_bytes(raw, policy=policy.default)
                    want = [h.lower() for h in q.get("metadataHeaders", [])]
                    hdrs = [{"name": k, "value": str(v)} for k, v in m.items() if k.lower() in want]
                    status, body = 200, {"id": gid, "labelIds": labels, "payload": {"headers": hdrs}}
        else:
            status, body = 404, {"error": {"code": 404}}
        data = json.dumps(body).encode()
        if status >= 400:
            raise urllib.error.HTTPError(url, status, "err", {}, io.BytesIO(data))
        return Resp(status, data)

    # helpers for assertions
    def api_calls(self):
        return [(m, u) for m, u, _, _ in self.calls if u.startswith(G.API)]

    def token_posts(self):
        return [c for c in self.calls if c[1] == G.TOKEN_URL]

    def text(self):
        return repr(self.calls)


class FakeSMTP:
    log = []

    def __init__(self, host, port, timeout=0):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, user, pw):
        self.user = user

    def send_message(self, msg):
        FakeSMTP.log.append((self.host, self.user, msg["To"]))
        return {}


def api_sandbox(n_smtp=2, queue=None, start_date="2026-12-14", ramp_start=None, gmail=None, suppression=None,
                leads=None):
    sb = Sandbox(n_inboxes=n_smtp, start_date=start_date, live_enabled=True, queue=queue, suppression=suppression,
                 leads=leads)
    cfg = _load(sb.cfg_path)
    cfg["inboxes"].append(dict(GMAIL_API_INBOX, start_date=start_date, **(gmail or {})))
    if ramp_start is not None:
        cfg["ramp"]["start"] = ramp_start
    _dump(cfg, sb.cfg_path)
    return sb


def smtp_secrets(cfg):
    return {S.secret_key(i): "zoho-fake-pw" for i in cfg.inboxes if S.transport_name(i) == "smtp"}


def live_sender(sb, fake, out=None, start=MON_10ET, secrets=None):
    cfg = S.Config(sb.cfg_path)
    router = S.TransportRouter(cfg, smtp_secrets(cfg) if secrets is None else secrets, opener=fake)
    return S.Sender(cfg, mode="live", clock=S.SimClock(start), transport=router, rng=random.Random(3),
                    out=out if out is not None else (lambda *_: None))


def read(p):
    with open(p) as fh:
        return fh.read()


def csv_rows(p):
    with open(p, newline="") as fh:
        return list(csv.DictReader(fh))


def log_text(sb):
    p = sb.path("sender", "send-log.csv")
    return read(p) if os.path.exists(p) else ""


# --------------------------------------------------------------------------- #
# Token refresh + caching
# --------------------------------------------------------------------------- #
class Token(unittest.TestCase):
    def test_refresh_request_and_cache(self):
        fake, t = FakeGoogle(), [1000.0]
        c = G.GmailClient(CREDS, opener=fake, clock=lambda: t[0])
        self.assertEqual(c.profile_email(), GMAIL)
        self.assertEqual(c.profile_email(), GMAIL)
        posts = fake.token_posts()
        self.assertEqual(len(posts), 1)                                   # cached in memory
        body = urllib.parse.parse_qs(posts[0][2].decode())
        self.assertEqual(body["grant_type"], ["refresh_token"])
        self.assertEqual((body["client_id"], body["client_secret"], body["refresh_token"]),
                         ([CLIENT_ID], [CLIENT_SECRET], [REFRESH]))
        api = [c for c in fake.calls if c[1].startswith(G.API)]
        self.assertTrue(all(h.get("Authorization") == "Bearer " + ACCESS for _, _, _, h in api))
        t[0] += 3600 - G.TOKEN_EARLY_REFRESH - 1                          # still valid
        c.profile_email()
        self.assertEqual(len(fake.token_posts()), 1)
        t[0] += 2                                                         # shortly before expiry -> refresh
        c.profile_email()
        self.assertEqual(len(fake.token_posts()), 2)

    def test_refresh_errors(self):
        for status, body, exc, reason in [
                (400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
                 G.GmailAuthError, "invalid_grant"),
                (401, {"error": "invalid_client", "error_description": "The OAuth client was not found."},
                 G.GmailAuthError, "invalid_client"),
                (500, {}, G.GmailSoftError, None), (503, {"error": "temporarily_unavailable"}, G.GmailSoftError, None)]:
            with self.subTest(status=status):
                fake = FakeGoogle()
                fake.token = [(status, body)]
                with self.assertRaises(exc) as cm:
                    G.GmailClient(CREDS, opener=fake).profile_email()
                if reason:
                    self.assertEqual(cm.exception.reason, reason)
                for s in SECRETS:
                    self.assertNotIn(s, str(cm.exception))
                self.assertEqual(fake.api_calls(), [])                    # no API call without a token
        fake = FakeGoogle()
        with self.assertRaises(G.GmailAuthError) as cm:
            G.GmailClient(dict(CREDS, MNM_GMAIL_REFRESH_TOKEN=""), opener=fake).access_token()
        self.assertEqual(cm.exception.reason, "missing_credential")
        self.assertEqual(fake.calls, [])

    def test_invalid_grant_label_is_loud_and_secret_free(self):
        e = G.GmailAuthError("invalid_grant")
        self.assertIn("refresh token expired or revoked: re-run deploy/gmail_oauth_setup.py", e.label())
        self.assertIsInstance(e, PermissionError)

    def test_network_error_is_soft(self):
        fake = FakeGoogle()
        fake.network_down = True
        with self.assertRaises(G.GmailSoftError) as cm:
            G.GmailClient(CREDS, opener=fake).profile_email()
        self.assertEqual(str(cm.exception), "network: URLError")

    def test_api_401_refreshes_once_then_auth_error(self):
        fake = FakeGoogle()
        fake.send = (401, api_err(401, "Request had invalid authentication credentials."))
        with self.assertRaises(G.GmailAuthError):
            G.GmailClient(CREDS, opener=fake).send_raw(b"x")
        self.assertEqual(len(fake.token_posts()), 2)
        self.assertEqual(len([c for c in fake.api_calls() if c[0] == "POST"]), 2)

    def test_credentials_env_first_then_secrets(self):
        with clean_env({"MNM_GMAIL_CLIENT_ID": "from-env"}):
            got = G.load_creds({"MNM_GMAIL_CLIENT_ID": "from-file", "MNM_GMAIL_CLIENT_SECRET": "s"})
        self.assertEqual(got["MNM_GMAIL_CLIENT_ID"], "from-env")
        self.assertEqual(got["MNM_GMAIL_CLIENT_SECRET"], "s")
        self.assertFalse(G.creds_complete(got))
        self.assertEqual(G.missing_keys(got), ["MNM_GMAIL_REFRESH_TOKEN"])


# --------------------------------------------------------------------------- #
# Sending: payload + error mapping
# --------------------------------------------------------------------------- #
class SendPayload(unittest.TestCase):
    def setUp(self):
        self.sb = api_sandbox(n_smtp=0, queue=[item(1)])

    def tearDown(self):
        self.sb.cleanup()

    def test_raw_payload_is_our_exact_message(self):
        fake = FakeGoogle()
        with with_creds():
            s = live_sender(self.sb, fake)
            ib = s.cfg.inboxes[0]
            built = S.build_message(s.queue[0], ib, s.cfg, MON_10ET)
            res = s.transport.send(ib, built)
        self.assertIsInstance(res, S.SendResult)
        self.assertEqual(res.provider_id, "18c0ffee0001")
        self.assertEqual(res.message_id, built["Message-ID"])          # Gmail kept ours (stored_mid None)
        m = message_from_bytes(G.b64url_decode(fake.sent_raw[0]), policy=policy.default)
        self.assertEqual(m["From"], "Michael Abate <%s>" % GMAIL)
        self.assertEqual(m["To"], s.queue[0]["to"])
        self.assertEqual(m["Reply-To"], GMAIL)
        self.assertEqual(m["List-Unsubscribe"], "<mailto:%s?subject=unsubscribe>" % GMAIL)
        self.assertEqual(m["Message-ID"], built["Message-ID"])
        self.assertTrue(m["Message-ID"].endswith("@gmail.com>"))
        self.assertEqual(m["Subject"], s.queue[0]["subject"])
        body = m.get_content().replace("\r\n", "\n")  # it goes over the wire with CRLF line endings
        self.assertEqual(body, built.get_content())
        self.assertIn("my partner Winston and I", body)
        self.assertIn("Michael Abate\nM&M Websites, Union City, GA\nmnmwebsitesforyou.com", body)
        self.assertIn("PO Box 1, Atlanta, GA 30301", body)
        self.assertIn("Not interested? Reply \"no thanks\" and I won't email you again.", body)
        self.assertEqual([(m_, u.split("?")[0]) for m_, u in fake.api_calls()],
                         [("POST", G.API + "/users/me/messages/send"),
                          ("GET", G.API + "/users/me/messages/18c0ffee0001")])  # metadata read-back only

    def test_live_send_logs_gmail_id_and_stored_message_id(self):
        fake = FakeGoogle()
        fake.stored_mid = "<CAgmail-assigned@mail.gmail.com>"
        out = []
        with with_creds():
            s = live_sender(self.sb, fake, out=out.append)
            self.assertEqual(s.run(idle_exit_after=timedelta(hours=1)), 1)
        q = self.sb.queue()[0]
        self.assertEqual((q["status"], q["sent_from"], q["message_id"]), ("sent", GMAIL, fake.stored_mid))
        rows = csv_rows(self.sb.path("sender", "send-log.csv"))
        self.assertEqual([(r["result"], r["inbox"], r["message_id"], r["detail"]) for r in rows],
                         [("sent", GMAIL, fake.stored_mid, "gmail id 18c0ffee0001")])
        text = log_text(self.sb) + "\n".join(out) + json.dumps(self.sb.queue())
        for sec in SECRETS:
            self.assertNotIn(sec, text)

    def test_metadata_readback_failure_never_fails_a_sent_message(self):
        fake = FakeGoogle()
        fake.stored_mid = "ERR"
        with with_creds():
            s = live_sender(self.sb, fake)
            self.assertEqual(s.run(idle_exit_after=timedelta(hours=1)), 1)
        q = self.sb.queue()[0]
        self.assertEqual(q["status"], "sent")
        self.assertTrue(q["message_id"].endswith("@gmail.com>"))          # ours kept
        self.assertEqual(len(fake.sent_raw), 1)                            # never sent twice


SOFT, AUTH, PERM = "soft", "auth", "permanent"
CASES = [  # (name, setup(fake), expected class)
    ("401", lambda f: setattr(f, "send", (401, api_err(401, "Invalid Credentials", ["authError"]))), AUTH),
    ("invalid_grant", lambda f: setattr(f, "token", [(400, {"error": "invalid_grant",
                                                             "error_description": "Token has been expired or revoked."})]), AUTH),
    ("invalid_client", lambda f: setattr(f, "token", [(401, {"error": "invalid_client"})]), AUTH),
    ("403 insufficient scope", lambda f: setattr(f, "send", (403, api_err(403, "Insufficient Permission",
                                                                           ["insufficientPermissions"]))), AUTH),
    ("400 invalid recipient", lambda f: setattr(f, "send", (400, api_err(400, "Invalid To header", ["invalidArgument"],
                                                                          "INVALID_ARGUMENT"))), PERM),
    ("400 other", lambda f: setattr(f, "send", (400, api_err(400, "Precondition check failed.", ["failedPrecondition"]))), SOFT),
    ("429", lambda f: setattr(f, "send", (429, api_err(429, "Too many", ["rateLimitExceeded"], "RESOURCE_EXHAUSTED"))), SOFT),
    ("403 rateLimitExceeded", lambda f: setattr(f, "send", (403, api_err(403, "Rate Limit Exceeded", ["rateLimitExceeded"]))), SOFT),
    ("403 userRateLimitExceeded", lambda f: setattr(f, "send", (403, api_err(403, "User-rate limit exceeded",
                                                                              ["userRateLimitExceeded"]))), SOFT),
    ("500", lambda f: setattr(f, "send", (500, api_err(500, "Backend Error", ["backendError"]))), SOFT),
    ("503", lambda f: setattr(f, "send", (503, {})), SOFT),
    ("network", lambda f: setattr(f, "network_down", True), SOFT),
    ("200 without id", lambda f: setattr(f, "send", (200, {"threadId": "t"})), SOFT),
]


class ErrorMapping(unittest.TestCase):
    def run_case(self, setup, env=None):
        sb = api_sandbox(n_smtp=0, queue=[item(1, to="owner1@example1.com")])
        fake, out = FakeGoogle(), []
        setup(fake)
        try:
            with (env or with_creds)():
                s = live_sender(sb, fake, out=out.append)
                ib = s.cfg.inboxes[0]
                ok = s.send_one(0, s.queue[0], ib)
            return sb, s, ok, out, fake
        except Exception:
            sb.cleanup()
            raise

    def check_no_secrets(self, sb, out, s):
        text = log_text(sb) + "\n".join(out) + json.dumps(s.state) + json.dumps(sb.queue())
        for sec in SECRETS:
            self.assertNotIn(sec, text)

    def test_table(self):
        for name, setup, kind in CASES:
            with self.subTest(case=name):
                sb, s, ok, out, fake = self.run_case(setup)
                try:
                    self.assertFalse(ok)
                    q = sb.queue()[0]
                    rows = csv_rows(sb.path("sender", "send-log.csv"))
                    self.assertEqual(len(rows), 1)
                    supp = [r["email"] for r in sb.suppression()]
                    st = s.state["inboxes"][GMAIL]
                    if kind == AUTH:
                        self.assertIn(GMAIL, s.disabled)
                        self.assertEqual(q["status"], "queued")
                        self.assertEqual(rows[0]["result"], "error")
                        self.assertIn("auth problem", rows[0]["detail"])
                        self.assertEqual(supp, [])
                        self.assertNotIn("next_at", st)
                    elif kind == PERM:
                        self.assertNotIn(GMAIL, s.disabled)
                        self.assertEqual(q["status"], "bounced")
                        self.assertEqual(rows[0]["result"], "refused")
                        self.assertEqual(supp, ["owner1@example1.com"])
                    else:
                        self.assertNotIn(GMAIL, s.disabled)
                        self.assertEqual(q["status"], "queued")
                        self.assertEqual(rows[0]["result"], "error")
                        self.assertEqual(supp, [])
                        self.assertEqual(datetime.fromisoformat(st["next_at"]), MON_10ET + timedelta(minutes=15))
                    self.assertEqual(st.get("sent_today", 0), 0)
                    self.assertEqual(s.total_sent_today(), 0)
                    self.check_no_secrets(sb, out, s)
                finally:
                    sb.cleanup()

    def test_invalid_grant_is_recorded_and_loud_in_status(self):
        sb, s, ok, out, fake = self.run_case(CASES[1][1])
        try:
            self.assertIn("!! %s: refresh token expired or revoked: re-run deploy/gmail_oauth_setup.py" % GMAIL, out)
            self.assertIn("invalid_grant", log_text(sb))
            self.assertEqual(_load(sb.path("sender", "state.json"))["auth_problems"][GMAIL]["reason"], "invalid_grant")
            lines = []
            with clean_env():
                S.status(S.Config(sb.cfg_path), out=lines.append)
            self.assertTrue(any(ln.startswith("!! %s: refresh token expired or revoked" % GMAIL) for ln in lines))
        finally:
            sb.cleanup()

    def test_missing_credential_at_send_is_auth_path_without_http(self):
        sb, s, ok, out, fake = self.run_case(lambda f: None, env=clean_env)
        try:
            self.assertIn(GMAIL, s.disabled)
            self.assertEqual(fake.calls, [])
            self.assertEqual(sb.queue()[0]["status"], "queued")
        finally:
            sb.cleanup()

    def test_successful_send_clears_a_recorded_invalid_grant(self):
        sb = api_sandbox(n_smtp=0, queue=[item(1)])
        try:
            st = {"inboxes": {}, "days": {}, "auth_problems": {GMAIL: {"reason": "invalid_grant", "at": "x"}}}
            _dump(st, sb.path("sender", "state.json"))
            with with_creds():
                s = live_sender(sb, FakeGoogle())
                self.assertEqual(s.run(idle_exit_after=timedelta(hours=1)), 1)
            self.assertEqual(_load(sb.path("sender", "state.json")).get("auth_problems"), {})
        finally:
            sb.cleanup()


# --------------------------------------------------------------------------- #
# Live runs with the real dispatcher: skip / rotation / caps / enabled / pinned drafts
# --------------------------------------------------------------------------- #
class LiveDispatcher(unittest.TestCase):
    def setUp(self):
        FakeSMTP.log = []

    def test_default_live_transport_is_the_router(self):
        sb = api_sandbox(n_smtp=1)
        try:
            with clean_env():
                s = S.Sender(S.Config(sb.cfg_path), mode="live", clock=S.SimClock(MON_10ET), out=lambda *_: None)
            self.assertIsInstance(s.transport, S.TransportRouter)
            self.assertIs(s.transport.for_inbox(s.cfg.inboxes[-1]), s.transport.gmail)
            self.assertIs(s.transport.for_inbox(s.cfg.inboxes[0]), s.transport.smtp)
        finally:
            sb.cleanup()

    @mock.patch("smtplib.SMTP", FakeSMTP)
    def test_no_gmail_credentials_skipped_silently_no_http(self):
        sb = api_sandbox(n_smtp=2, queue=[item(i) for i in range(6)])
        fake, out = FakeGoogle(), []
        try:
            with clean_env():
                s = live_sender(sb, fake, out=out.append)
                self.assertEqual(s.run(idle_exit_after=timedelta(hours=12)), 6)
            self.assertEqual(fake.calls, [])                                  # not one HTTP request
            self.assertEqual({u for _, u, _ in FakeSMTP.log}, {"u0@spare0.com", "u1@spare0.com"})
            self.assertEqual(s.disabled, set())
            self.assertFalse([r for r in csv_rows(sb.path("sender", "send-log.csv")) if r["result"] == "error"])
            self.assertFalse([o for o in out if "AUTH" in o or GMAIL in o])
            lines = []
            with clean_env():
                S.status(S.Config(sb.cfg_path), out=lines.append)
            self.assertIn("creds MISSING", [ln for ln in lines if GMAIL in ln][0])
        finally:
            sb.cleanup()

    @mock.patch("smtplib.SMTP", FakeSMTP)
    def test_rotation_includes_gmail_with_credentials(self):
        sb = api_sandbox(n_smtp=2, queue=[item(i) for i in range(12)])
        fake = FakeGoogle()
        try:
            with with_creds():
                s = live_sender(sb, fake)
                self.assertEqual(s.run(idle_exit_after=timedelta(hours=12)), 12)
                lines = []
                S.status(S.Config(sb.cfg_path), out=lines.append)
            via = {}
            for q in sb.queue():
                via[q["sent_from"]] = via.get(q["sent_from"], 0) + 1
            self.assertEqual(set(via), {"u0@spare0.com", "u1@spare0.com", GMAIL})
            self.assertEqual(via[GMAIL], len(fake.sent_raw))
            self.assertEqual(len(FakeSMTP.log), 12 - via[GMAIL])
            self.assertIn("creds yes", [ln for ln in lines if GMAIL in ln][0])
            self.assertEqual(len(fake.token_posts()), 1)                      # access token cached across sends
            self.assertTrue(all(m in ("GET", "POST") for m, _ in fake.api_calls()))
        finally:
            sb.cleanup()

    def test_caps_5_then_ramp_to_10_never_above(self):
        sb = api_sandbox(n_smtp=1, ramp_start=5, start_date="2026-12-01")
        try:
            s = S.Sender(S.Config(sb.cfg_path), mode="dry-run", clock=S.SimClock(MON_10ET), out=lambda *_: None)
            gm = s.cfg.inboxes[-1]
            caps = [s.inbox_cap(gm, d) for d in (date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 3),
                                                  date(2026, 12, 4), date(2026, 12, 9), date(2026, 12, 14), date(2027, 6, 1))]
            self.assertEqual(caps, [0, 5, 5, 8, 10, 10, 10])
            self.assertEqual(s.inbox_cap(s.cfg.inboxes[0], date(2027, 6, 1)), 30)
        finally:
            sb.cleanup()

    @mock.patch("smtplib.SMTP", FakeSMTP)
    def test_live_day_one_gmail_sends_at_most_5(self):
        sb = api_sandbox(n_smtp=0, ramp_start=5, queue=[item(i) for i in range(12)])
        fake = FakeGoogle()
        try:
            with with_creds():
                s = live_sender(sb, fake)
                self.assertEqual(s.run(idle_exit_after=timedelta(hours=12)), 5)
            self.assertEqual(len(fake.sent_raw), 5)
            self.assertEqual(sum(1 for q in sb.queue() if q["status"] == "queued"), 7)
        finally:
            sb.cleanup()

    def test_disabled_gmail_inbox_is_never_used(self):
        sb = api_sandbox(n_smtp=1, gmail={"enabled": False}, queue=[item(1)])
        try:
            cfg = S.Config(sb.cfg_path)
            self.assertNotIn(GMAIL, [i["address"] for i in cfg.inboxes])
            self.assertIn("'from' is not one of our enabled inboxes",
                          S.content_problems(dict(item(1), **{"from": GMAIL}), cfg))
        finally:
            sb.cleanup()

    def test_unknown_transport_is_refused(self):
        sb = api_sandbox(n_smtp=0, gmail={"transport": "carrier_pigeon"})
        try:
            with self.assertRaises(SystemExit):
                S.Config(sb.cfg_path)
        finally:
            sb.cleanup()

    def test_pinned_gmail_drafts_still_deduped_suppressed_and_linted_at_send(self):
        bad = dict(item(4, to="lint@example4.com"))
        bad["body"] = bad["body"].replace("10-minute call?", "10-minute call? It is only $99.")
        queue = [dict(item(1, to="sup@example1.com"), **{"from": GMAIL}),
                 dict(item(2, to="dup@example2.com", business="Already Mailed Co"), **{"from": GMAIL}),
                 dict(bad, **{"from": GMAIL}),
                 dict(item(5, to="ok@example5.com"), **{"from": GMAIL})]
        sb = api_sandbox(n_smtp=1, queue=queue, suppression=["sup@example1.com"],
                         leads=[{"business_name": "Already Mailed Co", "email": "other@x.com", "state": "GA",
                                 "email_status": "sent"}])
        fake = FakeGoogle()
        try:
            with with_creds():
                s = live_sender(sb, fake)
                self.assertEqual(s.run(idle_exit_after=timedelta(hours=1)), 1)
            q = {x["to"]: x for x in sb.queue()}
            self.assertEqual(q["sup@example1.com"]["status"], "skipped")
            self.assertIn("suppressed", q["sup@example1.com"]["skip_reason"])
            self.assertEqual(q["dup@example2.com"]["status"], "skipped")
            self.assertIn("business already contacted", q["dup@example2.com"]["skip_reason"])
            self.assertEqual(q["lint@example4.com"]["status"], "skipped")
            self.assertIn("price", q["lint@example4.com"]["skip_reason"])
            self.assertEqual((q["ok@example5.com"]["status"], q["ok@example5.com"]["sent_from"]), ("sent", GMAIL))
            self.assertEqual(len(fake.sent_raw), 1)                            # only the clean one went out
            m = message_from_bytes(G.b64url_decode(fake.sent_raw[0]), policy=policy.default)
            self.assertEqual(m["To"], "ok@example5.com")
            # and the same person is never mailed twice: re-queue it pinned to Gmail -> blocked at send
            qq = sb.queue()
            qq.append(dict(item(5, to="OK@example5.com"), **{"from": GMAIL}))
            _dump(qq, sb.path("sender", "queue-v2.json"))
            with with_creds():
                self.assertEqual(live_sender(sb, fake).run(idle_exit_after=timedelta(hours=1)), 0)
            self.assertEqual(sb.queue()[-1]["status"], "skipped")
            self.assertEqual(len(fake.sent_raw), 1)
        finally:
            sb.cleanup()

    def test_dry_run_still_rotates_through_gmail_without_http(self):
        sb = api_sandbox(n_smtp=2, queue=[item(i) for i in range(9)])
        try:
            with clean_env(), mock.patch("urllib.request.urlopen", side_effect=AssertionError("no HTTP in dry-run")), \
                    mock.patch("smtplib.SMTP", side_effect=AssertionError("no SMTP in dry-run")):
                s = S.Sender(S.Config(sb.cfg_path), mode="dry-run", clock=S.SimClock(MON_10ET),
                             rng=random.Random(1), out=lambda *_: None)
                self.assertEqual(s.run(idle_exit_after=timedelta(hours=12)), 9)
            self.assertIn(GMAIL, {a for a, _ in s.transport.sent})
        finally:
            sb.cleanup()


# --------------------------------------------------------------------------- #
# check_replies through the Gmail API (read-only)
# --------------------------------------------------------------------------- #
OUR_MID = "<abc123@getmnmwebsites.com>"
OUR_SENT = {"owner@shiny.com", "gone@shop.com", "full@shop.com"}
SENT_BY_MID = {OUR_MID: "owner@shiny.com"}


def raw_msg(mid, frm, subject, body, extra="", ctype="text/plain"):
    return ("Message-ID: <%s>\nFrom: %s\nTo: %s\nSubject: %s\n%sContent-Type: %s\n\n%s\n"
            % (mid, frm, GMAIL, subject, extra, ctype, body)).encode()


def dsn(mid, rcpt, status="5.1.1"):
    return ("""Message-ID: <%s@mx.google.com>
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
""" % (mid, rcpt, rcpt, status)).encode()


THREAD = "In-Reply-To: %s\nReferences: %s\n" % (OUR_MID, OUR_MID)
MAILBOX = {
    "a01-newsletter": (raw_msg("n1@stripe.com", "Stripe <notifications@stripe.com>", "Your receipt",
                               "Not interested? Unsubscribe. Payment received."), ["INBOX", "CATEGORY_UPDATES"]),
    "a02-client": (raw_msg("c1@client.com", "boss@client.com", "Re: our website", "No thanks, stop emailing about the logo"),
                   ["INBOX"]),
    "a03-dsn-ours": (dsn("d1", "gone@shop.com"), ["INBOX"]),
    "a04-dsn-unknown": (dsn("d2", "client-typo@client.com"), ["INBOX"]),
    "a05-soft-ours": (dsn("d3", "full@shop.com", "4.2.2"), ["INBOX"]),
    "a06-threaded-reply": (raw_msg("r1@mail.com", "Owner Two <owner2@shiny.com>", "Re: shiny cars site",
                                   "Sure, what time works?", THREAD), ["INBOX", "UNREAD"]),
    "a07-unsub-ours": (raw_msg("u1@mail.com", "owner@shiny.com", "unsubscribe", ""), ["INBOX"]),
    "a08-unsub-stranger": (raw_msg("u2@mail.com", "boss@client.com", "unsubscribe", ""), ["INBOX"]),
    "a09-unthreaded": (raw_msg("r2@mail.com", "owner@shiny.com", "Re: site", "Not interested"), ["INBOX"]),
    "a10-our-own-reply": (raw_msg("me1@mail.gmail.com", "Michael Abate <%s>" % GMAIL, "Re: shiny cars site",
                                  "Great, how about 2pm?", THREAD), ["SENT"]),
    "a11-own-from-inbox": (raw_msg("me2@mail.gmail.com", GMAIL, "Re: shiny cars site", "note to self: stop", THREAD),
                           ["INBOX"]),
}
CANDIDATES = {"a03-dsn-ours", "a04-dsn-unknown", "a05-soft-ours", "a06-threaded-reply", "a07-unsub-ours"}


class RepliesViaGmailApi(unittest.TestCase):
    def setUp(self):
        self.fake = FakeGoogle()
        self.fake.store = dict(MAILBOX)
        self.sb = api_sandbox(n_smtp=1)
        self.supp = self.sb.path("suppression.csv")

    def tearDown(self):
        self.sb.cleanup()

    def run_check(self, seen=None):
        seen = set() if seen is None else seen
        ib = dict(GMAIL_API_INBOX)
        client = G.GmailClient(CREDS, opener=self.fake)
        res = R.check_gmail_inbox(ib, client, 3, seen, OUR_SENT, SENT_BY_MID, own_addresses=[GMAIL])
        return res, seen

    def test_scoped_results_and_suppression(self):
        res, seen = self.run_check()
        kept = {(r["kind"], r["email"]) for r in res if r["kind"] != "ignore"}
        self.assertEqual(kept, {("hard_bounce", "gone@shop.com"), ("soft_bounce", "full@shop.com"),
                                ("interested", "owner2@shiny.com"), ("opt_out", "owner@shiny.com")})
        self.assertEqual([r["kind"] for r in res if r["email"] == "" and r["kind"] == "ignore"], ["ignore"])  # unknown DSN
        a = R.apply_results(res, self.supp, "2026-12-14")
        b = R.apply_replied(res, self.supp, "2026-12-14", [GMAIL, "u0@spare0.com"])
        rows = {r["email"]: r["reason"] for r in self.sb.suppression()}
        self.assertEqual(set(rows), {"gone@shop.com", "owner2@shiny.com", "owner@shiny.com"})
        self.assertTrue(rows["gone@shop.com"].startswith("bounce"))
        self.assertNotIn("full@shop.com", rows)               # soft bounce: reported only
        self.assertNotIn("client-typo@client.com", rows)      # DSN for an address we never mailed
        self.assertNotIn("boss@client.com", rows)             # newsletter / client mail / stranger unsubscribe
        self.assertNotIn(GMAIL, rows)
        self.assertEqual(a + b, 3)
        self.assertEqual(len(seen), len(CANDIDATES))           # only processed candidates are remembered

    def test_only_get_requests_and_raw_only_for_candidates(self):
        self.run_check()
        api = self.fake.api_calls()
        self.assertTrue(api)
        self.assertEqual({m for m, _ in api}, {"GET"})
        for _, u in api:
            path = urllib.parse.urlsplit(u).path
            self.assertFalse(any(w in path for w in WRITE_WORDS), path)
        raw_ids = {urllib.parse.urlsplit(u).path.rsplit("/", 1)[1] for _, u in api if "format=raw" in u}
        self.assertEqual(raw_ids, CANDIDATES)
        lists = [u for _, u in api if urllib.parse.urlsplit(u).path.endswith("/users/me/messages")]
        self.assertEqual(len(lists), 6)                        # 11 messages, 2 per page: paginated
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(lists[0]).query)["q"][0]
        self.assertEqual(q, "in:anywhere newer_than:3d -in:sent -in:drafts -in:chats")
        meta = [u for _, u in api if "format=metadata" in u]
        self.assertEqual(len(meta), len(MAILBOX))
        mq = urllib.parse.parse_qs(urllib.parse.urlsplit(meta[0]).query)
        self.assertEqual(mq["metadataHeaders"], list(R.GMAIL_META_HEADERS))

    def test_seen_messages_are_not_fetched_again(self):
        _, seen = self.run_check()
        self.fake.calls = []
        res, _ = self.run_check(seen=seen)
        self.assertEqual(res, [])
        self.assertFalse([u for _, u in self.fake.api_calls() if "format=raw" in u])

    def test_list_is_bounded(self):
        self.fake.store = {"m%04d" % i: MAILBOX["a01-newsletter"] for i in range(30)}
        self.fake.page_size = 7
        ids = G.GmailClient(CREDS, opener=self.fake).list_ids("q", max_total=10, page_size=7)
        self.assertEqual(len(ids), 10)

    def test_main_end_to_end_without_secrets_in_output(self):
        with open(self.sb.path("sender", "send-log.csv"), "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=S.LOG_FIELDS)
            w.writeheader()
            for to, mid in (("owner@shiny.com", OUR_MID), ("gone@shop.com", "<g@x>"), ("full@shop.com", "<f@x>")):
                w.writerow({"mode": "live", "inbox": GMAIL, "to": to, "message_id": mid, "result": "sent"})
        cfg = _load(self.sb.cfg_path)
        cfg["inboxes"] = [dict(GMAIL_API_INBOX)]
        _dump(cfg, self.sb.cfg_path)
        buf = io.StringIO()
        with with_creds(), mock.patch.object(R, "gmail_client", lambda creds: G.GmailClient(creds, opener=self.fake)), \
                mock.patch("imaplib.IMAP4_SSL", side_effect=AssertionError("no IMAP for the Gmail API inbox")), \
                redirect_stdout(buf):
            R.main(["--config", self.sb.cfg_path, "--days", "2"])
        text = buf.getvalue()
        rows = {r["email"] for r in self.sb.suppression()}
        self.assertEqual(rows, {"gone@shop.com", "owner2@shiny.com", "owner@shiny.com"})
        state = _load(self.sb.path("sender", "replies-state.json"))
        self.assertEqual(len(state["seen"]), len(CANDIDATES))
        for sec in SECRETS:
            self.assertNotIn(sec, text)
            self.assertNotIn(sec, read(self.sb.path("sender", "replies-report.md")))

    def test_main_invalid_grant_is_loud_and_safe(self):
        self.fake.token = [(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})]
        cfg = _load(self.sb.cfg_path)
        cfg["inboxes"] = [dict(GMAIL_API_INBOX)]
        _dump(cfg, self.sb.cfg_path)
        buf = io.StringIO()
        with with_creds(), mock.patch.object(R, "gmail_client", lambda creds: G.GmailClient(creds, opener=self.fake)), \
                redirect_stdout(buf):
            R.main(["--config", self.sb.cfg_path, "--dry-run"])
        text = buf.getvalue()
        self.assertIn("!! %s: refresh token expired or revoked: re-run deploy/gmail_oauth_setup.py" % GMAIL, text)
        for sec in SECRETS:
            self.assertNotIn(sec, text)

    def test_main_skips_gmail_api_inbox_without_credentials(self):
        cfg = _load(self.sb.cfg_path)
        cfg["inboxes"] = [dict(GMAIL_API_INBOX)]
        _dump(cfg, self.sb.cfg_path)
        buf = io.StringIO()
        with clean_env(), mock.patch.object(R, "gmail_client", side_effect=AssertionError("no API call")), \
                redirect_stdout(buf):
            R.main(["--config", self.sb.cfg_path, "--dry-run"])
        self.assertIn("skip %s: no credential (MNM_GMAIL_CLIENT_ID, MNM_GMAIL_CLIENT_SECRET, MNM_GMAIL_REFRESH_TOKEN "
                      "missing)" % GMAIL, buf.getvalue())


# --------------------------------------------------------------------------- #
# deploy: check_logins, worker cred count, smoke_test through the dispatcher
# --------------------------------------------------------------------------- #
class DeployGmailApi(unittest.TestCase):
    CFG = {"smtp_host": "smtppro.zoho.com", "smtp_port": 587, "imap_host": "imappro.zoho.com", "imap_port": 993,
           "inboxes": [dict(GMAIL_API_INBOX)]}

    def logins(self, fake, secrets=None, env=None):
        out = []
        with (env or clean_env)():
            ok = CL.run(self.CFG, secrets if secrets is not None else dict(CREDS), out=out.append, pause=0,
                        smtp_cls=mock.Mock(side_effect=AssertionError("no SMTP")),
                        imap_cls=mock.Mock(side_effect=AssertionError("no IMAP")), http_opener=fake)
        return ok, "\n".join(out)

    def test_check_logins_ok_reads_profile_only(self):
        fake = FakeGoogle()
        ok, text = self.logins(fake)
        self.assertTrue(ok)
        self.assertEqual(text.split(), [GMAIL, "gmail_api=ok"])
        self.assertEqual([(m, u) for m, u in fake.api_calls()], [("GET", G.API + "/users/me/profile")])
        self.assertEqual(fake.sent_raw, [])
        for sec in SECRETS:
            self.assertNotIn(sec, text)

    def test_check_logins_wrong_account(self):
        fake = FakeGoogle()
        fake.profile = "someone.personal@gmail.com"
        ok, text = self.logins(fake)
        self.assertFalse(ok)
        self.assertIn("gmail_api=FAIL(wrong account", text)
        self.assertNotIn("someone.personal", text)

    def test_check_logins_invalid_grant_is_loud(self):
        fake = FakeGoogle()
        fake.token = [(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})]
        ok, text = self.logins(fake)
        self.assertFalse(ok)
        self.assertIn("gmail_api=FAIL(invalid_grant: refresh token expired or revoked: re-run "
                      "deploy/gmail_oauth_setup.py)", text)
        for sec in SECRETS:
            self.assertNotIn(sec, text)

    def test_check_logins_missing_and_env_first(self):
        ok, text = self.logins(FakeGoogle(), secrets={})
        self.assertFalse(ok)
        self.assertIn("gmail_api=FAIL(no credential: MNM_GMAIL_CLIENT_ID, MNM_GMAIL_CLIENT_SECRET, "
                      "MNM_GMAIL_REFRESH_TOKEN missing)", text)
        ok, text = self.logins(FakeGoogle(), secrets={}, env=with_creds)
        self.assertTrue(ok)

    def test_worker_counts_gmail_api_inbox_only_with_all_three(self):
        cfg = {"inboxes": [{"address": "a@x.com"}, dict(GMAIL_API_INBOX)]}
        with clean_env():
            self.assertEqual(W.count_creds(cfg), 0)
        with clean_env({"MNM_GMAIL_CLIENT_ID": "x", "MNM_GMAIL_CLIENT_SECRET": "y"}):
            self.assertEqual(W.count_creds(cfg), 0)
        with with_creds():
            self.assertEqual(W.count_creds(cfg), 1)
        with clean_env(dict(CREDS, MNM_SMTP_PASSWORD_A_X_COM="p")):
            self.assertEqual(W.count_creds(cfg), 2)
        self.assertEqual(W.GMAIL_CRED_KEYS, G.CRED_KEYS)

    def test_smoke_test_sends_through_gmail_api(self):
        sb = api_sandbox(n_smtp=1)
        fake = FakeGoogle()
        buf = io.StringIO()
        try:
            with with_creds(), mock.patch("urllib.request.urlopen", fake), \
                    mock.patch("smtplib.SMTP", side_effect=AssertionError("Gmail inbox must not use SMTP")), \
                    redirect_stdout(buf):
                rc = ST.main(["--config", sb.cfg_path, "--to", "michael@getmnmwebsites.com", "--only", GMAIL,
                              "--pause", "0"])
            self.assertEqual(rc, 0)
            text = buf.getvalue()
            self.assertIn("sent (gmail id 18c0ffee0001)", text)
            m = message_from_bytes(G.b64url_decode(fake.sent_raw[0]), policy=policy.default)
            self.assertEqual((m["To"], m["From"]), ("michael@getmnmwebsites.com", "Michael Abate <%s>" % GMAIL))
            for sec in SECRETS:
                self.assertNotIn(sec, text)
        finally:
            sb.cleanup()


if __name__ == "__main__":
    unittest.main()
