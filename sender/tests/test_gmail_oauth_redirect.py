"""Regression (real OAuth run, 2026-12-03): Google's redirect query carries UNENCODED URLs
(iss=https://accounts.google.com, scope=https://www.googleapis.com/auth/...), so a bare query was mistaken for a full
URL and the state was lost ("state mismatch"). These tests pin the start-anchored parsing for the loopback receiver
and the paste path. Fake code/state/tokens only; the only real socket is 127.0.0.1 (nothing leaves the machine)."""
import base64
import os
import socket
import sys
import threading
import time
import unittest
import urllib.parse

import test_gmail_oauth_setup as U
import gmail_api as G

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "deploy"))
import gmail_oauth_setup as OS  # noqa: E402

CODE = "4/0AFAKEcode-redacted_123"
SCOPE_RAW = "https://www.googleapis.com/auth/gmail.readonly%20https://www.googleapis.com/auth/gmail.send"


def real_query(state, code=CODE, iss="https://accounts.google.com"):
    """Exactly the shape Google sent in the real run (unencoded "://" and "/" in values)."""
    parts = ["state=%s" % state]
    if iss is not None:
        parts.append("iss=%s" % iss)
    if code is not None:
        parts.append("code=%s" % code)
    parts.append("scope=%s" % SCOPE_RAW)
    return "&".join(parts)


class ParseRedirect(unittest.TestCase):
    def check(self, text, state="St4te-x_Y"):
        p = OS.parse_redirect(text)
        self.assertEqual(p["state"], state, text)
        self.assertEqual(p["code"], CODE, text)
        return p

    def test_bare_real_query(self):
        p = self.check(real_query("St4te-x_Y"))
        self.assertEqual(p["iss"], "https://accounts.google.com")
        self.assertEqual(p["scope"].split(), ["https://www.googleapis.com/auth/gmail.readonly",
                                              "https://www.googleapis.com/auth/gmail.send"])

    def test_every_input_shape(self):
        q = real_query("St4te-x_Y")
        enc = urllib.parse.urlencode({"state": "St4te-x_Y", "iss": "https://accounts.google.com", "code": CODE,
                                      "scope": " ".join(OS.SCOPES)})
        for text in ("?" + q, "/?" + q, "http://127.0.0.1:54321/?" + q, "https://127.0.0.1:54321/?" + q,
                     "127.0.0.1:54321/?" + q, "http://127.0.0.1:54321/cb?" + q + "#frag", q + "#",
                     "  '" + q + "'  ", '"http://127.0.0.1:54321/?' + q + '"', "<http://127.0.0.1:54321/?" + q + ">",
                     "http://127.0.0.1:54321/?" + q[:40] + "\n" + q[40:], enc, "?" + enc,
                     "http://127.0.0.1:54321/?" + enc):
            with self.subTest(text=text[:60]):
                self.check(text)

    def test_question_mark_inside_a_value(self):
        p = OS.parse_redirect("state=S1&code=4/0Aab?cd&iss=https://accounts.google.com&hd=https://x.y/?z=1")
        self.assertEqual((p["state"], p["code"], p["hd"]), ("S1", "4/0Aab?cd", "https://x.y/?z=1"))
        with self.assertRaises(SystemExit):      # an issuer that is not exactly Google's is refused
            OS.parse_redirect("state=S1&code=4/0Aab&iss=https://accounts.google.com/?x")

    def test_error_missing_code_and_issuer(self):
        with self.assertRaises(SystemExit) as cm:
            OS.parse_redirect("error=access_denied&state=S1&iss=https://accounts.google.com")
        self.assertIn("access_denied", str(cm.exception))
        p = OS.parse_redirect(real_query("S1", code=None))
        self.assertNotIn("code", p)
        with self.assertRaises(SystemExit) as cm:
            OS.parse_redirect(real_query("S1", iss="https://evil.example.com"))
        self.assertIn("unexpected issuer", str(cm.exception))
        self.assertEqual(OS.parse_redirect(real_query("S1", iss="https://accounts.google.com/"))["state"], "S1")
        self.assertNotIn("iss", OS.parse_redirect(real_query("S1", iss=None)))   # iss is optional


class RealShapeBrowser(U.FakeBrowser):
    """Answers with Google's real, unencoded query shape (state from the printed URL unless overridden)."""

    def __init__(self, out, state=None, code=CODE, iss="https://accounts.google.com", error=None, answer=True):
        super().__init__(out, state=state, error=error, answer=answer)
        self.code, self.iss = code, iss

    def query(self):
        st = self.state or self.auth_params()["state"]
        if self.error:
            return "error=%s&state=%s&iss=https://accounts.google.com" % (self.error, st)
        return real_query(st, code=self.code, iss=self.iss)


