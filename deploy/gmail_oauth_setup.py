#!/usr/bin/env python3
"""One-time OAuth setup for the Gmail API inbox (mnmwebsitesforyou@gmail.com). Run ON THE BOX. Stdlib only.

    python3 deploy/gmail_oauth_setup.py --client-json /workspace/mnm-outreach/secrets-backup/gmail_oauth_client.json
        [--secrets sender/secrets.env] [--login-hint mnmwebsitesforyou@gmail.com] [--no-browser]
        [--timeout 600] [--paste-redirect] [--replace-gmail] [--fix-perms]

Why: Michael decided (2026-12-03) the business Gmail gets no app password, no 2-Step Verification and no password
change. The sender therefore uses the Gmail API with an OAuth2 refresh token from a Desktop-type OAuth client.

What it does
  1. Reads the Google OAuth client JSON ("installed" = Desktop; "web" also accepted). Refuses if the file is readable
     by group/others (chmod 600 it, or pass --fix-perms to let this script do exactly that).
  2. Authorization-code flow with PKCE (S256) and a random `state`: a loopback HTTP server on 127.0.0.1 (free port)
     receives Google's redirect. Scopes, exactly: gmail.send + gmail.readonly; access_type=offline, prompt=consent,
     login_hint. Prints ONLY the sign-in URL (it holds no secret) and opens it unless --no-browser.
     --paste-redirect: no loopback server; paste the full redirect URL from the browser's address bar instead.
  3. Checks `state`, exchanges the code, requires a refresh_token and BOTH scopes.
  4. Calls users.getProfile and REFUSES to save unless the account is mnmwebsitesforyou@gmail.com (never a token
     for another account, e.g. a personal Gmail).
  5. Backs up secrets.env to secrets-backup/secrets.env.bak-<timestamp> (0600, never overwrites a backup), then
     APPENDS three lines: MNM_GMAIL_CLIENT_ID, MNM_GMAIL_CLIENT_SECRET, MNM_GMAIL_REFRESH_TOKEN. If any of them already
     exists it refuses, unless --replace-gmail: then only those three lines are rewritten (temp file + atomic rename,
     every other line byte-for-byte unchanged, 0600).
  6. Prints only key NAMES, granted scope names and the next command (push the three values to Render).

It never prints the client secret, the authorization code, the access token or the refresh token, never changes any
Google account setting and never touches the account password.
"""
import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import secrets as pysecrets
import socket
import stat
import sys
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "sender"))
import gmail_api as G  # noqa: E402

ACCOUNT = "mnmwebsitesforyou@gmail.com"
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
SCOPES = G.SCOPES  # exactly gmail.send + gmail.readonly
KEYS = G.CRED_KEYS  # MNM_GMAIL_CLIENT_ID, MNM_GMAIL_CLIENT_SECRET, MNM_GMAIL_REFRESH_TOKEN
NEXT_CMD = ("python3 deploy/push_env_to_render.py --service-id srv-dc7ibn17lnhs73a9uojg --only MNM_GMAIL_CLIENT_ID "
            "--only MNM_GMAIL_CLIENT_SECRET --only MNM_GMAIL_REFRESH_TOKEN --deploy")
GOOGLE_HOSTS = ("accounts.google.com", "oauth2.googleapis.com", "www.googleapis.com")


def scope_name(s):
    return s.rsplit("/", 1)[-1]


# --------------------------------------------------------------------------- #
# Client JSON
# --------------------------------------------------------------------------- #
def read_client(path, fix_perms=False, out=print):
    st = os.stat(path)
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        if not fix_perms:
            raise SystemExit("refusing: %s is readable by group/others. Tighten it first:\n    chmod 600 %s\n"
                             "(or re-run with --fix-perms and this script will chmod 600 it)" % (path, path))
        os.chmod(path, 0o600)
        out("tightened %s to chmod 600" % path)
    with open(path, encoding="utf-8") as fh:
        try:
            j = json.load(fh)
        except ValueError:
            raise SystemExit("%s is not valid JSON" % path)
    c = (j.get("installed") or j.get("web")) if isinstance(j, dict) else None
    if not isinstance(c, dict) or not c.get("client_id") or not c.get("client_secret"):
        raise SystemExit('not a Google OAuth client file (need an "installed" or "web" object with client_id and '
                         'client_secret)')
    auth_uri = c.get("auth_uri") or AUTH_URI
    token_uri = c.get("token_uri") or G.TOKEN_URL
    for u in (auth_uri, token_uri):  # never send the client secret anywhere but Google
        p = urllib.parse.urlsplit(u)
        if p.scheme != "https" or p.hostname not in GOOGLE_HOSTS:
            raise SystemExit("refusing: the client file points at a non-Google endpoint (%s)" % p.hostname)
    if urllib.parse.urlsplit(auth_uri).path == "/o/oauth2/auth":
        auth_uri = AUTH_URI  # same endpoint, current path
    return {"client_id": c["client_id"], "client_secret": c["client_secret"], "auth_uri": auth_uri,
            "token_uri": token_uri}


