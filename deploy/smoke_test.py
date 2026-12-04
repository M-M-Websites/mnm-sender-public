#!/usr/bin/env python3
"""Internal end-to-end smoke test: one real email from each sending inbox to OUR OWN address.

    python3 deploy/smoke_test.py --config /var/data/config.json --to mnmwebsitesforyou@gmail.com [--tag t1]
    python3 deploy/smoke_test.py ... --bounce      # also one message to a made-up address at one of
                                                   # OUR domains, to exercise the bounce path
    python3 deploy/smoke_test.py ... --only michael@getmnmwebsites.com

* Refuses any recipient that is not mnmwebsitesforyou@gmail.com or an address at our three
  sending domains. It can never email a lead.
* Uses the same message builder as send.py (From, Reply-To, List-Unsubscribe, footer), so the
  headers match real sends. Subject is tagged "[M&M internal test ...]".
* Does not touch queue-v2.json, state.json or send-log.csv (tests never count as real sends).
* Prints inbox, result and Message-ID only. Never prints passwords.
"""
import argparse
import os
import secrets as pysecrets
import smtplib
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "sender"))
sys.path.insert(0, HERE)
import send  # noqa: E402
from relay_sync import INTERNAL_DOMAINS, is_internal  # noqa: E402

BODY = ("Hi team,\n\nThis is an internal delivery test from {inbox} ({tag}). "
        "It only checks delivery, SPF/DKIM/DMARC and reply handling for the new sending inboxes.\n\nThanks,\nM&M Websites")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(os.environ.get("MNM_DATA_DIR", "/var/data"), "config.json"))
    ap.add_argument("--to", required=True)
    ap.add_argument("--tag", default="test")
    ap.add_argument("--only")
    ap.add_argument("--bounce", action="store_true")
    ap.add_argument("--pause", type=float, default=4.0)
    a = ap.parse_args(argv)
    if not is_internal(a.to):
        raise SystemExit("refusing: %s is not one of our own addresses" % a.to)
    cfg = send.Config(a.config)
    tx = send.TransportRouter(cfg, send.load_secrets(cfg.secrets))  # SMTP for Zoho, Gmail API for the Gmail inbox
    inboxes = [i for i in cfg.inboxes if not a.only or i["address"] == a.only.lower()]
    ok = ok_main = 0
    jobs = [(ib, a.to) for ib in inboxes]
    if a.bounce and inboxes:
        ib = inboxes[0]
        other = [d for d in INTERNAL_DOMAINS if not ib["address"].endswith("@" + d)][0]
        jobs.append((ib, "no-such-user-bouncetest-%s@%s" % (pysecrets.token_hex(3), other)))
    for ib, to in jobs:
        assert is_internal(to)
        item = {"to": to, "business": "M&M internal test", "state": "GA",
                "subject": "[M&M internal test %s] delivery check from %s" % (a.tag, ib["address"]),
                "body": BODY.format(inbox=ib["address"], tag=a.tag)}
        msg = send.build_message(item, ib, cfg, datetime.now(timezone.utc))
        mid = msg["Message-ID"]
        try:
            r = tx.send(ib, msg)
            res = "sent"
            if isinstance(r, send.SendResult):  # Gmail API: id + the Message-ID Gmail stored
                res, mid = "sent (gmail id %s)" % send.G._safe(r.provider_id), r.message_id or mid
            ok += 1
            ok_main += to == a.to
        except smtplib.SMTPRecipientsRefused as e:
            res = "refused %s" % next(iter(e.recipients.values()))[0]
        except smtplib.SMTPAuthenticationError as e:
            res = "FAIL(auth %s)" % e.smtp_code
        except send.G.GmailAuthError as e:
            res = "FAIL(auth %s)" % e.label()
        except send.G.GmailError as e:
            res = "FAIL(%s)" % e
        except Exception as e:
            res = "FAIL(%s)" % type(e).__name__
        print("%-30s -> %-55s %s  %s" % (ib["address"], to, res, mid), flush=True)
        time.sleep(a.pause)
    print("smoke: %d/%d accepted (Zoho SMTP or the Gmail API)" % (ok, len(jobs)))
    return 0 if ok_main == len(inboxes) else 1


if __name__ == "__main__":
    sys.exit(main())
