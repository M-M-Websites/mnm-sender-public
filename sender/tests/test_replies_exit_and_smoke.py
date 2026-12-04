"""Final QA (2026-12-03, after go-live of the Gmail API inbox):
  * check_replies exit code: a transient error on ONE inbox (seen live: ConnectionRefusedError on a Zoho inbox) used to
    exit 0, so deploy/worker.py marked replies_done and that inbox waited until the next day. Now: results from the
    other inboxes are applied and remembered, then exit 2, and the worker retries (max 3 tries/day).
  * smoke_test with --only the Gmail inbox refuses any non-internal recipient before anything is built or sent.
No network (the only socket is a refused connect to 127.0.0.1), no email, fake credentials only."""
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from unittest import mock

from helpers import _dump, _load
import check_replies as R
import gmail_api as G
import test_gmail_api as T

HERE = os.path.dirname(os.path.abspath(__file__))
SENDER = os.path.dirname(HERE)
DEPLOY = os.path.join(os.path.dirname(SENDER), "deploy")
sys.path.insert(0, DEPLOY)
import relay_sync as RS  # noqa: E402
import smoke_test as ST  # noqa: E402
import worker as W  # noqa: E402

GMAIL = T.GMAIL
OK_INBOX, BAD_INBOX = "michael@getmnmwebsites.com", "team@trymnmwebsites.com"
ENV_PW = {"MNM_SMTP_PASSWORD_MICHAEL_GETMNMWEBSITES_COM": "zoho-fake-pw-1",
          "MNM_SMTP_PASSWORD_TEAM_TRYMNMWEBSITES_COM": "zoho-fake-pw-2"}


class Dir:
    def __init__(self, inboxes, **extra):
        self.d = tempfile.mkdtemp(prefix="mnm-final-")
        cfg = _load(os.path.join(SENDER, "config.example.json"))
        cfg["inboxes"] = inboxes
        cfg["paths"] = {k: os.path.join(self.d, os.path.basename(v)) for k, v in cfg["paths"].items()}
        cfg.update(extra)
        self.cfg = os.path.join(self.d, "config.json")
        _dump(cfg, self.cfg)
        with open(os.path.join(self.d, "suppression.csv"), "w") as fh:
            fh.write("email,reason,date\n")

    def p(self, name):
        return os.path.join(self.d, name)

    def suppressed(self):
        return {r["email"] for r in T.csv_rows(self.p("suppression.csv"))}

    def cleanup(self):
        shutil.rmtree(self.d, ignore_errors=True)


def run_main(argv, env=None):
    buf = io.StringIO()
    with T.clean_env(env or {}), redirect_stdout(buf):
        rc = R.main(argv)
    return rc, buf.getvalue()


