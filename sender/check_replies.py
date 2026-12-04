#!/usr/bin/env python3
"""Reply / bounce / opt-out checker for the sending inboxes (IMAP, read-only on the mailbox).

    python3 check_replies.py               # check the last 7 days, update suppression.csv
    python3 check_replies.py --days 2
    python3 check_replies.py --dry-run     # classify + report only, write nothing
    python3 check_replies.py --eml a.eml   # classify local .eml files (no IMAP), for testing

What it does
  * Logs in to every enabled SMTP-transport inbox in config.json over IMAPS (the inbox's own imap_host/imap_port
    if set, else the global imap_host/imap_port from config.json; default imap.gmail.com:993)
    with the same app password send.py uses, and fetches with BODY.PEEK so nothing
    is marked read, moved or deleted.
  * An inbox with "transport": "gmail_api" (the business Gmail) is read through the Gmail API instead
    (OAuth scope gmail.readonly, GET requests only: users.messages.list, then users.messages.get
    format=metadata for the header pre-filter and format=raw only for candidates). No IMAP for it.
  * Hard bounces (DSN status 5.x.x) and opt-outs -> appended to ../suppression.csv
    (email,reason,date), de-duplicated. Soft bounces (4.x.x) are only reported.
  * Interested replies and other human replies are listed in replies-report.md for
    Michael. No reply is ever sent.
  * Message-IDs already processed are remembered in replies-state.json.
  * Exit code: 0 = every inbox with a credential was checked (inboxes without one are skipped, not errors);
    2 = at least one inbox failed (network/auth); everything read from the other inboxes is still applied and
    remembered, and deploy/worker.py retries later that day (up to 3 tries).
Most human replies go to mnmwebsitesforyou@gmail.com (Reply-To). That Gmail inbox is also the 10th
sending inbox (Gmail API) and holds all other business mail, so it has
"imap_scope": "ours_only": only headers are peeked first, and the only mail kept is (a) DSN bounces
for an address in our send log, (b) messages threaded (In-Reply-To/References) to a Message-ID in
our send log, (c) "unsubscribe" List-Unsubscribe mails from an address we emailed. Everything else
there is ignored (never suppressed, never reported, body never downloaded).
"""
import argparse
import email
import imaplib
import os
import re
import sys
from datetime import datetime, timedelta
from email import policy
from email.utils import parseaddr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mnm_common as C  # noqa: E402
from send import Config, get_secret, imap_endpoint, load_secrets, transport_name  # noqa: E402
import gmail_api as G  # noqa: E402


def gmail_client(creds):
    """Factory so tests can inject a fake Gmail API (no network in tests)."""
    return G.GmailClient(creds)

OPT_OUT_RE = re.compile(
    r"\b(unsubscribe|remove me|take me off|opt[ -]?out|stop emailing|stop e-mailing|do not (?:email|contact)|"
    r"don'?t (?:email|contact)|not interested|no thanks|no thank you|leave me alone|spam)\b", re.I)
INTERESTED_RE = re.compile(
    r"\b(interested|sounds good|let'?s (?:do|talk|see|set)|i'?d like to see|would like to see|show me|send (?:it|me|the)|"
    r"what time|when are you|set up a (?:call|zoom|time)|call me|give me a call|how much|what(?:'s| is) the (?:price|cost)|"
    r"tell me more|yes|sure)\b", re.I)
# Service / notification senders (Zoho welcome + sign-in alerts etc.): never replies, never opt-outs.
SYSTEM_SENDER_RE = re.compile(
    r"^(no-?reply|do-?not-?reply|donotreply)[^@]*@"
    r"|@([a-z0-9-]+\.)*(zoho\.com|zohoaccounts\.com|zohocorp\.com|zohomail\.com|render\.com|cloudflare\.com)$", re.I)
