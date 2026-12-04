"""deploy/gmail_oauth_setup.py: one-time OAuth for the Gmail API inbox. Fake browser, fake loopback, fake Google HTTP;
temp secrets.env / backup dir only (the real sender/secrets.env and secrets-backup/ are never touched)."""
import base64
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "deploy"))
import gmail_oauth_setup as OS  # noqa: E402
import gmail_api as G  # noqa: E402

ACCOUNT = "mnmwebsitesforyou@gmail.com"
CLIENT_ID = "fake-desktop-client-77.apps.googleusercontent.com"
CLIENT_SECRET = "FAKE-CLIENT-SECRET-r4t5y6"
AUTH_CODE = "4/FAKE-AUTH-CODE-u7i8o9"
ACCESS = "ya29.FAKE-ACCESS-p0o9i8"
REFRESH = "1//FAKE-REFRESH-l1k2j3"
SECRET_STRINGS = (CLIENT_SECRET, AUTH_CODE, ACCESS, REFRESH)
BOTH = " ".join(OS.SCOPES)
REDIRECT = "http://127.0.0.1:54321/"
EXISTING = b"# sender secrets (fake)\nMNM_SMTP_PASSWORD_A_X_COM=zoho-one\nMNM_SMTP_PASSWORD_B_X_COM=\"zoho two\"\n"


class Resp:
    def __init__(self, status, body):
        self.status, self.body = status, json.dumps(body).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeGoogle:
    def __init__(self, token=None, profile=ACCOUNT):
        self.calls = []
        self.token = token or {"access_token": ACCESS, "refresh_token": REFRESH, "scope": BOTH, "expires_in": 3599,
                               "token_type": "Bearer"}
        self.profile = profile

    def __call__(self, req, timeout=0):
        self.calls.append((req.get_method(), req.full_url, req.data, dict(req.header_items())))
        if req.full_url == G.TOKEN_URL:
            return Resp(200, self.token)
        if req.full_url == G.API + "/users/me/profile":
            return Resp(200, {"emailAddress": self.profile})
        raise urllib.error.HTTPError(req.full_url, 404, "nope", {}, io.BytesIO(b"{}"))

    def exchange_body(self):
        posts = [c for c in self.calls if c[1] == G.TOKEN_URL]
        return urllib.parse.parse_qs(posts[0][2].decode()) if posts else None


class FakeBrowser:
    """Plays Google + the user: reads the printed sign-in URL and answers on the 'loopback' with code + state."""

    def __init__(self, out, state=None, error=None, answer=True):
        self.out, self.state, self.error, self.answer = out, state, error, answer
        self.opened = []

    def open(self, url):
        self.opened.append(url)

    def auth_url(self):
        return next(ln for ln in self.out if ln.startswith("https://accounts.google.com/"))

    def auth_params(self):
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.auth_url()).query).items()}

    def query(self):
        p = self.auth_params()
        if self.error:
            return urllib.parse.urlencode({"error": self.error, "state": p["state"]})
        return urllib.parse.urlencode({"code": AUTH_CODE, "state": self.state or p["state"], "scope": BOTH})

    def listener(self):
        return REDIRECT, (lambda timeout: self.query() if self.answer else None)


class SetupCase(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="mnm-oauth-")
        self.client = os.path.join(self.d, "client.json")
        self.write_client({"installed": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                                         "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                                         "token_uri": "https://oauth2.googleapis.com/token",
                                         "redirect_uris": ["http://localhost"]}})
        self.secrets = os.path.join(self.d, "secrets.env")
        self.backups = os.path.join(self.d, "secrets-backup")
        self.set_secrets(EXISTING)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def write_client(self, obj, mode=0o600):
        with open(self.client, "w") as fh:
            json.dump(obj, fh)
        os.chmod(self.client, mode)

    def set_secrets(self, data):
        with open(self.secrets, "wb") as fh:
            fh.write(data)
        os.chmod(self.secrets, 0o600)

    def secrets_bytes(self):
        with open(self.secrets, "rb") as fh:
            return fh.read()

    def run_setup(self, *extra, google=None, browser=None, paste=None):
        out = []
        google = google or FakeGoogle()
        browser = browser or FakeBrowser(out)
        browser.out = out
        argv = ["--client-json", self.client, "--secrets", self.secrets, "--backup-dir", self.backups] + list(extra)
        try:
            OS.run(argv, opener=google, start_listener=browser.listener, open_browser=browser.open,
                   read_paste=paste, out=out.append, now=datetime(2026, 12, 3, 12, 0, 0))
            err = None
        except SystemExit as e:
            err = str(e)
        self.assertNoSecrets("\n".join(out) + "\n" + (err or ""))
        return out, err, google, browser

    def assertNoSecrets(self, text):
        for s in SECRET_STRINGS:
            self.assertNotIn(s, text)

    def backups_list(self):
        return sorted(os.listdir(self.backups)) if os.path.isdir(self.backups) else []

    def assertUnchanged(self):
        self.assertEqual(self.secrets_bytes(), EXISTING)
        self.assertEqual(self.backups_list(), [])


