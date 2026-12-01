"""Shared helpers for the M&M Websites multi-inbox sender.

Standard library only. Nothing in this module sends email or contacts anyone.
"""
import csv
import json
import os
import re
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

SENDER_DIR = os.path.dirname(os.path.abspath(__file__))
OUTREACH_DIR = os.path.dirname(SENDER_DIR)

BUSINESS_EMAIL = "mnmwebsitesforyou@gmail.com"
ADDRESS_PLACEHOLDER = "{MAILING_ADDRESS}"

FREEMAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com",
    "hotmail.com", "live.com", "msn.com", "icloud.com", "me.com", "mac.com",
    "aol.com", "proton.me", "protonmail.com", "att.net", "comcast.net",
    "bellsouth.net", "sbcglobal.net", "verizon.net",
}

# Every zone a state spans. A send is allowed only when it is business hours
# in ALL of a state's zones (conservative for split states like TN, TX, FL).
STATE_TZS = {
    "AL": ["America/Chicago"], "AK": ["America/Anchorage"], "AZ": ["America/Phoenix"],
    "AR": ["America/Chicago"], "CA": ["America/Los_Angeles"], "CO": ["America/Denver"],
    "CT": ["America/New_York"], "DE": ["America/New_York"], "DC": ["America/New_York"],
    "FL": ["America/New_York", "America/Chicago"], "GA": ["America/New_York"],
    "HI": ["Pacific/Honolulu"], "ID": ["America/Boise", "America/Los_Angeles"],
    "IL": ["America/Chicago"], "IN": ["America/Indiana/Indianapolis", "America/Chicago"],
    "IA": ["America/Chicago"], "KS": ["America/Chicago", "America/Denver"],
    "KY": ["America/New_York", "America/Chicago"], "LA": ["America/Chicago"],
    "ME": ["America/New_York"], "MD": ["America/New_York"], "MA": ["America/New_York"],
    "MI": ["America/Detroit", "America/Menominee"], "MN": ["America/Chicago"],
    "MS": ["America/Chicago"], "MO": ["America/Chicago"], "MT": ["America/Denver"],
    "NE": ["America/Chicago", "America/Denver"], "NV": ["America/Los_Angeles"],
    "NH": ["America/New_York"], "NJ": ["America/New_York"], "NM": ["America/Denver"],
    "NY": ["America/New_York"], "NC": ["America/New_York"],
    "ND": ["America/Chicago", "America/Denver"], "OH": ["America/New_York"],
    "OK": ["America/Chicago"], "OR": ["America/Los_Angeles", "America/Boise"],
    "PA": ["America/New_York"], "RI": ["America/New_York"], "SC": ["America/New_York"],
    "SD": ["America/Chicago", "America/Denver"], "TN": ["America/Chicago", "America/New_York"],
    "TX": ["America/Chicago", "America/Denver"], "UT": ["America/Denver"],
    "VT": ["America/New_York"], "VA": ["America/New_York"], "WA": ["America/Los_Angeles"],
    "WV": ["America/New_York"], "WI": ["America/Chicago"], "WY": ["America/Denver"],
}


# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #
def norm_email(e):
    return (e or "").strip().lower()


def email_domain(e):
    e = norm_email(e)
    return e.rsplit("@", 1)[1] if "@" in e else ""