# SMTP enhanced status code anywhere in a bounce body, e.g. "550 5.1.1" or "#5.1.1"
ANY_STATUS_RE = re.compile(r"(?<![\d.])([45])\.(\d{1,3})\.(\d{1,3})(?![\d.])")
STOP_LINE_RE = re.compile(r"^\s*(?:please\s+)?stop[.!]*\s*$", re.I | re.M)   # the whole reply is just "stop"
OUR_FOOTER_RE = re.compile(r"^.*not interested\?\s*(?:just\s+)?reply.*$", re.I | re.M)       # our own opt-out line, quoted or not
AUTO_RE = re.compile(r"(out of (the )?office|automatic reply|auto[- ]?reply|autoreply|away from|vacation)", re.I)
STATUS_RE = re.compile(r"^Status:\s*([245])\.(\d{1,3})\.(\d{1,3})", re.I | re.M)
FINAL_RCPT_RE = re.compile(r"^(?:Final|Original)-Recipient:\s*(?:rfc822;)?\s*<?([^\s>]+@[^\s>]+)>?", re.I | re.M)
ADDR_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _text(msg):
    """Plain text of a message (prefers text/plain, falls back to stripped html)."""
    parts = []
    for part in msg.walk():
        ct = part.get_content_type()
        if ct in ("text/plain", "message/delivery-status", "text/rfc822-headers"):
            try:
                payload = part.get_payload(decode=True)
                if payload is None:  # message/delivery-status is a list of header blocks
                    payload = "\n".join(str(p) for p in part.get_payload()).encode()
                parts.append(payload.decode(part.get_content_charset() or "utf-8", errors="ignore"))
            except Exception:
                continue
    if not parts:
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                h = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", errors="ignore")
                parts.append(re.sub(r"<[^>]+>", " ", h))
    return "\n".join(parts)


def strip_quoted(body):
    out = []
    for line in body.splitlines():
        if re.match(r"^\s*On .+wrote:\s*$", line) or line.strip().startswith("-----Original Message"):
            break
        if line.lstrip().startswith(">"):
            continue
        out.append(line)
    return "\n".join(out).strip()


def classify(msg, our_sent=None):
    """Return dict(kind, email, detail). kind in:
    hard_bounce, soft_bounce, opt_out, interested, auto_reply, reply, ignore"""
    frm = parseaddr(msg.get("From", ""))[1].lower()
    subj = msg.get("Subject", "") or ""
    ctype = msg.get_content_type()
    report_type = (msg.get_param("report-type") or "").lower()
    is_dsn = (ctype == "multipart/report" and report_type == "delivery-status") or \
        re.match(r"(mailer-daemon|postmaster)@", frm) or \
        re.search(r"(delivery status notification|undeliver|returned mail|delivery has failed|mail delivery failed)", subj, re.I)
    text = _text(msg)
    if is_dsn:
        rcpt = FINAL_RCPT_RE.search(text)
        addr = rcpt.group(1).lower() if rcpt else ""
        if not addr and our_sent:
            for a in ADDR_RE.findall(text):
                if a.lower() in our_sent:
                    addr = a.lower()
                    break
        st = STATUS_RE.search(text) or ANY_STATUS_RE.search(text)
        if st:
            code = "%s.%s.%s" % st.groups()
            kind = "hard_bounce" if st.group(1) == "5" else "soft_bounce"
        else:  # Gmail's human-readable bounces without a status line
            perm = re.search(r"(address not found|does not exist|user unknown|unknown user|no such user|"
                             r"invalid (recipient|address)|recipient address rejected|user not found|"
                             r"wasn'?t delivered|permanent(ly)? fail|mailbox unavailable|\b55[0-4]\b)", text, re.I)
            code, kind = ("unknown", "hard_bounce" if perm else "soft_bounce")
            if kind == "soft_bounce":  # keep a short, address-free excerpt so unknown formats can be fixed
                code = "unknown: " + ADDR_RE.sub("<addr>", re.sub(r"\s+", " ", text))[:160]
        if not addr:
            return {"kind": "ignore", "email": "", "detail": "bounce with no recipient found"}
        return {"kind": kind, "email": addr, "detail": "DSN %s" % code}
    if SYSTEM_SENDER_RE.search(frm):
        return {"kind": "ignore", "email": frm, "detail": "service/notification sender"}
    if (msg.get("Auto-Submitted", "no").lower() != "no") or AUTO_RE.search(subj) or \
            msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return {"kind": "auto_reply", "email": frm, "detail": subj[:80]}
    body = OUR_FOOTER_RE.sub("", strip_quoted(text)).strip()
    if subj.strip().lower() == "unsubscribe" or OPT_OUT_RE.search(subj + "\n" + body[:600]) or STOP_LINE_RE.search(body[:600]):
        return {"kind": "opt_out", "email": frm, "detail": (body[:120] or subj).replace("\n", " ")}
    if INTERESTED_RE.search(body[:800]):
        return {"kind": "interested", "email": frm, "detail": body[:200].replace("\n", " ")}
    return {"kind": "reply", "email": frm, "detail": body[:200].replace("\n", " ")}