class Pkce(unittest.TestCase):
    def test_verifier_and_s256_challenge(self):
        v, c = OS.pkce_pair()
        self.assertTrue(43 <= len(v) <= 128)
        self.assertRegex(v, r"^[A-Za-z0-9._~-]+$")
        want = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=")
        self.assertEqual(c, want)
        self.assertNotEqual(OS.pkce_pair()[0], v)
        self.assertNotEqual(OS.new_state(), OS.new_state())
        self.assertGreaterEqual(len(OS.new_state()), 24)


class Flow(SetupCase):
    def test_happy_path_append_only(self):
        out, err, google, browser = self.run_setup()
        self.assertIsNone(err)
        p = browser.auth_params()
        self.assertEqual(p["scope"].split(), list(OS.SCOPES))           # exactly gmail.send + gmail.readonly
        self.assertEqual((p["access_type"], p["prompt"], p["response_type"]), ("offline", "consent", "code"))
        self.assertEqual((p["code_challenge_method"], p["login_hint"], p["redirect_uri"]), ("S256", ACCOUNT, REDIRECT))
        self.assertEqual(browser.opened, [browser.auth_url()])
        url_lines = [ln for ln in out if "://" in ln and "accounts.google.com" in ln]
        self.assertEqual(len(url_lines), 1)
        ex = google.exchange_body()                                     # PKCE: verifier matches the challenge
        self.assertEqual(ex["grant_type"], ["authorization_code"])
        self.assertEqual(ex["code"], [AUTH_CODE])
        self.assertEqual(ex["redirect_uri"], [REDIRECT])
        v = ex["code_verifier"][0]
        self.assertEqual(base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("="),
                         p["code_challenge"])
        self.assertEqual([c[1] for c in google.calls], [G.TOKEN_URL, G.API + "/users/me/profile"])
        data = self.secrets_bytes()
        self.assertTrue(data.startswith(EXISTING))                      # existing lines byte-for-byte
        self.assertEqual(data[len(EXISTING):], ("MNM_GMAIL_CLIENT_ID=%s\nMNM_GMAIL_CLIENT_SECRET=%s\n"
                                                "MNM_GMAIL_REFRESH_TOKEN=%s\n" % (CLIENT_ID, CLIENT_SECRET, REFRESH)).encode())
        self.assertEqual(stat.S_IMODE(os.stat(self.secrets).st_mode), 0o600)
        self.assertEqual(self.backups_list(), ["secrets.env.bak-20261203-120000"])
        bk = os.path.join(self.backups, "secrets.env.bak-20261203-120000")
        with open(bk, "rb") as fh:
            self.assertEqual(fh.read(), EXISTING)
        self.assertEqual(stat.S_IMODE(os.stat(bk).st_mode), 0o600)
        text = "\n".join(out)
        self.assertIn("MNM_GMAIL_CLIENT_ID, MNM_GMAIL_CLIENT_SECRET, MNM_GMAIL_REFRESH_TOKEN (values hidden)", text)
        self.assertIn("granted scopes: gmail.send, gmail.readonly", text)
        self.assertIn("  " + OS.NEXT_CMD, out)
        self.assertEqual(OS.NEXT_CMD, "python3 deploy/push_env_to_render.py --service-id srv-dc7ibn17lnhs73a9uojg "
                                      "--only MNM_GMAIL_CLIENT_ID --only MNM_GMAIL_CLIENT_SECRET "
                                      "--only MNM_GMAIL_REFRESH_TOKEN --deploy")

    def test_existing_file_without_trailing_newline_is_kept(self):
        self.set_secrets(EXISTING.rstrip(b"\n"))
        _, err, _, _ = self.run_setup()
        self.assertIsNone(err)
        data = self.secrets_bytes()
        self.assertTrue(data.startswith(EXISTING.rstrip(b"\n") + b"\nMNM_GMAIL_CLIENT_ID="))

    def test_no_secrets_file_yet_creates_0600_without_backup(self):
        os.remove(self.secrets)
        _, err, _, _ = self.run_setup()
        self.assertIsNone(err)
        self.assertEqual(stat.S_IMODE(os.stat(self.secrets).st_mode), 0o600)
        self.assertEqual(self.backups_list(), [])

    def test_no_browser_still_prints_url(self):
        out, err, _, browser = self.run_setup("--no-browser")
        self.assertIsNone(err)
        self.assertEqual(browser.opened, [])

    def test_wrong_state_rejected_before_any_token_call(self):
        out = []
        _, err, google, _ = self.run_setup(browser=FakeBrowser(out, state="forged-state"))
        self.assertIn("state mismatch", err)
        self.assertEqual(google.calls, [])
        self.assertUnchanged()

    def test_google_error_rejected(self):
        _, err, google, _ = self.run_setup(browser=FakeBrowser([], error="access_denied"))
        self.assertIn("access_denied", err)
        self.assertEqual(google.calls, [])
        self.assertUnchanged()

    def test_missing_refresh_token_rejected(self):
        g = FakeGoogle(token={"access_token": ACCESS, "scope": BOTH, "expires_in": 3599})
        _, err, _, _ = self.run_setup(google=g)
        self.assertIn("no refresh_token", err)
        self.assertUnchanged()

    def test_missing_scope_rejected(self):
        g = FakeGoogle(token={"access_token": ACCESS, "refresh_token": REFRESH, "scope": OS.SCOPES[0]})
        _, err, _, _ = self.run_setup(google=g)
        self.assertIn("gmail.readonly", err)
        self.assertNotIn("gmail.send,", err)
        self.assertUnchanged()

    def test_wrong_account_rejected(self):
        _, err, _, _ = self.run_setup(google=FakeGoogle(profile="michael.personal@gmail.com"))
        self.assertIn("refusing to save", err)
        self.assertNotIn("michael.personal", err)
        self.assertUnchanged()

    def test_login_hint_must_be_the_business_account(self):
        _, err, google, browser = self.run_setup("--login-hint", "michael.personal@gmail.com")
        self.assertIn("--login-hint must be", err)
        self.assertEqual((google.calls, browser.opened), ([], []))
        self.assertUnchanged()

    def test_timeout_without_redirect(self):
        _, err, google, _ = self.run_setup(browser=FakeBrowser([], answer=False))
        self.assertIn("no redirect received", err)
        self.assertEqual(google.calls, [])
        self.assertUnchanged()

    def test_paste_redirect_mode(self):
        out = []
        holder = {}

        def paste():
            p = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(
                next(ln for ln in out if ln.startswith("https://accounts.google.com/"))).query).items()}
            holder["redirect"] = p["redirect_uri"]
            return p["redirect_uri"] + "?" + urllib.parse.urlencode({"state": p["state"], "code": AUTH_CODE,
                                                                     "scope": BOTH})
        google = FakeGoogle()
        argv = ["--client-json", self.client, "--secrets", self.secrets, "--backup-dir", self.backups,
                "--paste-redirect", "--no-browser"]
        OS.run(argv, opener=google, start_listener=lambda: self.fail("no loopback in paste mode"),
               read_paste=paste, out=out.append, now=datetime(2026, 12, 3, 12, 0, 0))
        self.assertRegex(holder["redirect"], r"^http://127\.0\.0\.1:\d+/$")
        self.assertEqual(google.exchange_body()["redirect_uri"], [holder["redirect"]])
        self.assertIn(b"MNM_GMAIL_REFRESH_TOKEN=", self.secrets_bytes())
        self.assertNoSecrets("\n".join(out))


