"""Gmail API client for the business Gmail inbox (transport "gmail_api"). Standard library only.

Why: Michael decided (2026-12-03) that the business Gmail gets no app password, no 2-Step Verification and no
password change, so that inbox sends through the Gmail API with an OAuth2 refresh token instead of SMTP.

Credentials (environment first, then secrets.env): MNM_GMAIL_CLIENT_ID, MNM_GMAIL_CLIENT_SECRET,
MNM_GMAIL_REFRESH_TOKEN. Scopes: gmail.send (send) and gmail.readonly (read-only reply/bounce checks).
Nothing here modifies, labels, trashes or deletes mail: the only write call is users.messages.send.

Errors (never contain tokens or response bodies):
  GmailAuthError (a PermissionError)  -> missing credential, invalid_grant, invalid_client, 401, 403 non-rate-limit.
                                         send.py treats it like an SMTP auth failure (inbox disabled for the run).
  GmailInvalidRecipient               -> HTTP 400 where Gmail clearly says the recipient address is invalid.
  GmailSoftError                      -> 429, 403 rate limits, 5xx, network, anything unclear (retry later).
"""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1"
CRED_KEYS = ("MNM_GMAIL_CLIENT_ID", "MNM_GMAIL_CLIENT_SECRET", "MNM_GMAIL_REFRESH_TOKEN")
SCOPES = ("https://www.googleapis.com/auth/gmail.send", "https://www.googleapis.com/auth/gmail.readonly")
INVALID_GRANT_HINT = "refresh token expired or revoked: re-run deploy/gmail_oauth_setup.py"
RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "quotaExceeded"}
INVALID_RCPT_RE = re.compile(r"invalid (to|cc|bcc) header|invalid recipient|recipient address(es)? (is |are )?invalid|"
                             r"invalid (email|e-mail) address", re.I)
TOKEN_EARLY_REFRESH = 120  # seconds before expiry when a cached access token is refreshed


class GmailError(Exception):
    pass


class GmailAuthError(GmailError, PermissionError):
    """Credential problem. `reason` is a short Google error code (safe to print), e.g. invalid_grant."""

    def __init__(self, reason):
        self.reason = _safe(reason) or "auth"
        super().__init__(self.label())

    def label(self):
        if self.reason == "invalid_grant":
            return "invalid_grant: " + INVALID_GRANT_HINT
        return self.reason


class GmailInvalidRecipient(GmailError):
    pass


class GmailSoftError(GmailError):
    pass


def _safe(s):
    """Keep only a short code-like string (our own reason labels, Gmail message ids). Never free text."""
    return re.sub(r"[^A-Za-z0-9_.-]", "", str(s or ""))[:40]


def _code(s):
    """An error code/reason taken FROM a Google response: accepted only if it looks like one (letters and '_',
    e.g. invalid_grant, rateLimitExceeded, RESOURCE_EXHAUSTED). Anything else becomes '' so a response that
    echoed a token or other opaque value can never leak even partially into logs or exceptions."""
    s = str(s or "")
    return s if re.fullmatch(r"[A-Za-z_]{1,40}", s) else ""