# --------------------------------------------------------------------------- #
# imap_scope "ours_only" (the business Gmail inbox: it also holds Stripe, Cloudflare, Search Console,
# client mail ...). Only mail provably about OUR cold emails is kept; everything else is "ignore".
# --------------------------------------------------------------------------- #
DSN_SUBJECT_RE = re.compile(r"(delivery status notification|undeliver|returned mail|delivery has failed|"
                            r"mail delivery failed)", re.I)
IGNORE_SCOPE = {"kind": "ignore", "email": "", "detail": "not about our cold emails (imap_scope ours_only)"}


def thread_refs(msg):
    return ((msg.get("In-Reply-To") or "") + " " + (msg.get("References") or "")).split()


def ours_only_candidate(msg, our_sent, sent_by_mid):
    """Header-only pre-filter, so the full body of unrelated mail is never downloaded.
    True for: a reply threaded to one of our Message-IDs, anything that looks like a DSN bounce,
    or a List-Unsubscribe mail ("unsubscribe" subject) from an address we emailed."""
    if any(r in sent_by_mid for r in thread_refs(msg)):
        return True
    frm = parseaddr(msg.get("From", ""))[1].lower()
    subj = msg.get("Subject", "") or ""
    if re.match(r"(mailer-daemon|postmaster)@", frm) or DSN_SUBJECT_RE.search(subj):
        return True
    if (msg.get("Content-Type") or "").lower().startswith("multipart/report"):
        return True
    return subj.strip().lower() == "unsubscribe" and C.norm_email(frm) in our_sent


def scope_ours_only(msg, result, our_sent, sent_by_mid):
    """Keep `result` only if the message is about a cold email we sent:
      (a) a DSN bounce whose recipient is an address in our send log,
      (b) a message whose In-Reply-To/References match a Message-ID in our send log,
      (c) a List-Unsubscribe mail (subject "unsubscribe", no thread headers) from an address we emailed.
    Anything else becomes kind "ignore" (never suppressed, never reported)."""
    if result["kind"] in ("hard_bounce", "soft_bounce"):
        return result if C.norm_email(result["email"]) in our_sent else dict(IGNORE_SCOPE)
    if any(r in sent_by_mid for r in thread_refs(msg)):
        return result
    if result["kind"] == "opt_out" and (msg.get("Subject", "") or "").strip().lower() == "unsubscribe" \
            and C.norm_email(result["email"]) in our_sent:
        return result
    return dict(IGNORE_SCOPE)


def apply_results(results, suppression_path, today, dry_run=False):
    """Write hard/permanent bounces + opt-outs to suppression.csv (permanent do-not-email list). Soft bounces are not added. Returns count added."""
    added = 0
    for r in results:
        if r["kind"] in ("hard_bounce", "opt_out") and r["email"]:
            reason = "bounce (%s)" % r["detail"] if r["kind"] == "hard_bounce" else "opt-out reply"
            if not dry_run and C.add_suppression(suppression_path, r["email"], reason, today):
                added += 1
            elif dry_run:
                added += 1
    return added