# --------------------------------------------------------------------------- #
# PKCE / state / URL / redirect
# --------------------------------------------------------------------------- #
def _b64(b):
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def pkce_pair():
    """(code_verifier, code_challenge) per RFC 7636, method S256."""
    verifier = _b64(os.urandom(64))  # 86 chars from the unreserved set
    return verifier, _b64(hashlib.sha256(verifier.encode("ascii")).digest())


def new_state():
    return pysecrets.token_urlsafe(24)


def auth_url(client, redirect_uri, challenge, state, login_hint):
    q = {"client_id": client["client_id"], "redirect_uri": redirect_uri, "response_type": "code",
         "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent",
         "code_challenge": challenge, "code_challenge_method": "S256", "state": state, "login_hint": login_hint}
    return client["auth_uri"] + "?" + urllib.parse.urlencode(q)


SCHEME_HOST_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/?#]*")
ISSUER = "https://accounts.google.com"


def redirect_query(text):
    """The query part of whatever arrived: a full URL, a request target ("/?..."), a "?query", host:port/path?query,
    or a bare query. Classified by how it STARTS, never by "://" anywhere: Google's real redirect query carries
    unencoded URLs in its values (iss=https://accounts.google.com, scope=https://www.googleapis.com/...)."""
    t = re.sub(r"[\r\n\t]", "", str(text or "")).strip().strip("\"'<>").strip()
    if "#" in t:                                    # a fragment is never part of the query
        t = t.split("#", 1)[0]
    m = SCHEME_HOST_RE.match(t)
    if m:                                           # http(s)://host[:port][/path]?query
        rest = t[m.end():]
        return rest.split("?", 1)[1] if "?" in rest else ""
    if t.startswith("/"):                           # request target: /?query or /path?query
        return t.split("?", 1)[1] if "?" in t else ""
    if t.startswith("?"):
        return t[1:]
    q, e = t.find("?"), t.find("=")
    if q != -1 and (e == -1 or q < e):              # 127.0.0.1:1234/?query (no scheme)
        return t[q + 1:]
    return t                                        # bare query: state=...&iss=https://...&code=...


def parse_redirect(text):
    """Query params (first values) from a full redirect URL or a bare query string (see redirect_query).
    Values may contain unencoded "://", "/" and "?"; only "&" separates parameters."""
    params = {k: v[0] for k, v in urllib.parse.parse_qs(redirect_query(text), keep_blank_values=True).items()}
    if params.get("error"):
        raise SystemExit("Google returned an error instead of a code: %s" % (G._code(params["error"]) or "error"))
    iss = params.get("iss")
    if iss is not None and iss.rstrip("/") != ISSUER:   # RFC 9207: the response must come from Google
        raise SystemExit("unexpected issuer in the redirect (not accounts.google.com); nothing saved")
    return params


def check_state(got, expected):
    if not got or not pysecrets.compare_digest(str(got), str(expected)):
        raise SystemExit("state mismatch: this redirect does not belong to this run (stale tab or forged request). "
                         "Nothing saved; run the script again.")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_loopback(idle_timeout=5):
    """Loopback receiver on 127.0.0.1 (free port). Returns (redirect_uri, wait(timeout) -> query string or None).
    The request line holds the code, so nothing is ever logged."""
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        # Browsers open speculative idle connections; without a socket timeout the single-threaded server would
        # block on one of them forever and never read the real redirect. Idle sockets are dropped after a few s.
        timeout = idle_timeout

        def do_GET(self):  # noqa: N802
            # The query holds unencoded URLs (iss=https://..., scope=https://...): take everything after the
            # first "?" of the request target, and recognise it by its parameter NAMES, not substrings.
            q = redirect_query(self.path)
            keys = set(urllib.parse.parse_qs(q, keep_blank_values=True))
            if "query" not in result and keys & {"code", "error"}:
                result["query"] = q
            body = b"M&M sender: Google sign-in received. You can close this tab and go back to the terminal."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # never log the URL (it contains the authorization code)
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    srv.timeout = 1

    def wait(timeout):
        end = time.time() + timeout
        try:
            while "query" not in result and time.time() < end:
                srv.handle_request()
        finally:
            srv.server_close()
        return result.get("query")

    return "http://127.0.0.1:%d/" % srv.server_address[1], wait