class SecretsFile(SetupCase):
    def test_refuses_when_gmail_keys_exist_before_any_browser_step(self):
        existing = EXISTING + b"MNM_GMAIL_CLIENT_ID=old-id\n"
        self.set_secrets(existing)
        _, err, google, browser = self.run_setup()
        self.assertIn("already in", err)
        self.assertIn("MNM_GMAIL_CLIENT_ID", err)
        self.assertIn("--replace-gmail", err)
        self.assertEqual((google.calls, browser.opened), ([], []))
        self.assertEqual(self.secrets_bytes(), existing)
        self.assertEqual(self.backups_list(), [])

    def test_replace_mode_only_touches_the_three_gmail_lines(self):
        before = (b"# head comment\r\nMNM_SMTP_PASSWORD_A_X_COM=zoho-one\r\nMNM_GMAIL_CLIENT_ID=old-id\n"
                  b"  # indented comment = not a key\nMNM_GMAIL_REFRESH_TOKEN=old-refresh\nOTHER_KEY='q v'\n"
                  b"MNM_GMAIL_CLIENT_ID=dup-old-id\nlast_line_no_newline=x")
        self.set_secrets(before)
        _, err, _, _ = self.run_setup("--replace-gmail")
        self.assertIsNone(err)
        after = self.secrets_bytes()
        self.assertEqual(after, (b"# head comment\r\nMNM_SMTP_PASSWORD_A_X_COM=zoho-one\r\n"
                                 b"MNM_GMAIL_CLIENT_ID=" + CLIENT_ID.encode() + b"\n"
                                 b"  # indented comment = not a key\n"
                                 b"MNM_GMAIL_REFRESH_TOKEN=" + REFRESH.encode() + b"\n"
                                 b"OTHER_KEY='q v'\nlast_line_no_newline=x\n"
                                 b"MNM_GMAIL_CLIENT_SECRET=" + CLIENT_SECRET.encode() + b"\n"))
        self.assertNotIn(b"old-id", after)
        self.assertNotIn(b"old-refresh", after)
        self.assertEqual(stat.S_IMODE(os.stat(self.secrets).st_mode), 0o600)
        bks = self.backups_list()
        self.assertEqual(len(bks), 1)
        with open(os.path.join(self.backups, bks[0]), "rb") as fh:
            self.assertEqual(fh.read(), before)
        self.assertFalse([f for f in os.listdir(self.d) if "tmp" in f])  # atomic rename left nothing behind

    def test_backup_is_never_overwritten(self):
        os.makedirs(self.backups)
        taken = os.path.join(self.backups, "secrets.env.bak-20261203-120000")
        with open(taken, "wb") as fh:
            fh.write(b"older backup")
        _, err, _, _ = self.run_setup()
        self.assertIsNone(err)
        with open(taken, "rb") as fh:
            self.assertEqual(fh.read(), b"older backup")
        self.assertEqual(self.backups_list(), ["secrets.env.bak-20261203-120000", "secrets.env.bak-20261203-120000-1"])

    def test_value_with_whitespace_is_refused(self):
        with self.assertRaises(SystemExit):
            OS.save_secrets(self.secrets, self.backups, {"MNM_GMAIL_CLIENT_ID": "a b", "MNM_GMAIL_CLIENT_SECRET": "s",
                                                         "MNM_GMAIL_REFRESH_TOKEN": "r"})
        self.assertUnchanged()


