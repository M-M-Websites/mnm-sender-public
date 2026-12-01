#!/usr/bin/env python3
"""Free email verifier: syntax + MX lookup, optional SMTP RCPT probe (OFF by default).

Usage:
    python3 verify_email.py someone@example.com other@example.org
    python3 verify_email.py --csv ../leads.csv --column email      # check a CSV column
    python3 verify_email.py --json a@b.com
    python3 verify_email.py --smtp-probe a@b.com                    # see warning below

Statuses:
    ok            syntax fine and the domain has MX records
    ok_a_only     no MX, but the domain has an A record (mail may still be accepted) -> treated as risky
    invalid       bad syntax, a known freemail typo, or a "null MX" (domain says it takes no mail)
    no_domain     domain does not exist / no MX and no A record
    unknown       DNS could not be checked (offline etc.)
`usable` is True only for status ok (plus probe accept, if the probe ran).

SMTP probe warning: it connects to the recipient's mail server on port 25 and asks
whether RCPT TO is accepted, then QUITs without sending. Many networks block port 25,
Gmail/Outlook accept everything at RCPT anyway, and repeated probes can get the probing
IP listed. Leave it off unless you know you need it.

Standard library only. DNS goes through DNS-over-HTTPS (dns.google, then Cloudflare),
then falls back to the system resolver for A records.
"""
import argparse
import csv
import json
import re
import smtplib
import socket
import sys
import urllib.parse
import urllib.request
import uuid

EMAIL_RE = re.compile(
    r"^(?!\.)(?!.*\.\.)[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}(?<!\.)"
    r"@(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$"
)
FREEMAIL_TYPOS = {
    "gmial.com": "gmail.com", "gmal.com": "gmail.com", "gamil.com": "gmail.com",
    "gmai.com": "gmail.com", "gmaill.com": "gmail.com", "gnail.com": "gmail.com",
    "gmail.co": "gmail.com", "gmail.con": "gmail.com", "yaho.com": "yahoo.com",
    "yahooo.com": "yahoo.com", "hotmial.com": "hotmail.com", "hotmal.com": "hotmail.com",
    "hotmai.com": "hotmail.com", "outlok.com": "outlook.com", "outloo.com": "outlook.com",
}
ROLE_LOCALPARTS = {"info", "admin", "sales", "contact", "office", "support", "hello"}
NO_REPLY_RE = re.compile(r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster)$", re.I)
DISPOSABLE = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com",
    "yopmail.com", "trashmail.com", "sharklasers.com", "getnada.com", "temp-mail.org",
}
DOH_ENDPOINTS = ["https://dns.google/resolve", "https://cloudflare-dns.com/dns-query"]


def check_syntax(email):
    email = (email or "").strip()
    if not EMAIL_RE.match(email):
        return "bad syntax"
    local, dom = email.rsplit("@", 1)
    if dom.lower() in FREEMAIL_TYPOS:
        return "looks like a typo of %s" % FREEMAIL_TYPOS[dom.lower()]
    if NO_REPLY_RE.match(local):
        return "no-reply / system address"
    if dom.lower() in DISPOSABLE:
        return "disposable mailbox"
    return None


def _doh(name, rtype, timeout=8):
    for ep in DOH_ENDPOINTS:
        url = ep + "?" + urllib.parse.urlencode({"name": name, "type": rtype})
        req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except Exception:
            continue
    return None


def default_resolver(domain):
    """Return dict(mx=[(pref, host)], has_a=bool, nxdomain=bool, checked=bool)."""
    out = {"mx": [], "has_a": False, "nxdomain": False, "checked": False}
    j = _doh(domain, "MX")
    if j is not None:
        out["checked"] = True
        if j.get("Status") == 3:
            out["nxdomain"] = True
            return out
        for a in j.get("Answer", []) or []:
            if a.get("type") == 15:
                parts = a.get("data", "").split()
                if len(parts) == 2:
                    out["mx"].append((int(parts[0]), parts[1].rstrip(".")))
        if not out["mx"]:
            ja = _doh(domain, "A")
            out["has_a"] = bool(ja and any(x.get("type") == 1 for x in ja.get("Answer", []) or []))
        return out
    try:  # offline DoH: system resolver, A records only
        socket.getaddrinfo(domain, None)
        out["has_a"] = True
        out["checked"] = True
    except socket.gaierror:
        pass
    return out


