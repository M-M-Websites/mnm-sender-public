#!/usr/bin/env python3
"""Copy the 9 MNM_SMTP_PASSWORD_* values from a local secrets.env into a Render service's
environment variables, without ever printing a value.

    python3 deploy/push_env_to_render.py --service-id srv-XXXXXXXX [--deploy] [--dry-run]
        [--key-file /workspace/mnm-outreach/secrets-backup/render_api_key]
        [--secrets  /workspace/mnm-outreach/sender/secrets.env]

How it works
  * Reads the Render API key from --key-file (refuses to run if the file is group/world readable).
  * Reads secrets.env and keeps ONLY keys that start with MNM_SMTP_PASSWORD_.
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
import stat
import sys
import time
import urllib.error
import urllib.request

API = "https://api.render.com/v1"
PREFIX = "MNM_SMTP_PASSWORD_"
DEFAULT_KEY_FILE = "/workspace/mnm-outreach/secrets-backup/render_api_key"
DEFAULT_SECRETS = "/workspace/mnm-outreach/sender/secrets.env"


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
                if k.startswith(PREFIX) and v:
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
    a = ap.parse_args(argv)
    if not a.service_id.startswith("srv-"):
        raise SystemExit("service id should look like srv-xxxxxxxx")
    pw = read_pw_vars(a.secrets)
    if len(pw) != 9:
        print("warning: expected 9 %s* keys, found %d" % (PREFIX, len(pw)))
    if a.dry_run:
        for k in sorted(pw):
            print("would set %s (value hidden)" % k)
        return
    ok = push(a.service_id, read_api_key(a.key_file), pw, deploy=a.deploy)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