class CheckRepliesExitCode(unittest.TestCase):
    def setUp(self):
        self.box = Dir([{"address": OK_INBOX}, {"address": BAD_INBOX}])

    def tearDown(self):
        self.box.cleanup()

    def fake_check_inbox(self, ib, secret, days, seen, cfg, our_sent, sent_by_mid, **kw):
        if ib["address"] == BAD_INBOX:
            raise ConnectionRefusedError(111, "Connection refused")
        seen.add("<dsn-1@mx.zoho.com>")
        return [{"kind": "hard_bounce", "email": "gone@shop.com", "detail": "DSN 5.1.1", "thread_to": "",
                 "inbox": ib["address"]}]

    def test_one_inbox_error_applies_the_rest_then_exits_2(self):
        with mock.patch.object(R, "check_inbox", self.fake_check_inbox):
            rc, out = run_main(["--config", self.box.cfg], ENV_PW)
        self.assertEqual(rc, 2)
        self.assertIn("ERROR %s: ConnectionRefusedError" % BAD_INBOX, out)
        self.assertIn("1 inbox(es) failed: %s - exit 2 so the worker retries" % BAD_INBOX, out)
        self.assertEqual(self.box.suppressed(), {"gone@shop.com"})                    # the OK inbox still counted
        self.assertEqual(_load(self.box.p("replies-state.json"))["seen"], ["<dsn-1@mx.zoho.com>"])
        for pw in ENV_PW.values():
            self.assertNotIn(pw, out)
        # the retry (same day) re-reads nothing twice and exits 0 once the inbox answers
        with mock.patch.object(R, "check_inbox", lambda ib, *a, **k: []):
            rc, out = run_main(["--config", self.box.cfg], ENV_PW)
        self.assertEqual(rc, 0)
        self.assertEqual(self.box.suppressed(), {"gone@shop.com"})

    def test_all_ok_or_skipped_for_no_credential_is_exit_0(self):
        with mock.patch.object(R, "check_inbox", lambda ib, *a, **k: []):
            self.assertEqual(run_main(["--config", self.box.cfg], ENV_PW)[0], 0)
        with mock.patch.object(R, "check_inbox", side_effect=AssertionError("no credential -> not checked")):
            rc, out = run_main(["--config", self.box.cfg])                           # no passwords at all
        self.assertEqual(rc, 0)
        self.assertIn("skip %s: no credential" % BAD_INBOX, out)

    def test_eml_mode_unaffected(self):
        eml = self.box.p("a.eml")
        with open(eml, "w") as fh:
            fh.write("From: o@s.com\nSubject: Re: hi\n\nyes please\n")
        self.assertEqual(run_main(["--config", self.box.cfg, "--eml", eml])[0], 0)

    def test_gmail_api_errors_exit_2_and_stay_safe(self):
        box = Dir([dict(T.GMAIL_API_INBOX)])
        try:
            for name, setup in (("soft 500", lambda f: setattr(f, "store", {"x": T.MAILBOX["a01-newsletter"]})
                                 or setattr(f, "network_down", True)),
                                ("invalid_grant", lambda f: setattr(f, "token", [(400, {"error": "invalid_grant"})]))):
                with self.subTest(case=name):
                    fake = T.FakeGoogle()
                    setup(fake)
                    with mock.patch.object(R, "gmail_client", lambda c: G.GmailClient(c, opener=fake)):
                        rc, out = run_main(["--config", box.cfg], T.CREDS)
                    self.assertEqual(rc, 2)
                    self.assertIn("ERROR %s:" % GMAIL, out)
                    for s in T.SECRETS:
                        self.assertNotIn(s, out)
            fake = T.FakeGoogle()
            with mock.patch.object(R, "gmail_client", lambda c: G.GmailClient(c, opener=fake)):
                self.assertEqual(run_main(["--config", box.cfg], T.CREDS)[0], 0)          # healthy -> 0
        finally:
            box.cleanup()

    def test_real_process_with_a_refused_local_imap_connection(self):
        """End to end as the worker runs it: subprocess, real imaplib, IMAP host 127.0.0.1 on a closed port
        (connection refused locally, nothing leaves the machine) next to an inbox that is skipped."""
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                                                   # nothing listens there now
        box = Dir([{"address": BAD_INBOX, "imap_host": "127.0.0.1", "imap_port": port},
                   {"address": "winston@getmnmwebsites.com"}])                       # no password -> skipped
        try:
            env = {k: v for k, v in os.environ.items() if not k.startswith(("MNM_SMTP_PASSWORD_", "MNM_GMAIL_"))}
            env.update(PYTHONDONTWRITEBYTECODE="1", MNM_SMTP_PASSWORD_TEAM_TRYMNMWEBSITES_COM="zoho-fake-pw-2")
            p = subprocess.run([sys.executable, os.path.join(SENDER, "check_replies.py"), "--config", box.cfg,
                                "--days", "2"], capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(p.returncode, 2, p.stdout[-300:] + p.stderr[-300:])
            self.assertIn("ERROR %s: ConnectionRefusedError" % BAD_INBOX, p.stdout)
            self.assertIn("skip winston@getmnmwebsites.com: no credential", p.stdout)
            self.assertNotIn("zoho-fake-pw-2", p.stdout + p.stderr)
            self.assertTrue(os.path.exists(box.p("replies-state.json")))            # state still written
        finally:
            box.cleanup()


class WorkerRetryContract(unittest.TestCase):
    """deploy/worker.py (unchanged): only rc == 0 sets replies_done; any other rc counts a try; max 3 tries/day."""
    CFG = {"worker": {"replies_et": "16:00"}, "skip_dates": []}

    def test_retry_states(self):
        now = datetime(2026, 12, 3, 16, 5, tzinfo=W.ET)
        self.assertTrue(W.replies_due(now, self.CFG, {}))
        for tries in (1, 2):                                    # after rc 2 once or twice: still due (retry)
            self.assertTrue(W.replies_due(now, self.CFG, {"replies_tries_2026-12-03": tries}))
        self.assertFalse(W.replies_due(now, self.CFG, {"replies_tries_2026-12-03": 3}))
        self.assertFalse(W.replies_due(now, self.CFG, {"replies_done": "2026-12-03", "replies_tries_2026-12-03": 1}))

    def test_worker_marks_done_only_on_exit_0(self):
        with open(os.path.join(DEPLOY, "worker.py")) as fh:
            src = fh.read()
        block = src[src.index('rc = run_child(args, "check_replies.py"'):]
        block = block[:block.index("save_json(state_path, wstate)")]
        self.assertRegex(block, r"if rc == 0:\s*\n\s*wstate\[\"replies_done\"\] = today\s*\n\s*else:\s*\n\s*k = \"replies_tries_\"")


class SmokeOnlyGmail(unittest.TestCase):
    def setUp(self):
        self.sb = T.api_sandbox(n_smtp=1)

    def tearDown(self):
        self.sb.cleanup()

    def smoke(self, to, *extra):
        fake, buf = T.FakeGoogle(), io.StringIO()
        with T.with_creds(), mock.patch("urllib.request.urlopen", fake), \
                mock.patch("smtplib.SMTP", side_effect=AssertionError("no SMTP for the Gmail inbox")), redirect_stdout(buf):
            try:
                rc = ST.main(["--config", self.sb.cfg_path, "--to", to, "--only", GMAIL, "--pause", "0"] + list(extra))
            except SystemExit as e:
                rc = e
        return rc, fake, buf.getvalue()

    def test_non_internal_recipients_refused_before_any_http(self):
        for to in ("lead@customer.com", "owner@gmail.com", "mnmwebsitesforyou@googlemail.com",
                   "someone+mnmwebsitesforyou@gmail.com", "mnmwebsitesforyou@gmail.com.evil.com",
                   "michael@getmnmwebsites.com.evil.com", "michael@sub.getmnmwebsites.com", "", "not-an-address"):
            with self.subTest(to=to):
                rc, fake, out = self.smoke(to)
                self.assertIsInstance(rc, SystemExit)
                self.assertIn("refusing", str(rc))
                self.assertEqual(fake.calls, [])

    def test_internal_recipients_go_through_the_gmail_api(self):
        for to in ("michael@getmnmwebsites.com", "MNMWebsitesForYou@gmail.com", "mnmwebsitesforyou+t1@gmail.com"):
            with self.subTest(to=to):
                rc, fake, out = self.smoke(to)
                self.assertEqual(rc, 0)
                self.assertEqual(len(fake.sent_raw), 1)
                self.assertIn("sent (gmail id 18c0ffee0001)", out)

    def test_bounce_probe_stays_internal(self):
        rc, fake, out = self.smoke("michael@getmnmwebsites.com", "--bounce")
        self.assertEqual(len(fake.sent_raw), 2)
        tos = [T.message_from_bytes(G.b64url_decode(r), policy=T.policy.default)["To"] for r in fake.sent_raw]
        self.assertTrue(all(RS.is_internal(t) for t in tos), tos)

    def test_relay_command_refuses_non_internal_with_only_gmail(self):
        d = tempfile.mkdtemp(prefix="mnm-relay-")
        try:
            calls = []
            ws = RS.WorkerSync(relay=None, data_dir=d, cfg_path=self.sb.cfg_path, mode="live", log=lambda *_: None,
                               run_child=lambda args: calls.append(args) or (0, "ok"))
            res = ws.run_cmd({"cmd": "smoke_test", "to": "lead@customer.com", "only": GMAIL})
            self.assertIn("refused", str(res["rc"]))
            self.assertEqual(calls, [])
            res = ws.run_cmd({"cmd": "smoke_test", "to": "michael@getmnmwebsites.com", "only": GMAIL})
            self.assertEqual(res["rc"], 0)
            self.assertIn("--only", calls[0])
            self.assertEqual(calls[0][calls[0].index("--only") + 1], GMAIL)
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