# --------------------------------------------------------------------------- #
# Token exchange + checks
# --------------------------------------------------------------------------- #
def exchange_code(client, code, verifier, redirect_uri, opener):
    data = urllib.parse.urlencode({"code": code, "client_id": client["client_id"],
                                   "client_secret": client["client_secret"], "redirect_uri": redirect_uri,
                                   "grant_type": "authorization_code", "code_verifier": verifier}).encode()
    try:
        status, raw = G.http("POST", client["token_uri"], opener,
                             {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, data)
    except G.GmailSoftError as e:
        raise SystemExit("token exchange failed: %s" % e)
    j = G._json(raw)
    if status != 200 or not j.get("access_token"):
        err = j.get("error") if isinstance(j.get("error"), str) else ""
        raise SystemExit("token exchange failed: HTTP %d %s" % (status, G._code(err)))
    return j


def granted_scopes(scope):
    """Granted scopes from a token response. RFC 6749 says space-separated; also accept a JSON list, %-encoded
    text, "+" or "," separators and a trailing "/", so a format variation never rejects a correct grant (and an
    absent scope still means nothing was granted)."""
    items = scope if isinstance(scope, (list, tuple)) else [scope]
    out = set()
    for s in items:
        for part in re.split(r"[\s,+]+", urllib.parse.unquote(str(s or ""))):
            if part:
                out.add(part.rstrip("/"))
    return out


def check_tokens(tok):
    if not tok.get("refresh_token"):
        raise SystemExit("Google returned no refresh_token, so nothing was saved. Run the script again and approve "
                         "the consent screen (it asks for offline access with prompt=consent).")
    granted = granted_scopes(tok.get("scope"))
    missing = [s for s in SCOPES if s not in granted]
    if missing:
        raise SystemExit("missing permission(s): %s. Nothing saved. Run again and tick BOTH Gmail boxes on the "
                         "consent screen." % ", ".join(scope_name(s) for s in missing))
    return [scope_name(s) for s in SCOPES]


def verify_account(access_token, expected, opener):
    try:
        status, raw = G.http("GET", G.API + "/users/me/profile", opener,
                             {"Authorization": "Bearer " + access_token, "Accept": "application/json"})
    except G.GmailSoftError as e:
        raise SystemExit("could not verify the account (%s); nothing saved" % e)
    if status != 200:
        raise SystemExit("could not verify the account (users.getProfile HTTP %d); nothing saved" % status)
    got = str(G._json(raw).get("emailAddress") or "").strip().lower()
    if got != expected:
        raise SystemExit("refusing to save: the token belongs to a different Google account, not %s. Sign in as %s "
                         "and run the script again." % (expected, expected))
    return got


# --------------------------------------------------------------------------- #
# secrets.env (append-only; --replace-gmail rewrites only the 3 Gmail lines)
# --------------------------------------------------------------------------- #
def _key_of(line):
    s = line.decode("utf-8", "replace").strip()
    if not s or s.startswith("#") or "=" not in s:
        return None
    return s.split("=", 1)[0].strip()


def present_gmail_keys(path):
    if not os.path.exists(path):
        return []
    with open(path, "rb") as fh:
        return sorted({_key_of(ln) for ln in fh.read().splitlines()} & set(KEYS))


def backup_secrets(path, backup_dir, now):
    """Copy secrets.env to backup_dir/secrets.env.bak-<timestamp> (0600). Never overwrites an existing backup."""
    os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    with open(path, "rb") as fh:
        data = fh.read()
    base = os.path.join(backup_dir, "secrets.env.bak-" + now.strftime("%Y%m%d-%H%M%S"))
    cand, n = base, 1
    while True:
        try:
            fd = os.open(cand, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            cand, n = "%s-%d" % (base, n), n + 1
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.chmod(cand, 0o600)
    return cand


def save_secrets(path, backup_dir, values, replace=False, now=None):
    """Write the three MNM_GMAIL_* values. Returns the backup path (or None if there was no secrets.env yet)."""
    for k in KEYS:
        v = values.get(k) or ""
        if not v or re.search(r"[\s\"'#]", v):
            raise SystemExit("unexpected value for %s (empty or contains spaces/quotes); nothing saved" % k)
    present = present_gmail_keys(path)
    if present and not replace:
        raise SystemExit("already in %s: %s. Nothing changed. Re-run with --replace-gmail to replace only those "
                         "Gmail lines." % (path, ", ".join(present)))
    backup = backup_secrets(path, backup_dir, now or datetime.now()) if os.path.exists(path) else None
    new_lines = {k: ("%s=%s\n" % (k, values[k])).encode() for k in KEYS}
    existing = b""
    if os.path.exists(path):
        with open(path, "rb") as fh:
            existing = fh.read()
    if not present:  # append only: existing bytes are never rewritten
        data = (b"\n" if existing and not existing.endswith(b"\n") else b"") + b"".join(new_lines[k] for k in KEYS)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "ab") as fh:
            fh.write(data)
        os.chmod(path, 0o600)
        return backup
    out, done = [], set()
    for line in existing.splitlines(keepends=True):
        k = _key_of(line)
        if k in new_lines:
            if k not in done:  # first occurrence is replaced in place, duplicates of that key are dropped
                out.append(new_lines[k])
                done.add(k)
            continue
        out.append(line)
    rest = [new_lines[k] for k in KEYS if k not in done]
    if rest and out and not out[-1].endswith(b"\n"):
        out.append(b"\n")
    out += rest
    tmp = path + ".tmp-gmail-oauth"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(b"".join(out))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return backup


# --------------------------------------------------------------------------- #
# Main flow (every side effect is injectable for tests)
# --------------------------------------------------------------------------- #
def run(argv=None, opener=None, start_listener=None, open_browser=None, read_paste=None, out=print, now=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--client-json", required=True)
    ap.add_argument("--secrets", default=os.path.join(ROOT, "sender", "secrets.env"))
    ap.add_argument("--backup-dir", default=os.path.join(ROOT, "secrets-backup"))
    ap.add_argument("--login-hint", default=ACCOUNT)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--paste-redirect", action="store_true",
                    help="no loopback server: paste the full redirect URL from the browser address bar")
    ap.add_argument("--replace-gmail", action="store_true",
                    help="replace existing MNM_GMAIL_* lines (only those three lines are rewritten)")
    ap.add_argument("--fix-perms", action="store_true", help="chmod 600 the client JSON if it is too open")
    a = ap.parse_args(argv)
    opener = opener or urllib.request.urlopen
    expected = a.login_hint.strip().lower()
    if expected != ACCOUNT:
        raise SystemExit("--login-hint must be %s: this helper only ever saves a token for that account" % ACCOUNT)
    client = read_client(a.client_json, fix_perms=a.fix_perms, out=out)
    present = present_gmail_keys(a.secrets)
    if present and not a.replace_gmail:  # fail before the browser step
        raise SystemExit("already in %s: %s. Nothing changed. Re-run with --replace-gmail to replace only those "
                         "Gmail lines." % (a.secrets, ", ".join(present)))

    verifier, challenge = pkce_pair()
    state = new_state()
    if a.paste_redirect:
        redirect_uri = "http://127.0.0.1:%d/" % free_port()
        reader = read_paste or (lambda: input("Paste the FULL address from the browser after approving: "))

        def wait(_timeout):
            return reader()
    else:
        redirect_uri, wait = (start_listener or start_loopback)()
    url = auth_url(client, redirect_uri, challenge, state, expected)
    out("Open this URL in a browser signed in as %s and allow both Gmail permissions:" % expected)
    out(url)
    if a.paste_redirect:
        out("(After approving, the browser shows a 'can't connect' page for 127.0.0.1: copy its full address.)")
    if not a.no_browser:
        try:
            (open_browser or webbrowser.open)(url)
        except Exception:  # noqa: BLE001
            pass
    got = wait(a.timeout)
    if not got:
        raise SystemExit("no redirect received within %d s; nothing saved. Re-run, or use --paste-redirect." % a.timeout)
    params = parse_redirect(got)
    check_state(params.get("state"), state)
    code = params.get("code")
    if not code:
        raise SystemExit("the redirect has no authorization code; nothing saved")
    tok = exchange_code(client, code, verifier, redirect_uri, opener)
    scopes = check_tokens(tok)
    verify_account(tok["access_token"], expected, opener)
    values = {"MNM_GMAIL_CLIENT_ID": client["client_id"], "MNM_GMAIL_CLIENT_SECRET": client["client_secret"],
              "MNM_GMAIL_REFRESH_TOKEN": tok["refresh_token"]}
    backup = save_secrets(a.secrets, a.backup_dir, values, replace=a.replace_gmail, now=now)
    out("verified account: %s" % expected)
    out("granted scopes: %s" % ", ".join(scopes))
    if backup:
        out("backup: %s" % backup)
    out("saved to %s: %s (values hidden)" % (a.secrets, ", ".join(KEYS)))
    out("next, push them to Render:")
    out("  " + NEXT_CMD)
    return list(KEYS)


def main():
    run(sys.argv[1:])


if __name__ == "__main__":
    main()