def norm_business(name):
    """Same normalisation as tools/preflight.py so both agree on duplicates."""
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[’']", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    words = s.split()
    while words and words[-1] in {"llc", "inc", "co", "company", "corp", "ltd", "the"}:
        words.pop()
    return " ".join(words)


def norm_city(name):
    s = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()
    return s


def norm_phone(p):
    """Digits only; drop a leading US '1'. Returns '' if fewer than 10 digits."""
    digits = re.sub(r"\D", "", p or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) >= 10 else ""


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #
def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def append_csv(path, fieldnames, row):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


SUPPRESSION_FIELDS = ["email", "reason", "date"]


def load_suppression(path):
    """Return (emails, domains). A row whose email column starts with '@' or has
    no '@' is treated as a whole-domain suppression."""
    emails, domains = set(), set()
    for r in read_csv(path):
        e = norm_email(r.get("email"))
        if not e:
            continue
        if e.startswith("@"):
            domains.add(e[1:])
        elif "@" not in e:
            domains.add(e)
        else:
            emails.add(e)
    return emails, domains


def is_suppressed(email, suppression):
    emails, domains = suppression
    e = norm_email(email)
    return e in emails or email_domain(e) in domains


def add_suppression(path, email, reason, date):
    """Append to suppression.csv unless already present. Returns True if added."""
    emails, _ = load_suppression(path)
    e = norm_email(email)
    if not e or e in emails:
        return False
    append_csv(path, SUPPRESSION_FIELDS, {"email": e, "reason": reason, "date": date})
    return True


class History:
    """Everyone already contacted, ever: leads.csv + box queue.json + worker queue-v2
    + the live send log. Used at enqueue AND again right before every send, so a person
    gets one cold email and never a second, from any inbox, on any date.

    Identity (any one match is enough):
      * normalised email (case and whitespace)
      * normalised phone, when that data exists
      * normalised business name, and business name + city when a city exists
    Successful sends populate all of those. Hard bounces / SMTP refusals populate the
    email only (the address is also written to suppression.csv).
    """

    def __init__(self, leads_csv, legacy_queue_json, send_log_csv, queue_json=None):
        self.emails, self.businesses, self.phones, self.biz_cities = set(), set(), set(), set()
        for r in read_csv(leads_csv):
            st = (r.get("email_status") or "").strip().lower()
            if st == "sent":
                self._add(r.get("email"), r.get("business_name"), r.get("city"), r.get("phone"))
            elif st == "bounced":
                self._add(r.get("email"), "", "", "")
        seen_queues = []
        for path in (legacy_queue_json, queue_json):
            if not path or path in seen_queues:
                continue
            seen_queues.append(path)
            for q in load_json(path, []):
                st = (q.get("status") or "").lower()
                if st == "sent":
                    self._add(q.get("to"), q.get("business"), q.get("city"), q.get("phone"))
                elif st == "bounced":
                    self._add(q.get("to"), "", "", "")
        for r in read_csv(send_log_csv):
            if r.get("mode") != "live":
                continue
            if r.get("result") == "sent":
                self._add(r.get("to"), r.get("business"))
            elif r.get("result") == "refused":
                self._add(r.get("to"), "")

    def _add(self, email, business, city=None, phone=None):
        if email:
            self.emails.add(norm_email(email))
        nb = norm_business(business) if business else ""
        if nb:
            self.businesses.add(nb)
            nc = norm_city(city)
            if nc:
                self.biz_cities.add((nb, nc))
        np = norm_phone(phone) if phone else ""
        if np:
            self.phones.add(np)

    def contacted(self, email, business, city=None, phone=None):
        if norm_email(email) in self.emails:
            return "email already contacted"
        np = norm_phone(phone)
        if np and np in self.phones:
            return "phone already contacted"
        nb = norm_business(business) if business else ""
        if nb and nb in self.businesses:
            return "business already contacted"
        nc = norm_city(city)
        if nb and nc and (nb, nc) in self.biz_cities:
            return "business already contacted"
        return None

    def mark(self, email, business, city=None, phone=None):
        self._add(email, business, city, phone)


# --------------------------------------------------------------------------- #
# Time helpers
# --------------------------------------------------------------------------- #
def parse_hhmm(s):
    h, m = s.split(":")
    return dtime(int(h), int(m))


def recipient_zones(state):
    return STATE_TZS.get((state or "").strip().upper())


def in_business_hours(now_utc, state, start="09:00", end="16:30", skip_dates=()):
    """True when it is a weekday, not a skip date, and between start and end in
    every time zone of the recipient's state. Unknown state -> False (never guess)."""
    zones = recipient_zones(state)
    if not zones:
        return False
    s, e = parse_hhmm(start), parse_hhmm(end)
    for z in zones:
        local = now_utc.astimezone(ZoneInfo(z))
        if local.weekday() >= 5:
            return False
        if local.date().isoformat() in set(skip_dates):
            return False
        if not (s <= local.time() < e):
            return False
    return True


def send_now_active(item, now_utc):
    """One-off override (Michael, 2026-12-01): a queued draft with "send_now": true AND a future
    "send_now_until" (ISO timestamp with offset) may go out outside the business-hours window.
    It bypasses ONLY the hours/weekday window. Suppression, dedupe, lint, verifier and daily caps still apply."""
    if item.get("send_now") is not True:
        return False
    try:
        until = datetime.fromisoformat(str(item.get("send_now_until") or ""))
    except ValueError:
        return False
    if until.tzinfo is None:
        return False
    return now_utc < until


def business_days_between(d0, d1):
    """Weekdays from d0 (inclusive) to d1 (exclusive)."""
    if d1 <= d0:
        return 0
    n, d = 0, d0
    while d < d1:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def ramp_cap(start_date, today, ramp):
    """Daily cap for one inbox. ramp = {start, step, every_days, max}.
    Counts business days since the inbox started sending."""
    days = business_days_between(start_date, today)
    cap = ramp["start"] + ramp["step"] * (days // ramp["every_days"])
    return min(cap, ramp["max"])
