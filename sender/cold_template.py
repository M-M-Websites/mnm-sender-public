"""M&M cold-email template v3: personas, signature, follow-up texts and a deterministic draft builder.

Rules live in ../TEMPLATE.md and ../COLD_EMAIL_TIPS.md; cold_lint.py enforces the hard ones.
Standard library only. Nothing here sends or contacts anyone.

Draft body = opener ... "If it's not for you, no worries."  (NO signature, NO footer).
send.py adds the signature + opt-out footer per sending inbox and replaces {PARTNER} with the
other founder's first name, so the email is always first person "I" from ONE named sender.

    python3 cold_template.py leads.csv --status queued [--limit N] [--out drafts.json]
"""
import argparse
import csv
import json
import re
import sys
from urllib.parse import urlparse

import cold_lint as L

PERSONAS = {
    "michael": {"key": "michael", "name": "Michael Abate", "first": "Michael", "partner": "Winston",
                "town": "Union City, GA"},
    "winston": {"key": "winston", "name": "Winston Moore", "first": "Winston", "partner": "Michael",
                "town": "Georgia"},
}

FOLLOWUP_TEXTS = {
    1: "Happy to text you the link instead if that's easier. I can also call and walk you through it in about 10 minutes.",
    2: "I'll stop emailing about this. It's ready whenever you want to see it, just reply \"link\".",
}

SUFFIX_WORDS = {"llc", "inc", "co", "corp", "ltd", "company", "service", "services", "the"}
CONNECTORS = {"and", "of", "the", "&"}


class NeedsReview(Exception):
    """The lead has no safe, true fact the builder can state; a human must write the opener."""


# --------------------------------------------------------------------------- #
# Personas / signature
# --------------------------------------------------------------------------- #
def persona_for(inbox, personas=None):
    personas = personas or PERSONAS
    key = (inbox.get("persona") or "").lower()
    if key not in personas:
        local = inbox.get("address", "").split("@", 1)[0].lower()
        key = "winston" if local.startswith("winston") else "michael"   # team@ sends as Michael
    return personas[key]


def render_body(body, inbox, personas=None):
    p = persona_for(inbox, personas)
    return body.replace("{PARTNER}", p["partner"])


def render_footer(template, inbox, address, personas=None):
    p = persona_for(inbox, personas)
    return (template.replace("{SENDER_NAME}", p["name"]).replace("{SENDER_FIRST}", p["first"])
            .replace("{SENDER_TOWN}", p["town"]).replace("{MAILING_ADDRESS}", address))


# --------------------------------------------------------------------------- #
# Draft builder
# --------------------------------------------------------------------------- #
def short_business_name(name):
    s = (name or "").replace("&", " and ")
    s = re.sub(r"[.,]", "", s)
    ws = [w for w in s.split() if w]
    while ws and ws[-1].lower() in SUFFIX_WORDS:
        ws.pop()
    ws = ws[:3]
    while ws and ws[-1].lower() in CONNECTORS:
        ws.pop()
    return " ".join(ws)


def make_subject(lead):
    short = short_business_name(lead.get("business_name", "")).lower()
    subj = (short + " site").strip()
    if not short or re.search(r"\d", subj) or not (2 <= len(subj.split()) <= 4):
        city = (lead.get("city") or "").strip().lower()
        subj = (city + " site") if city and not re.search(r"\d", city) else "your new site"
    return subj


def _where(lead):
    url = (lead.get("email_source_url") or "").lower()
    host = urlparse(url).netloc
    for key, label in (("nextdoor", "Nextdoor"), ("google", "Google"), ("facebook", "Facebook"), ("yelp", "Yelp")):
        if key in host:
            return label
    return ""


def _gap(lead):
    st = (lead.get("website_status") or "").strip().lower()
    st = re.split(r"[\s(;:]", st, maxsplit=1)[0]
    if st in ("none", "no-website", "google-profile-only"):
        return "but I couldn't find a website for you."
    if st == "social-only":
        return "but I could only find social pages, no website of its own."
    if st == "broken":
        return "but the website on your listing doesn't load."
    raise NeedsReview("website_status %r needs a hand-written true detail" % lead.get("website_status"))


def _services_phrase(lead):
    raw = (lead.get("services") or "").strip().rstrip(".")
    parts = [p.strip() for p in re.split(r",|;| and ", raw) if p.strip()]
    if raw and len(raw.split()) <= 14 and not re.search(r"\d", raw) and 1 <= len(parts) <= 4:
        parts = [p[0].lower() + p[1:] if p[:2].upper() != p[:2] else p for p in parts[:3]]
        if len(parts) == 1:
            return parts[0]
        return ", ".join(parts[:-1]) + " and " + parts[-1]
    ind = (lead.get("industry") or "").strip()
    return ("%s work" % ind if ind.isupper() else "%s work" % ind.lower()) if ind else ""


def make_first_email(lead):
    """-> {"subject","body"} using only facts in the lead row. Raises NeedsReview when unsure."""
    biz = (lead.get("business_name") or "").strip()
    city = (lead.get("city") or "").strip()
    if not biz or not city:
        raise NeedsReview("missing business name or city")
    where = _where(lead)
    praise = re.search(r"recommended|neighborhood favorite", (lead.get("opportunity") or "") + " " +
                       (lead.get("services") or ""), re.I)
    if where:
        opener = "Saw %s%s on %s in %s" % (biz, " recommended" if praise else "", where, city)
    else:
        opener = "Saw %s in %s" % (biz, city)
    first = (lead.get("owner_first_name") or "").strip()
    greeting = "Hi %s,\n\n" % first.split()[0].capitalize() if first else ""
    svc = _services_phrase(lead)
    if svc:
        feat = "It lists your %s" % svc
        feat += " and has your phone number to tap and call." if (lead.get("phone") or "").strip() else "."
    else:
        feat = ""
    body = ("%s%s, %s\n\nSo my partner {PARTNER} and I already built a full website for %s.%s\n\n"
            "Want me to send you the link, or show you on a quick 10-minute call?\n\n"
            "If it's not for you, no worries.") % (greeting, opener, _gap(lead), biz, (" " + feat) if feat else "")
    out = {"subject": make_subject(lead), "body": body}
    errs, _ = L.lint_draft(dict(out, business=biz))
    if errs:
        raise NeedsReview("lint: " + "; ".join(errs))
    return out


def build_drafts(rows, status="queued", limit=None, batch_date=None):
    drafts, skipped = [], []
    for r in rows:
        if status and (r.get("email_status") or "").strip().lower() != status:
            continue
        try:
            d = make_first_email(r)
        except NeedsReview as e:
            skipped.append((r.get("business_name"), str(e)))
            continue
        d.update(to=r["email"].strip(), business=r["business_name"].strip(), state=(r.get("state") or "").strip(),
                 batch_date=batch_date or "")
        drafts.append(d)
        if limit and len(drafts) >= limit:
            break
    return drafts, skipped


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("leads")
    ap.add_argument("--status", default="queued", help="only leads with this email_status ('' = all)")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--batch-date", default="")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    with open(a.leads, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    drafts, skipped = build_drafts(rows, a.status, a.limit, a.batch_date)
    for b, why in skipped:
        print("NEEDS HAND-WRITTEN OPENER: %s (%s)" % (b, why), file=sys.stderr)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump(drafts, fh, indent=2, ensure_ascii=False)
        print("wrote %d drafts to %s" % (len(drafts), a.out))
    else:
        for d in drafts:
            print("TO: %s\nSUBJECT: %s\n\n%s\n%s" % (d["to"], d["subject"], d["body"], "-" * 60))


if __name__ == "__main__":
    main()
