import csv
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

BODY = ("Hey there,\n\nWe're Michael Abate and Winston Moore, and we build professional websites for small "
        "businesses. We came across {b} in {city}.\n\nWe've already built a full website for {b} using your "
        "public business info. It's fully done and ready to show you, and we'd love to walk you through it on a "
        "free 10-15 minute Zoom.\n\nWebsite: https://mnmwebsitesforyou.com\n\nWould you have 10 minutes this "
        "week to take a look?\n\nBest,\nMichael Abate & Winston Moore, M&M Websites")


def _dump(obj, path):
    with open(path, "w") as fh:
        json.dump(obj, fh)


def _load(path):
    with open(path) as fh:
        return json.load(fh)


def _rows(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def item(n, state="GA", to=None, business=None):
    b = business or "Test Biz %d" % n
    return {"to": to or "owner%d@example%d.com" % (n, n), "subject": "Website idea for %s" % b,
            "body": BODY.format(b=b, city="Atlanta"), "business": b, "state": state,
            "batch_date": "2026-12-14", "status": "queued", "verify_status": "ok"}


class Sandbox:
    """Temp copy of the outreach layout so tests never touch the real files."""

    def __init__(self, n_inboxes=9, start_date="2026-12-14", live_enabled=False,
                 address="PO Box 1, Atlanta, GA 30301", queue=None, leads=None, legacy=None, suppression=None):
        self.root = tempfile.mkdtemp(prefix="mnm-sender-test-")
        self.sender = os.path.join(self.root, "sender")
        os.makedirs(self.sender)
        with open(os.path.join(self.root, "suppression.csv"), "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["email", "reason", "date"])
            for e in suppression or []:
                w.writerow([e, "test", "2026-11-20"])
        with open(os.path.join(self.root, "leads.csv"), "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["business_name", "email", "state", "email_status"])
            w.writeheader()
            for r in leads or []:
                w.writerow(r)
        _dump(legacy or [], os.path.join(self.root, "queue.json"))
        _dump(queue or [], os.path.join(self.sender, "queue-v2.json"))
        cfg = _load(os.path.join(os.path.dirname(HERE), "config.example.json"))
        cfg["live_enabled"] = live_enabled
        cfg["mailing_address"] = address
        cfg["inboxes"] = [{"address": "u%d@spare%d.com" % (i % 3, i // 3), "start_date": start_date}
                          for i in range(n_inboxes)]
        self.cfg_path = os.path.join(self.sender, "config.json")
        _dump(cfg, self.cfg_path)

    def path(self, *p):
        return os.path.join(self.root, *p)

    def queue(self):
        return _load(os.path.join(self.sender, "queue-v2.json"))

    def suppression(self):
        return _rows(self.path("suppression.csv"))

    def log(self):
        p = os.path.join(self.sender, "send-log.csv")
        return _rows(p) if os.path.exists(p) else []

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)