def apply_replied(results, suppression_path, today, own_addresses=(), dry_run=False):
    """Any human reply (interested or not) goes on the do-not-email list: add the sender, and the
    address we originally emailed in that thread (`thread_to`), to suppression.csv as 'replied'.
    Auto-replies, our own addresses and soft bounces never count. Separate from apply_results
    on purpose. Hard bounces and opt-outs are handled by apply_results."""
    own = {C.norm_email(a) for a in own_addresses} | {C.BUSINESS_EMAIL}
    added = 0
    for r in results:
        if r["kind"] not in ("reply", "interested"):
            continue
        for e in {C.norm_email(r.get("email")), C.norm_email(r.get("thread_to"))} - {""}:
            if e in own or "@" not in e:
                continue
            if dry_run:
                added += 1
            elif C.add_suppression(suppression_path, e, "replied (will not email again)", today):
                added += 1
    return added


def write_report(path, results, today):
    groups = {}
    for r in results:
        groups.setdefault(r["kind"], []).append(r)
    lines = ["# Sending-inbox check %s" % today, ""]
    for kind, title in [("interested", "Interested - flag for Michael"), ("reply", "Other replies - review"),
                        ("opt_out", "Opt-outs (added to suppression)"), ("hard_bounce", "Hard bounces (added to suppression)"),
                        ("soft_bounce", "Soft bounces (not suppressed)"), ("auto_reply", "Auto-replies (ignored)")]:
        rows = groups.get(kind, [])
        lines.append("## %s: %d" % (title, len(rows)))
        for r in rows:
            lines.append("- %s - %s (inbox %s)" % (r["email"], r["detail"], r.get("inbox", "")))
        lines.append("")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return "\n".join(lines)


def fetch_inbox(inbox, secret, days, seen, imap_host="imap.gmail.com", imap_cls=imaplib.IMAP4_SSL, imap_port=993,
                header_filter=None):
    """Read-only fetch (select readonly + BODY.PEEK: nothing is marked read, moved or deleted).
    With `header_filter` (a callable taking the parsed headers), headers are peeked first and the full
    message is only fetched when the filter returns True; unrelated mail is never downloaded or remembered."""
    since = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
    msgs = []
    M = imap_cls(imap_host, imap_port)
    try:
        M.login(inbox["address"], secret)
        M.select("INBOX", readonly=True)
        typ, data = M.search(None, "SINCE", since)
        for num in (data[0].split() if data and data[0] else []):
            if header_filter is not None:
                typ, h = M.fetch(num, "(BODY.PEEK[HEADER])")
                rawh = next((x[1] for x in h if isinstance(x, tuple)), None)
                if not rawh:
                    continue
                hm = email.message_from_bytes(rawh, policy=policy.default)
                if (hm.get("Message-ID", "") or "") in seen or not header_filter(hm):
                    continue
            typ, d = M.fetch(num, "(BODY.PEEK[])")
            raw = next((x[1] for x in d if isinstance(x, tuple)), None)
            if not raw:
                continue
            m = email.message_from_bytes(raw, policy=policy.default)
            mid = m.get("Message-ID", "") or "%s:%s" % (inbox["address"], num.decode())
            if mid in seen:
                continue
            msgs.append((mid, m))
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return msgs


def check_inbox(ib, secret, days, seen, cfg, our_sent, sent_by_mid, imap_cls=imaplib.IMAP4_SSL):
    """Fetch + classify one inbox. Returns a list of result dicts and adds processed Message-IDs to `seen`.
    Endpoint = the inbox's own imap_host/imap_port if set, else the global config values.
    "imap_scope": "ours_only" keeps only mail about our cold emails (see scope_ours_only)."""
    host, port = imap_endpoint(ib, cfg)
    ours_only = (ib.get("imap_scope") or "").lower() == "ours_only"
    hf = (lambda hm: ours_only_candidate(hm, our_sent, sent_by_mid)) if ours_only else None
    msgs = fetch_inbox(ib, secret, days, seen, imap_host=host, imap_port=port, imap_cls=imap_cls, header_filter=hf)
    return _classify_all(ib, msgs, ours_only, seen, our_sent, sent_by_mid)