class FlowRealShape(U.SetupCase):
    def test_loopback_path_with_real_query_saves(self):
        out, err, google, _ = self.run_setup(browser=RealShapeBrowser([]))
        self.assertIsNone(err)
        self.assertEqual(google.exchange_body()["code"], [CODE])
        self.assertTrue(self.secrets_bytes().startswith(U.EXISTING))
        self.assertIn(b"MNM_GMAIL_REFRESH_TOKEN=", self.secrets_bytes())

    def test_paste_path_with_bare_and_prefixed_query(self):
        for prefix in ("", "?", "/?"):
            with self.subTest(prefix=prefix):
                self.set_secrets(U.EXISTING)
                out = []

                def paste():
                    url = next(ln for ln in out if ln.startswith("https://accounts.google.com/"))
                    st = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
                    return prefix + real_query(st)
                google = U.FakeGoogle()
                OS.run(["--client-json", self.client, "--secrets", self.secrets, "--backup-dir", self.backups,
                        "--paste-redirect", "--no-browser"], opener=google, read_paste=paste, out=out.append,
                       start_listener=lambda: self.fail("no loopback in paste mode"))
                self.assertEqual(google.exchange_body()["code"], [CODE])
                self.assertIn(b"MNM_GMAIL_CLIENT_ID=", self.secrets_bytes())
                self.assertNoSecrets("\n".join(out))

    def test_wrong_state_error_missing_code_bad_issuer_still_rejected(self):
        for browser, msg in ((RealShapeBrowser([], state="forged"), "state mismatch"),
                             (RealShapeBrowser([], error="access_denied"), "access_denied"),
                             (RealShapeBrowser([], code=None), "no authorization code"),
                             (RealShapeBrowser([], iss="https://evil.example.com"), "unexpected issuer")):
            with self.subTest(msg=msg):
                _, err, google, _ = self.run_setup(browser=browser)
                self.assertIn(msg, err)
                self.assertEqual(google.calls, [])
                self.assertUnchanged()


class RealReceiver(U.SetupCase):
    """The real 127.0.0.1 receiver with raw request lines exactly as a browser sends Google's redirect."""

    @staticmethod
    def raw_get(port, target):
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.sendall(("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nConnection: close\r\n\r\n" % (target, port)).encode())
        try:
            while s.recv(4096):
                pass
        except OSError:
            pass
        s.close()

    def test_receiver_parses_unencoded_query_and_ignores_noise(self):
        uri, wait = OS.start_loopback(idle_timeout=1)
        port = urllib.parse.urlsplit(uri).port
        got = {}
        t = threading.Thread(target=lambda: got.setdefault("q", wait(15)))
        t.start()
        self.raw_get(port, "/favicon.ico")                          # browser noise: no code -> ignored
        self.raw_get(port, "/?x=code%3D1&y=error_page")             # "code="/"error" only as substrings -> ignored
        self.raw_get(port, "/?" + real_query("S-loop"))
        t.join(15)
        self.assertFalse(t.is_alive())
        p = OS.parse_redirect(got["q"])
        self.assertEqual((p["state"], p["code"], p["iss"]), ("S-loop", CODE, "https://accounts.google.com"))

    def test_full_flow_through_the_real_receiver(self):
        """run() with the REAL loopback server: the 'browser' sends Google's unencoded redirect to it."""
        out = []

        def open_browser(url):
            p = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
            port = urllib.parse.urlsplit(p["redirect_uri"]).port

            def later():
                time.sleep(0.2)
                self.raw_get(port, "/?" + real_query(p["state"]))
            threading.Thread(target=later, daemon=True).start()
        google = U.FakeGoogle()
        OS.run(["--client-json", self.client, "--secrets", self.secrets, "--backup-dir", self.backups,
                "--timeout", "15"], opener=google, start_listener=lambda: OS.start_loopback(idle_timeout=1),
               open_browser=open_browser, out=out.append)
        self.assertEqual(google.exchange_body()["code"], [CODE])
        self.assertRegex(google.exchange_body()["redirect_uri"][0], r"^http://127\.0\.0\.1:\d+/$")
        self.assertTrue(self.secrets_bytes().startswith(U.EXISTING))
        self.assertIn(b"MNM_GMAIL_REFRESH_TOKEN=", self.secrets_bytes())
        self.assertNoSecrets("\n".join(out))


class TolerantGoogleFormats(unittest.TestCase):
    def test_granted_scope_variants(self):
        both = set(OS.SCOPES)
        for scope in (" ".join(OS.SCOPES), "+".join(OS.SCOPES), ",".join(OS.SCOPES), "%20".join(OS.SCOPES),
                      urllib.parse.quote(" ".join(OS.SCOPES)), list(OS.SCOPES), " ".join(s + "/" for s in OS.SCOPES),
                      "openid " + " ".join(OS.SCOPES)):
            with self.subTest(scope=str(scope)[:50]):
                self.assertTrue(both <= OS.granted_scopes(scope))
                self.assertEqual(OS.check_tokens({"refresh_token": "r", "scope": scope}), ["gmail.send", "gmail.readonly"])
        self.assertEqual(OS.granted_scopes(None), set())
        for scope in (None, "", OS.SCOPES[0], "https://www.googleapis.com/auth/gmail.readonly.extra"):
            with self.subTest(scope=scope), self.assertRaises(SystemExit):
                OS.check_tokens({"refresh_token": "r", "scope": scope})

    def test_raw_message_base64_variants(self):
        raw = b"Message-ID: <a@b>\r\nSubject: t\r\n\r\nbody with ?/+ chars \xff\xfe\n"
        url = base64.urlsafe_b64encode(raw).decode()
        std = base64.b64encode(raw).decode()
        for s in (url, url.rstrip("="), url[:20] + "\n" + url[20:], " " + url + "\r\n", std, std.rstrip("=")):
            with self.subTest(s=s[:20]):
                self.assertEqual(G.b64url_decode(s), raw)


if __name__ == "__main__":
    unittest.main()
