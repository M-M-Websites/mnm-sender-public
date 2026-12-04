"""Tests for the Render deployment helpers in ../deploy (no network, no email, no real credentials)."""
import io
import json
import os
import re
import stat
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))          # repo root (or /workspace/mnm-outreach)
DEPLOY = os.path.join(ROOT, "deploy")
sys.path.insert(0, DEPLOY)

import worker as W            # noqa: E402
import seed_disk as SD        # noqa: E402
import check_logins as CL     # noqa: E402
import push_env_to_render as PE  # noqa: E402

ET = ZoneInfo("America/New_York")
SECRET = "S3cr3t-Pa55word-XYZ"


def et(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=ET)


CFG = {"skip_dates": ["2026-12-25"], "worker": {"window_et": ["09:00", "17:00"], "replies_et": "16:00"}}


class Window(unittest.TestCase):
    def test_weekday_window(self):
        self.assertTrue(W.in_send_window(et(2026, 12, 2, 9, 0), CFG))      # Wed 9:00
        self.assertTrue(W.in_send_window(et(2026, 12, 2, 16, 59), CFG))
        self.assertFalse(W.in_send_window(et(2026, 12, 2, 8, 59), CFG))
        self.assertFalse(W.in_send_window(et(2026, 12, 2, 17, 0), CFG))

    def test_weekend_and_skip_dates(self):
        self.assertFalse(W.in_send_window(et(2026, 12, 5, 11), CFG))      # Saturday
        self.assertFalse(W.in_send_window(et(2026, 12, 6, 11), CFG))      # Sunday
        self.assertFalse(W.in_send_window(et(2026, 12, 25, 11), CFG))     # skip date (Friday)

    def test_dst_is_handled_by_zoneinfo(self):
        # 9:00 ET is inside the window in both EST (Dec) and EDT (Jul)
        self.assertTrue(W.in_send_window(et(2026, 7, 1, 9, 0), CFG))
        self.assertTrue(W.in_send_window(et(2026, 12, 2, 9, 0), CFG))

    def test_replies_once_per_day_after_4pm(self):
        self.assertFalse(W.replies_due(et(2026, 12, 2, 15, 59), CFG, {}))
        self.assertTrue(W.replies_due(et(2026, 12, 2, 16, 0), CFG, {}))
        self.assertFalse(W.replies_due(et(2026, 12, 2, 16, 30), CFG, {"replies_done": "2026-12-02"}))
        self.assertTrue(W.replies_due(et(2026, 12, 3, 16, 0), CFG, {"replies_done": "2026-12-02"}))
        self.assertFalse(W.replies_due(et(2026, 12, 2, 16, 30), CFG, {"replies_tries_2026-12-02": 3}))
        self.assertFalse(W.replies_due(et(2026, 12, 5, 16, 30), CFG, {}))  # weekend

    def test_count_creds_reports_only_a_count(self):
        cfg = {"inboxes": [{"address": "a@x.com"}, {"address": "b@x.com", "enabled": False}]}
        os.environ.pop("MNM_SMTP_PASSWORD_A_X_COM", None)
        self.assertEqual(W.count_creds(cfg), 0)
        os.environ["MNM_SMTP_PASSWORD_A_X_COM"] = SECRET
        try:
            self.assertEqual(W.count_creds(cfg), 1)
        finally:
            del os.environ["MNM_SMTP_PASSWORD_A_X_COM"]


def make_tar(path, members):
    with tarfile.open(path, "w:gz") as tf:
        for name, data in members:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))


class Seed(unittest.TestCase):
    def test_seeds_allowed_files_0600_and_deletes_tarball(self):
        with tempfile.TemporaryDirectory() as d:
            tgz = os.path.join(d, "incoming", "seed.tgz")
            os.makedirs(os.path.dirname(tgz))
            make_tar(tgz, [("leads.csv", b"email\n"), ("queue.json", b"[]"), ("suppression.csv", b"email,reason,date\n")])
            msgs = []
            self.assertTrue(SD.seed_if_needed(d, log=msgs.append))
            for f in ("leads.csv", "queue.json", "suppression.csv"):
                p = os.path.join(d, f)
                self.assertTrue(os.path.exists(p))
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            self.assertFalse(os.path.exists(tgz))
            self.assertTrue(all("email" not in m or "bytes" in m for m in msgs))  # names/sizes only

    def test_noop_when_already_seeded(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "leads.csv"), "w") as fh:
                fh.write("keep")
            tgz = os.path.join(d, "incoming", "seed.tgz")
            os.makedirs(os.path.dirname(tgz))
            make_tar(tgz, [("leads.csv", b"overwrite")])
            self.assertFalse(SD.seed_if_needed(d, log=lambda m: None))
            self.assertEqual(open(os.path.join(d, "leads.csv")).read(), "keep")
            self.assertTrue(os.path.exists(tgz))

    def test_rejects_paths_and_unlisted_members(self):
        for bad in ("../evil.csv", "/etc/passwd", "secrets.env", "sub/leads.csv", "config.json"):
            with tempfile.TemporaryDirectory() as d:
                tgz = os.path.join(d, "seed.tgz")
                make_tar(tgz, [("leads.csv", b"x"), (bad, b"y")])
                with self.assertRaises(ValueError):
                    SD.seed(tgz, d, log=lambda m: None)
                self.assertFalse(os.path.exists(os.path.join(d, "leads.csv")))   # nothing written