class ClientJson(SetupCase):
    def test_group_readable_client_file_refused_with_clear_message(self):
        os.chmod(self.client, 0o644)
        _, err, google, browser = self.run_setup()
        self.assertIn("chmod 600 %s" % self.client, err)
        self.assertIn("--fix-perms", err)
        self.assertEqual((google.calls, browser.opened), ([], []))
        self.assertEqual(stat.S_IMODE(os.stat(self.client).st_mode), 0o644)   # never tightened silently
        self.assertUnchanged()

    def test_fix_perms_tightens_and_continues(self):
        os.chmod(self.client, 0o644)
        out, err, _, _ = self.run_setup("--fix-perms")
        self.assertIsNone(err)
        self.assertEqual(stat.S_IMODE(os.stat(self.client).st_mode), 0o600)
        self.assertIn("tightened %s to chmod 600" % self.client, out)

    def test_web_client_accepted(self):
        self.write_client({"web": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}})
        _, err, google, _ = self.run_setup()
        self.assertIsNone(err)
        self.assertEqual(google.calls[0][1], G.TOKEN_URL)

    def test_non_google_token_endpoint_refused(self):
        self.write_client({"installed": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                                         "token_uri": "https://evil.example.com/token"}})
        _, err, google, _ = self.run_setup()
        self.assertIn("non-Google endpoint", err)
        self.assertEqual(google.calls, [])

    def test_not_a_client_file(self):
        self.write_client({"type": "service_account"})
        _, err, _, _ = self.run_setup()
        self.assertIn("not a Google OAuth client file", err)


class Loopback(unittest.TestCase):
    def test_real_loopback_receives_code_and_logs_nothing(self):
        """Local only: http.client straight to 127.0.0.1 (no proxy, nothing leaves the machine)."""
        import http.client
        import threading
        uri, wait = OS.start_loopback()
        self.assertRegex(uri, r"^http://127\.0\.0\.1:\d+/$")
        got = {}
        t = threading.Thread(target=lambda: got.setdefault("q", wait(10)))
        t.start()
        err = io.StringIO()
        old = sys.stderr
        sys.stderr = err
        try:
            conn = http.client.HTTPConnection("127.0.0.1", urllib.parse.urlsplit(uri).port, timeout=10)
            conn.request("GET", "/?code=%s&state=s1" % urllib.parse.quote(AUTH_CODE))
            page = conn.getresponse().read().decode()
            conn.close()
        finally:
            sys.stderr = old
        t.join(10)
        self.assertEqual(OS.parse_redirect(got["q"])["code"], AUTH_CODE)
        self.assertNotIn(AUTH_CODE, page + err.getvalue())


if __name__ == "__main__":
    unittest.main()
