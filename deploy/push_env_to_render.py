#!/usr/bin/env python3
"""Copy the sender credentials from a local secrets.env into a Render service's environment variables, without
ever printing a value. Expected keys come from deploy/config.render.json: one MNM_SMTP_PASSWORD_<ADDR> per enabled
SMTP inbox (the 9 Zoho inboxes) + MNM_GMAIL_CLIENT_ID, MNM_GMAIL_CLIENT_SECRET, MNM_GMAIL_REFRESH_TOKEN for the
Gmail API inbox (mnmwebsitesforyou@gmail.com) = 12 keys.

    python3 deploy/push_env_to_render.py --service-id srv-XXXXXXXX [--deploy] [--dry-run]
        [--only KEY]   (repeatable: push just these keys, leave the others alone), e.g. the Gmail OAuth values:
                       --only MNM_GMAIL_CLIENT_ID --only MNM_GMAIL_CLIENT_SECRET --only MNM_GMAIL_REFRESH_TOKEN
        [--key-file /workspace/mnm-outreach/secrets-backup/render_api_key]
        [--secrets  /workspace/mnm-outreach/sender/secrets.env]
        [--config   deploy/config.render.json]   (only used to know which keys to expect)

How it works
  * Reads the Render API key from --key-file (refuses to run if the file is group/world readable).
  * Reads secrets.env and keeps ONLY keys that start with MNM_SMTP_PASSWORD_ or MNM_GMAIL_ (with --only: only those keys;
    a requested key that is missing from secrets.env is an error and nothing is pushed).
  * Warns (names only) when the keys found differ from the enabled inboxes in the config.
  * For each key: PUT https://api.render.com/v1/services/<id>/env-vars/<KEY>  body {"value": ...}.
    That endpoint touches only that one variable (no other env var is changed or removed).
  * Output is `KEY ok` / `KEY FAIL (HTTP <status>)` only. Response bodies are never printed or logged
    (Render echoes the value back in them).
  * --dry-run lists key names and makes no network call.
  * --deploy then triggers one deploy (POST /v1/services/<id>/deploys) so the worker restarts with the new values.
"""
import argparse
import json
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.request

API = "https://api.render.com/v1"
PREFIX = "MNM_SMTP_PASSWORD_"
GMAIL_PREFIX = "MNM_GMAIL_"
PREFIXES = (PREFIX, GMAIL_PREFIX)  # the only key families this script will ever read or push
GMAIL_KEYS = ("MNM_GMAIL_CLIENT_ID", "MNM_GMAIL_CLIENT_SECRET", "MNM_GMAIL_REFRESH_TOKEN")  # = sender/gmail_api.py
DEFAULT_KEY_FILE = "/workspace/mnm-outreach/secrets-backup/render_api_key"
DEFAULT_SECRETS = "/workspace/mnm-outreach/sender/secrets.env"
DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.render.json")


def expected_keys(cfg):
    """Key names (never values) for every enabled inbox: MNM_SMTP_PASSWORD_<ADDR> for an SMTP inbox (same rule as
    send.secret_key), the three MNM_GMAIL_* names for an inbox with "transport": "gmail_api"."""
    keys = set()
    for ib in cfg.get("inboxes", []):
        if not ib.get("enabled", True):
            continue
        if (ib.get("transport") or "smtp").strip().lower() == "gmail_api":
            keys.update(GMAIL_KEYS)
        else:
            keys.add(ib.get("password_env") or (PREFIX + re.sub(r"[^A-Z0-9]", "_", ib["address"].upper())))
    return sorted(keys)


def allowed_key(k):
    return k.startswith(PREFIXES)


def select_keys(pw_vars, only):
    """Restrict to --only keys. Raises SystemExit (names only) if a requested key is not in secrets.env."""
    if not only:
        return pw_vars
    bad = [k for k in only if not allowed_key(k)]
    if bad:
        raise SystemExit("--only takes %s key names, got: %s" % (" / ".join(p + "*" for p in PREFIXES), ", ".join(bad)))
    missing = [k for k in only if k not in pw_vars]
    if missing:
        raise SystemExit("not in secrets.env (or empty): %s - nothing pushed" % ", ".join(missing))
    return {k: pw_vars[k] for k in only}


def read_api_key(path):
    st = os.stat(path)
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SystemExit("refusing: %s must be chmod 600 (not readable by group/others)" % path)
    with open(path, encoding="utf-8") as fh:
        key = fh.read().strip()
    if not key:
        raise SystemExit("api key file is empty")
    return key


def read_pw_vars(path):
    out = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if allowed_key(k) and v:
                    out[k] = v
    return out


def _request(method, url, api_key, body=None, opener=urllib.request.urlopen):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + api_key, "Accept": "application/json", "Content-Type": "application/json"})
    try:
        with opener(req, timeout=30) as resp:
            resp.read()  # discard body: it contains the value
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001
        return 0


def push(service_id, api_key, pw_vars, deploy=False, opener=urllib.request.urlopen, out=print, pause=0.4):
    ok_all = True
    for k in sorted(pw_vars):
        status = _request("PUT", "%s/services/%s/env-vars/%s" % (API, service_id, k), api_key,
                          {"value": pw_vars[k]}, opener)
        good = 200 <= status < 300
        ok_all = ok_all and good
        out("%s %s" % (k, "ok" if good else "FAIL (HTTP %s)" % status))
        time.sleep(pause)
    if deploy and ok_all:
        status = _request("POST", "%s/services/%s/deploys" % (API, service_id), api_key, {}, opener)
        good = 200 <= status < 300
        out("trigger deploy: %s" % ("ok" if good else "FAIL (HTTP %s)" % status))
        ok_all = ok_all and good
    return ok_all


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--service-id", required=True)
    ap.add_argument("--key-file", default=DEFAULT_KEY_FILE)
    ap.add_argument("--secrets", default=DEFAULT_SECRETS)
    ap.add_argument("--deploy", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", action="append", default=[], metavar="KEY",
                    help="push only this MNM_SMTP_PASSWORD_* / MNM_GMAIL_* key (repeatable); other env vars are not touched")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="config used only to list the expected keys")
    a = ap.parse_args(argv)
    if not a.service_id.startswith("srv-"):
        raise SystemExit("service id should look like srv-xxxxxxxx")
    pw = read_pw_vars(a.secrets)
    try:
        with open(a.config, encoding="utf-8") as fh:
            want = expected_keys(json.load(fh))
    except (OSError, ValueError):
        want = []
    if not a.only:
        if want and sorted(pw) != want:
            print("warning: expected %d keys (enabled inboxes in %s), found %d; missing: %s; unexpected: %s" % (
                len(want), os.path.basename(a.config), len(pw),
                ", ".join(k for k in want if k not in pw) or "-", ", ".join(k for k in sorted(pw) if k not in want) or "-"))
        elif not want and len(pw) < 12:
            print("warning: expected at least 12 keys (9 %s* + 3 %s*), found %d" % (PREFIX, GMAIL_PREFIX, len(pw)))
    pw = select_keys(pw, a.only)
    if a.dry_run:
        for k in sorted(pw):
            print("would set %s (value hidden)" % k)
        return
    ok = push(a.service_id, read_api_key(a.key_file), pw, deploy=a.deploy)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