def _classify_all(ib, msgs, ours_only, seen, our_sent, sent_by_mid):
    """Shared by the IMAP and Gmail API paths: classify, apply the ours_only scope, attach the thread's
    original recipient, remember the Message-ID."""
    results = []
    for mid, m in msgs:
        r = classify(m, our_sent)
        if ours_only:
            r = scope_ours_only(m, r, our_sent, sent_by_mid)
        refs = thread_refs(m)
        r["thread_to"] = next((sent_by_mid[x] for x in refs if x in sent_by_mid), "")
        r["inbox"] = ib["address"]
        results.append(r)
        seen.add(mid)
    return results


# --------------------------------------------------------------------------- #
# Gmail API path (inboxes with "transport": "gmail_api"; scope gmail.readonly; GET requests only)
# --------------------------------------------------------------------------- #
GMAIL_META_HEADERS = ("Message-ID", "In-Reply-To", "References", "From", "Subject", "Content-Type")
GMAIL_MAX_MESSAGES = 500


def gmail_query(days):
    """Everything newer than N days (Spam and Trash too: an opt-out Michael deleted still counts; the list call
    also sets includeSpamTrash=true, which the API needs for that), except our own sent mail, drafts and chats."""
    return "in:anywhere newer_than:%dd -in:sent -in:drafts -in:chats" % max(1, int(days))


def _headers_message(hdrs):
    lines = "".join("%s: %s\n" % (name, re.sub(r"[\r\n]+", " ", value)) for name, value in hdrs.items())
    return email.message_from_string(lines + "\n", policy=policy.default)


def fetch_gmail(ib, client, days, seen, header_filter=None, own_addresses=(), max_messages=GMAIL_MAX_MESSAGES):
    """Read-only: users.messages.list (paginated, bounded) -> users.messages.get format=metadata for the header
    pre-filter -> format=raw only for candidates. Nothing is modified, labelled, trashed or marked read.
    Unrelated mail is never downloaded or remembered."""
    own = {C.norm_email(a) for a in own_addresses}
    msgs = []
    for gid in client.list_ids(gmail_query(days), max_total=max_messages, include_spam_trash=True):
        meta = client.message_meta(gid, GMAIL_META_HEADERS)
        if {"SENT", "DRAFT"} & set(meta["labelIds"]):
            continue
        hm = _headers_message(meta["headers"])
        if C.norm_email(parseaddr(hm.get("From", ""))[1]) in own:
            continue  # our own mail (e.g. Michael answering a prospect) is never a reply or an opt-out
        mid = hm.get("Message-ID", "") or "gmail:%s:%s" % (ib["address"], gid)
        if mid in seen:
            continue
        if header_filter is not None and not header_filter(hm):
            continue
        m = email.message_from_bytes(client.get_raw(gid), policy=policy.default)
        msgs.append((mid, m))
    return msgs