def _json(raw):
    try:
        j = json.loads((raw or b"").decode("utf-8"))
        return j if isinstance(j, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def load_creds(secrets):
    """The three OAuth values: environment first, then secrets.env. Missing values are ''."""
    return {k: (os.environ.get(k) or (secrets or {}).get(k) or "").strip() for k in CRED_KEYS}


def creds_complete(creds):
    return all(creds.get(k) for k in CRED_KEYS)


def missing_keys(creds):
    return [k for k in CRED_KEYS if not creds.get(k)]


def http(method, url, opener, headers=None, data=None, timeout=30):
    """One HTTP call. Returns (status, body_bytes). Network problems raise GmailSoftError (class name only)."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with opener(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:  # noqa: BLE001
            body = b""
        return e.code, body
    except Exception as e:  # noqa: BLE001 - URLError, timeouts, OSError, ...
        raise GmailSoftError("network: %s" % type(e).__name__)


def api_error(status, raw):
    """Map a non-2xx Gmail API response to an exception. Only status + Google reason codes are kept."""
    err = _json(raw).get("error")
    err = err if isinstance(err, dict) else {}
    reasons = {_code(r.get("reason")) for r in err.get("errors", []) if isinstance(r, dict)}
    reasons.discard("")
    gstatus = _code(err.get("status"))
    message = str(err.get("message") or "")  # only ever regex-tested, never printed
    first = sorted(reasons)[0] if reasons else gstatus
    if status == 401:
        return GmailAuthError("http_401")
    if status == 429 or (status == 403 and (reasons & RATE_REASONS or gstatus == "RESOURCE_EXHAUSTED")):
        return GmailSoftError("rate limited (HTTP %d %s)" % (status, first))
    if status == 403:
        return GmailAuthError("forbidden_" + (first or "403"))
    if status >= 500:
        return GmailSoftError("server error (HTTP %d)" % status)
    if status == 400 and INVALID_RCPT_RE.search(message):
        return GmailInvalidRecipient("invalid recipient (HTTP 400)")
    return GmailSoftError("HTTP %d %s" % (status, first))


def b64url(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii")


def b64url_decode(s):
    """Gmail's base64url "raw" (padding optional). Whitespace/line breaks and existing '=' padding are tolerated,
    and standard-alphabet '+' '/' decode too, so a format variation never drops a bounce or reply."""
    s = re.sub(r"[\s=]", "", str(s or ""))
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class GmailClient:
    """Access-token cache + the handful of Gmail API calls we use. `opener` is injectable for tests."""

    def __init__(self, creds, opener=None, clock=None):
        self.creds = dict(creds)
        self.opener = opener or urllib.request.urlopen
        self.clock = clock or time.time
        self._token, self._exp = None, 0.0

    # ---- OAuth ------------------------------------------------------------
    def access_token(self):
        if self._token and self.clock() < self._exp:
            return self._token
        if not creds_complete(self.creds):
            raise GmailAuthError("missing_credential")
        data = urllib.parse.urlencode({"client_id": self.creds["MNM_GMAIL_CLIENT_ID"],
                                       "client_secret": self.creds["MNM_GMAIL_CLIENT_SECRET"],
                                       "refresh_token": self.creds["MNM_GMAIL_REFRESH_TOKEN"],
                                       "grant_type": "refresh_token"}).encode()
        status, raw = http("POST", TOKEN_URL, self.opener,
                           {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, data)
        j = _json(raw)
        if status == 200 and j.get("access_token"):
            self._token = j["access_token"]
            try:
                life = int(j.get("expires_in", 3600))
            except (TypeError, ValueError):
                life = 3600
            self._exp = self.clock() + max(0, life - TOKEN_EARLY_REFRESH)
            return self._token
        code = _code(j.get("error") if isinstance(j.get("error"), str) else "")
        if status in (400, 401, 403) and code != "temporarily_unavailable":
            # 4xx from the token endpoint is always a credential/client problem (invalid_grant, invalid_client,
            # invalid_request, ...): auth path, never an endless soft retry. Unnameable bodies -> "token_error".
            raise GmailAuthError(code or "token_error")
        raise GmailSoftError("token endpoint HTTP %d" % status)

    def invalidate(self):
        self._token, self._exp = None, 0.0

    # ---- Gmail API ----------------------------------------------------------
    def api(self, method, path, params=None, body=None, _retry=True):
        url = API + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        headers = {"Authorization": "Bearer " + self.access_token(), "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        status, raw = http(method, url, self.opener, headers, data)
        if status == 401 and _retry:  # cached token revoked/expired early: refresh once, then give up
            self.invalidate()
            return self.api(method, path, params, body, _retry=False)
        if 200 <= status < 300:
            return _json(raw)
        raise api_error(status, raw)

    def send_raw(self, raw_bytes):
        """users.messages.send. Returns the Gmail message id (success = HTTP 200 with an id)."""
        j = self.api("POST", "/users/me/messages/send", body={"raw": b64url(raw_bytes)})
        gid = j.get("id")
        if not gid:
            raise GmailSoftError("send returned no id")
        return str(gid)

    def profile_email(self):
        return str(self.api("GET", "/users/me/profile").get("emailAddress") or "")

    def list_ids(self, q, max_total=500, page_size=100, include_spam_trash=False):
        """users.messages.list, paginated and bounded. Read-only. include_spam_trash sets the API's
        includeSpamTrash (by default the API leaves SPAM and TRASH out whatever the query says)."""
        ids, token = [], None
        while len(ids) < max_total:
            params = {"q": q, "maxResults": min(page_size, max_total - len(ids))}
            if include_spam_trash:
                params["includeSpamTrash"] = "true"
            if token:
                params["pageToken"] = token
            j = self.api("GET", "/users/me/messages", params)
            ids += [m["id"] for m in j.get("messages", []) if isinstance(m, dict) and m.get("id")]
            token = j.get("nextPageToken")
            if not token:
                break
        return ids[:max_total]

    def message_meta(self, gid, headers):
        """users.messages.get format=metadata -> {"labelIds": [...], "headers": {lower-name: value}}. Read-only."""
        j = self.api("GET", "/users/me/messages/%s" % urllib.parse.quote(str(gid), safe=""),
                     {"format": "metadata", "metadataHeaders": list(headers)})
        hdrs = {}
        for h in (j.get("payload") or {}).get("headers", []):
            if isinstance(h, dict) and h.get("name"):
                hdrs.setdefault(h["name"].lower(), str(h.get("value") or ""))
        return {"labelIds": list(j.get("labelIds") or []), "headers": hdrs}

    def get_raw(self, gid):
        """users.messages.get format=raw -> RFC 822 bytes. Read-only."""
        j = self.api("GET", "/users/me/messages/%s" % urllib.parse.quote(str(gid), safe=""), {"format": "raw"})
        return b64url_decode(j.get("raw"))