class FakeSMTP:
    fail_for = set()
    log = []

    def __init__(self, host, port, timeout=0):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        pass

    def starttls(self, context=None):
        FakeSMTP.log.append(("starttls", self.host, self.port))

    def login(self, u, p):
        FakeSMTP.log.append(("login", u))
        if u in FakeSMTP.fail_for:
            import smtplib
            raise smtplib.SMTPAuthenticationError(535, ("bad creds " + p).encode())

    def sendmail(self, *a, **k):  # must never be called
        raise AssertionError("login check must not send mail")

    send_message = sendmail


class FakeIMAP:
    fail_for = set()

    def __init__(self, host, port, timeout=0):
        self.host, self.port = host, port

    def login(self, u, p):
        if u in FakeIMAP.fail_for:
            import imaplib
            raise imaplib.IMAP4.error("LOGIN failed " + p)

    def logout(self):
        pass


class Logins(unittest.TestCase):
    CFG = {"smtp_host": "smtppro.zoho.com", "smtp_port": 587, "imap_host": "imappro.zoho.com", "imap_port": 993,
           "inboxes": [{"address": "a@x.com"}, {"address": "b@x.com"}, {"address": "c@x.com"},
                       {"address": "off@x.com", "enabled": False}]}

    def run_checks(self, secrets):
        out = []
        ok = CL.run(self.CFG, secrets, smtp_cls=FakeSMTP, imap_cls=FakeIMAP, out=out.append, pause=0)
        return ok, "\n".join(out)

    def setUp(self):
        FakeSMTP.fail_for, FakeIMAP.fail_for, FakeSMTP.log = set(), set(), []

    def test_all_ok_prints_ok_only(self):
        ok, text = self.run_checks({"MNM_SMTP_PASSWORD_A_X_COM": SECRET, "MNM_SMTP_PASSWORD_B_X_COM": SECRET,
                                    "MNM_SMTP_PASSWORD_C_X_COM": SECRET})
        self.assertTrue(ok)
        self.assertEqual(text.count("smtp=ok imap=ok"), 3)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("off@x.com", text)                      # disabled inbox skipped
        self.assertIn(("starttls", "smtppro.zoho.com", 587), FakeSMTP.log)

    def test_failures_report_class_and_code_never_the_password(self):
        FakeSMTP.fail_for = {"b@x.com"}
        FakeIMAP.fail_for = {"c@x.com"}
        ok, text = self.run_checks({"MNM_SMTP_PASSWORD_A_X_COM": SECRET, "MNM_SMTP_PASSWORD_B_X_COM": SECRET,
                                    "MNM_SMTP_PASSWORD_C_X_COM": SECRET})
        self.assertFalse(ok)
        self.assertIn("smtp=FAIL(SMTPAuthenticationError 535)", text)
        self.assertIn("imap=FAIL(error)", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("bad creds", text)

    def test_missing_credential_is_a_failure(self):
        ok, text = self.run_checks({"MNM_SMTP_PASSWORD_A_X_COM": SECRET})
        self.assertFalse(ok)
        self.assertIn("no credential", text)


class FakeResp:
    def __init__(self, status):
        self.status = status

    def read(self):
        return b'{"value": "' + SECRET.encode() + b'"}'

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class PushEnv(unittest.TestCase):
    def test_only_password_keys_each_put_once_and_nothing_printed(self):
        calls, out = [], []

        def opener(req, timeout=0):
            calls.append((req.get_method(), req.full_url, json.loads(req.data or b"{}"),
                          req.get_header("Authorization")))
            return FakeResp(200)
        with tempfile.TemporaryDirectory() as d:
            sec = os.path.join(d, "secrets.env")
            with open(sec, "w") as fh:
                fh.write("# c\nMNM_SMTP_PASSWORD_A_X_COM=%s\nMNM_SMTP_PASSWORD_B_X_COM=\"%s\"\nOTHER=zzz\n" % (SECRET, SECRET))
            pw = PE.read_pw_vars(sec)
            self.assertEqual(set(pw), {"MNM_SMTP_PASSWORD_A_X_COM", "MNM_SMTP_PASSWORD_B_X_COM"})
            ok = PE.push("srv-abc", "rnd_APIKEY", pw, deploy=True, opener=opener, out=out.append, pause=0)
        self.assertTrue(ok)
        puts = [c for c in calls if c[0] == "PUT"]
        self.assertEqual(len(puts), 2)
        self.assertTrue(all(c[1].startswith("https://api.render.com/v1/services/srv-abc/env-vars/MNM_SMTP_PASSWORD_") for c in puts))
        self.assertEqual(calls[-1][:2], ("POST", "https://api.render.com/v1/services/srv-abc/deploys"))
        self.assertTrue(all(c[3] == "Bearer rnd_APIKEY" for c in calls))
        text = "\n".join(out)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("rnd_APIKEY", text)
        self.assertIn("MNM_SMTP_PASSWORD_A_X_COM ok", text)

    def test_http_error_prints_status_only_and_skips_deploy(self):
        calls, out = [], []

        def opener(req, timeout=0):
            calls.append(req.get_method())
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(SECRET.encode()))
        ok = PE.push("srv-abc", "k", {"MNM_SMTP_PASSWORD_A_X_COM": SECRET}, deploy=True,
                     opener=opener, out=out.append, pause=0)
        self.assertFalse(ok)
        self.assertEqual(calls, ["PUT"])
        self.assertIn("FAIL (HTTP 401)", "\n".join(out))
        self.assertNotIn(SECRET, "\n".join(out))

    def test_key_file_must_be_private(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "render_api_key")
            with open(p, "w") as fh:
                fh.write("rnd_x")
            os.chmod(p, 0o644)
            with self.assertRaises(SystemExit):
                PE.read_api_key(p)
            os.chmod(p, 0o600)
            self.assertEqual(PE.read_api_key(p), "rnd_x")