def smtp_probe(email, mx_hosts, helo_host="localhost", mail_from="", timeout=10):
    """RCPT TO probe. Never sends DATA. Returns (verdict, detail).
    verdict: accept | reject | catch_all | error"""
    for host in mx_hosts[:2]:
        try:
            s = smtplib.SMTP(host, 25, timeout=timeout)
            try:
                s.ehlo(helo_host)
                s.mail(mail_from)
                code, msg = s.rcpt(email)
                rand = "%s@%s" % (uuid.uuid4().hex[:12], email.rsplit("@", 1)[1])
                code2, _ = s.rcpt(rand)
            finally:
                try:
                    s.quit()
                except Exception:
                    pass
            if 200 <= code < 300 and 200 <= code2 < 300:
                return "catch_all", "server accepts any address"
            if 200 <= code < 300:
                return "accept", "%d" % code
            if 500 <= code < 600:
                return "reject", "%d %s" % (code, msg.decode(errors="ignore")[:120])
            return "error", "%d" % code
        except Exception as e:  # port 25 blocked, timeout, etc.
            detail = "%s: %s" % (type(e).__name__, e)
            continue
    return "error", detail if mx_hosts else "no MX hosts"


def verify(email, resolver=default_resolver, do_smtp_probe=False, prober=smtp_probe,
           helo_host="localhost", mail_from=""):
    email = (email or "").strip()
    res = {"email": email, "status": "", "usable": False, "mx": [], "notes": []}
    bad = check_syntax(email)
    if bad:
        res.update(status="invalid", notes=[bad])
        return res
    local, dom = email.rsplit("@", 1)
    if local.lower() in ROLE_LOCALPARTS:
        res["notes"].append("role address (%s@) - fine for small businesses, lower reply odds" % local.lower())
    d = resolver(dom.lower())
    mx = sorted(d.get("mx", []))
    res["mx"] = [h for _, h in mx]
    if not d.get("checked"):
        res["status"] = "unknown"
        res["notes"].append("DNS could not be checked")
        return res
    if d.get("nxdomain"):
        res["status"] = "no_domain"
        res["notes"].append("domain does not exist")
        return res
    if mx and all(h in ("", ".") for h in res["mx"]):
        res["status"] = "invalid"
        res["notes"].append("null MX: domain accepts no mail")
        return res
    if not mx:
        res["status"] = "ok_a_only" if d.get("has_a") else "no_domain"
        res["notes"].append("no MX record" + (" (A record exists)" if d.get("has_a") else ""))
        return res
    res["status"] = "ok"
    res["usable"] = True
    if do_smtp_probe:
        verdict, detail = prober(email, res["mx"], helo_host=helo_host, mail_from=mail_from)
        res["smtp_probe"] = verdict
        res["notes"].append("smtp probe: %s (%s)" % (verdict, detail))
        if verdict == "reject":
            res["status"] = "invalid"
            res["usable"] = False
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("emails", nargs="*")
    ap.add_argument("--csv", help="CSV file to read addresses from")
    ap.add_argument("--column", default="email")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--smtp-probe", action="store_true", help="OFF by default; see module docstring")
    a = ap.parse_args(argv)
    emails = list(a.emails)
    if a.csv:
        with open(a.csv, newline="", encoding="utf-8") as fh:
            emails += [r[a.column] for r in csv.DictReader(fh) if r.get(a.column)]
    results = [verify(e, do_smtp_probe=a.smtp_probe) for e in emails]
    if a.json:
        print(json.dumps(results, indent=2))
    else:
        for r in results:
            print("%-9s %-45s %s" % (r["status"], r["email"], "; ".join(r["notes"])))
    return 0 if all(r["usable"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
