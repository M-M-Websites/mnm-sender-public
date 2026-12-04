#!/usr/bin/env python3
"""Login-only check for every enabled inbox: SMTP (587 STARTTLS AUTH) and IMAP (993 SSL LOGIN).
Each SMTP inbox uses its own smtp_host/smtp_port/imap_host/imap_port when set, else the global ones (Zoho).
An inbox with "transport": "gmail_api" (the business Gmail) is checked instead with an OAuth token refresh +
users.getProfile (the returned address must equal the inbox address): `address  gmail_api=ok|FAIL(<reason>)`.
An expired/revoked refresh token prints FAIL(invalid_grant: refresh token expired or revoked: re-run
deploy/gmail_oauth_setup.py).

    python3 deploy/check_logins.py [--config /var/data/config.json] [--secrets /path/secrets.env]

Sends NOTHING (no MAIL FROM / DATA). One attempt per protocol per inbox (so a wrong password
cannot trigger a lockout loop). Passwords come from MNM_SMTP_PASSWORD_* env vars, else --secrets.
Output is one line per inbox: `address  smtp=ok|FAIL(<ExceptionName>[ <smtp code>])  imap=ok|FAIL(<ExceptionName>)`.
Never prints passwords, server replies, or response bodies. Exit code 0 only if all inboxes pass both.
"""
import argparse
import imaplib
import json
import os
import re
import smtplib
import ssl
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "sender"))


def secret_key(inbox):
    return inbox.get("password_env") or ("MNM_SMTP_PASSWORD_" + re.sub(r"[^A-Z0-9]", "_", inbox["address"].upper()))


def load_secrets(path):
    out = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"').strip("'")
    return out


DEFAULT_ENDPOINTS = {"smtp": ("smtppro.zoho.com", 587), "imap": ("imappro.zoho.com", 993)}


def endpoint(inbox, cfg, proto):
    """(host, port) for proto 'smtp'/'imap' of an SMTP-transport inbox: its own <proto>_host/<proto>_port if set,
    else the global config values, else the Zoho defaults. (The Gmail inbox uses the Gmail API, not this.)"""
    dh, dp = DEFAULT_ENDPOINTS[proto]
    host = inbox.get(proto + "_host") or cfg.get(proto + "_host") or dh
    port = int(inbox.get(proto + "_port") or cfg.get(proto + "_port") or dp)
    return host, port


def fail_label(e):
    code = getattr(e, "smtp_code", None)
    return "FAIL(%s%s)" % (type(e).__name__, " %s" % code if code else "")


def check_smtp(host, port, user, pw, smtp_cls=smtplib.SMTP, timeout=30):
    try:
        with smtp_cls(host, port, timeout=timeout) as s:
            s.ehlo()
            s.starttls(context=ssl.create_default_context())
            s.ehlo()
            s.login(user, pw)
        return "ok"
    except Exception as e:  # noqa: BLE001 - report class only
        return fail_label(e)


def check_imap(host, port, user, pw, imap_cls=imaplib.IMAP4_SSL, timeout=30):
    try:
        M = imap_cls(host, port, timeout=timeout)
        try:
            M.login(user, pw)
        finally:
            try:
                M.logout()
            except Exception:  # noqa: BLE001
                pass
        return "ok"
    except Exception as e:  # noqa: BLE001
        return fail_label(e)


def check_gmail_api(inbox, creds, opener=None):
    """Gmail API inbox: refresh the access token and call users.getProfile (read-only, sends nothing).
    ok only if the token belongs to this inbox's address. Returns ok / FAIL(<reason class>), never a secret."""
    import gmail_api as G
    if not G.creds_complete(creds):
        return "FAIL(no credential: %s missing)" % ", ".join(G.missing_keys(creds))
    try:
        got = G.GmailClient(creds, opener=opener).profile_email()
    except G.GmailAuthError as e:
        return "FAIL(%s)" % e.label()
    except G.GmailError as e:
        return "FAIL(%s)" % e
    except Exception as e:  # noqa: BLE001
        return fail_label(e)
    if got.strip().lower() != inbox["address"].strip().lower():
        return "FAIL(wrong account: the token belongs to a different Gmail address; re-run deploy/gmail_oauth_setup.py)"
    return "ok"


def run(cfg, secrets, smtp_cls=smtplib.SMTP, imap_cls=imaplib.IMAP4_SSL, out=print, pause=2.0, http_opener=None):
    all_ok = True
    for ib in [i for i in cfg.get("inboxes", []) if i.get("enabled", True)]:
        if (ib.get("transport") or "smtp").strip().lower() == "gmail_api":  # no SMTP/IMAP for this inbox
            import gmail_api as G
            creds = {k: (os.environ.get(k) or secrets.get(k) or "").strip() for k in G.CRED_KEYS}
            g = check_gmail_api(ib, creds, opener=http_opener)
            out("%-30s gmail_api=%s" % (ib["address"], g))
            all_ok = all_ok and g == "ok"
            continue
        key = secret_key(ib)
        pw = os.environ.get(key) or secrets.get(key)
        if not pw:
            out("%-30s smtp=FAIL(no credential) imap=FAIL(no credential)" % ib["address"])
            all_ok = False
            continue
        s = check_smtp(*endpoint(ib, cfg, "smtp"), ib["address"], pw, smtp_cls)
        i = check_imap(*endpoint(ib, cfg, "imap"), ib["address"], pw, imap_cls)
        out("%-30s smtp=%s imap=%s" % (ib["address"], s, i))
        all_ok = all_ok and s == "ok" and i == "ok"
        if pause:
            time.sleep(pause)
    return all_ok


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(os.environ.get("MNM_DATA_DIR", "/var/data"), "config.json"))
    ap.add_argument("--secrets", help="optional secrets.env; env vars win")
    a = ap.parse_args(argv)
    with open(a.config, encoding="utf-8") as fh:
        cfg = json.load(fh)
    ok = run(cfg, load_secrets(a.secrets))
    print("ALL OK" if ok else "SOME FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