def _find(*names):
    for n in names:
        if os.path.exists(n):
            return n
    raise AssertionError("missing %s" % (names,))


class Blueprint(unittest.TestCase):
    def setUp(self):
        with open(_find(os.path.join(ROOT, "render.yaml"), os.path.join(DEPLOY, "render.yaml"))) as fh:
            self.yaml = fh.read()
        with open(os.path.join(DEPLOY, "config.render.json")) as fh:
            self.cfg = json.load(fh)

    def test_every_password_key_is_declared_sync_false_without_a_value(self):
        # 2026-12-03: the business Gmail moved from an SMTP app password to the Gmail API (OAuth), so the expected
        # keys are 9 Zoho SMTP passwords + the 3 MNM_GMAIL_* OAuth values (was 10 SMTP passwords).
        smtp = [i for i in self.cfg["inboxes"] if (i.get("transport") or "smtp") == "smtp"]
        want = ["MNM_SMTP_PASSWORD_" + re.sub(r"[^A-Z0-9]", "_", i["address"].upper()) for i in smtp]
        self.assertEqual(len(want), 9)
        self.assertEqual([i["address"] for i in self.cfg["inboxes"] if i not in smtp], ["mnmwebsitesforyou@gmail.com"])
        want += ["MNM_GMAIL_CLIENT_ID", "MNM_GMAIL_CLIENT_SECRET", "MNM_GMAIL_REFRESH_TOKEN"]
        self.assertEqual(len(want), 12)
        for k in want:
            self.assertRegex(self.yaml, r"- key: %s\n\s+sync: false\n" % k)
        self.assertNotIn("MNM_SMTP_PASSWORD_MNMWEBSITESFORYOU_GMAIL_COM", self.yaml)  # obsolete, never had a value
        # no password / OAuth env var has a hard-coded value
        self.assertIsNone(re.search(r"MNM_SMTP_PASSWORD_\w+\n\s+value:", self.yaml))
        self.assertIsNone(re.search(r"MNM_GMAIL_\w+\n\s+value:", self.yaml))

    def test_service_shape(self):
        for s in ("type: worker", "runtime: python", "plan: 0.5c-512mb", "mountPath: /var/data", "sizeGB: 1",
                  "startCommand: python deploy/worker.py", "key: MNM_MODE\n        value: dry-run"):
            self.assertIn(s, self.yaml)
        self.assertRegex(self.yaml, r"region: (ohio|virginia)")

    def test_config_is_safe_and_points_at_the_disk(self):
        # live_enabled was switched on at go-live (Michael, 2026-12-01). It is only half the gate:
        # the blueprint default MNM_MODE stays dry-run (test_service_shape), and live needs an address.
        self.assertIsInstance(self.cfg["live_enabled"], bool)
        if self.cfg["live_enabled"]:
            self.assertTrue(self.cfg["mailing_address"].strip())
            self.assertLessEqual(self.cfg["daily_total_cap"], 280)  # 9 Zoho x 30 + Gmail x 10 (was 270 for 9)
            self.assertTrue(all(i["start_date"] >= "2026-12-01" for i in self.cfg["inboxes"]))
        self.assertEqual(self.cfg["ramp"]["start"], 5)
        self.assertNotIn("{MAILING_ADDRESS}", self.cfg["mailing_address"])
        self.assertTrue(all(v.startswith("/var/data/") for v in self.cfg["paths"].values()))
        self.assertEqual((self.cfg["smtp_host"], self.cfg["smtp_port"]), ("smtppro.zoho.com", 587))
        self.assertEqual((self.cfg["imap_host"], self.cfg["imap_port"]), ("imappro.zoho.com", 993))
        # no credential fields anywhere in the committed config (the _comment text is ignored)
        def keys(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    yield k
                    yield from keys(v)
            elif isinstance(o, list):
                for v in o:
                    yield from keys(v)
        bad = [k for k in keys({k: v for k, v in self.cfg.items() if k != "_comment"})
               if "password" in k.lower() or k.lower() in ("secret", "token", "api_key")]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