def check_gmail_inbox(ib, client, days, seen, our_sent, sent_by_mid, own_addresses=()):
    """Same as check_inbox, through the Gmail API instead of IMAP. Same ours_only logic, same results."""
    ours_only = (ib.get("imap_scope") or "").lower() == "ours_only"
    hf = (lambda hm: ours_only_candidate(hm, our_sent, sent_by_mid)) if ours_only else None
    msgs = fetch_gmail(ib, client, days, seen, header_filter=hf, own_addresses=own_addresses)
    return _classify_all(ib, msgs, ours_only, seen, our_sent, sent_by_mid)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(C.SENDER_DIR, "config.json"))
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--eml", nargs="*", help="classify local .eml files instead of IMAP")
    a = ap.parse_args(argv)
    if a.eml is not None:
        a.dry_run = True  # local test files never change suppression.csv
    cfg = Config(a.config)
    today = datetime.now().date().isoformat()
    state_path = os.path.join(cfg.dir, "replies-state.json")
    state = C.load_json(state_path, {"seen": []})
    seen = set(state["seen"])
    sent_rows = [r for r in C.read_csv(cfg.send_log) if r.get("result") == "sent"]
    our_sent = {C.norm_email(r["to"]) for r in sent_rows}
    sent_by_mid = {(r.get("message_id") or "").strip(): C.norm_email(r["to"]) for r in sent_rows if r.get("message_id")}
    results = []
    if a.eml is not None:
        for p in a.eml:
            with open(p, "rb") as fh:
                m = email.message_from_bytes(fh.read(), policy=policy.default)
            r = classify(m, our_sent)
            r["inbox"] = os.path.basename(p)
            results.append(r)
    failed = []  # inboxes whose check raised (network, auth, ...): reported via the exit code, see below
    if a.eml is None:
        secrets = load_secrets(cfg.secrets)
        own = [i["address"] for i in cfg.inboxes] + [C.BUSINESS_EMAIL]
        for ib in cfg.inboxes:
            if transport_name(ib) == "gmail_api":  # Gmail API (OAuth, gmail.readonly); IMAP is not used here
                creds = G.load_creds(secrets)
                if not G.creds_complete(creds):
                    print("skip %s: no credential (%s missing)" % (ib["address"], ", ".join(G.missing_keys(creds))))
                    continue
                try:
                    results += check_gmail_inbox(ib, gmail_client(creds), a.days, seen, our_sent, sent_by_mid, own)
                except G.GmailAuthError as e:
                    failed.append(ib["address"])
                    print("ERROR %s: auth problem (%s)" % (ib["address"], e.label()))
                    if e.reason == "invalid_grant":
                        print("!! %s: %s" % (ib["address"], G.INVALID_GRANT_HINT))
                except G.GmailSoftError as e:  # message holds only a status code / exception class name
                    failed.append(ib["address"])
                    print("ERROR %s: %s" % (ib["address"], e))
                except Exception as e:
                    failed.append(ib["address"])
                    print("ERROR %s: %s" % (ib["address"], type(e).__name__))
                continue
            sec = get_secret(ib, secrets)
            if not sec:
                print("skip %s: no credential" % ib["address"])
                continue
            try:
                results += check_inbox(ib, sec, a.days, seen, cfg, our_sent, sent_by_mid)
            except Exception as e:
                failed.append(ib["address"])
                print("ERROR %s: %s" % (ib["address"], type(e).__name__))
    n = apply_results(results, cfg.suppression, today, dry_run=a.dry_run)
    n_replied = apply_replied(results, cfg.suppression, today, [i["address"] for i in cfg.inboxes], dry_run=a.dry_run)
    report = write_report(os.path.join(cfg.dir, "replies-report%s.md" % (".dryrun" if a.dry_run else "")), results, today)
    if not a.dry_run and a.eml is None:
        state["seen"] = sorted(seen)
        C.save_json_atomic(state_path, state)
    print(report)
    print("%s %d address(es) to suppression.csv" % ("would add" if a.dry_run else "added", n))
    print("%s %d replier(s) to suppression.csv (stops follow-ups)" % ("would add" if a.dry_run else "added", n_replied))
    if failed:
        # Everything that WAS read has been applied and remembered above. A non-zero exit makes deploy/worker.py
        # leave replies_done unset and retry later the same day (max 3 tries/day), so a transient error on one
        # inbox (e.g. ConnectionRefusedError) no longer skips that inbox until tomorrow.
        print("%d inbox(es) failed: %s - exit 2 so the worker retries" % (len(failed), ", ".join(failed)))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
