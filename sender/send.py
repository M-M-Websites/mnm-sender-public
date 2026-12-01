#!/usr/bin/env python3
"""M&M Websites multi-inbox cold-email sender (one first email per business + 2 same-thread follow-ups).

DEFAULT IS DRY-RUN. Nothing is sent unless ALL of these are true:
  * you pass --live on the command line,
  * config.json has "live_enabled": true,
  * config.json has a real "mailing_address" (not the {MAILING_ADDRESS} placeholder),
  * the inbox has a password in the environment / secrets.env.

Commands
  python3 send.py enqueue drafts.json [--no-dns]    verify + dedupe drafts into queue-v2.json
  python3 send.py status                            today's caps, sent counts, queue sizes
  python3 send.py run [--simulate] [--once] [--max N]          dry-run (default)
  python3 send.py run --live                        real sending (see gates above)
  python3 send.py preview <queue-index> [--step N]  print the exact message that would go out (N = follow-up)
  python3 send.py mark-replied EMAIL...             someone replied: stop their follow-ups (writes suppression.csv)

Follow-ups (config "followups": {"enabled": true, ...}): at most 2, same inbox, same thread
(In-Reply-To/References + "Re: <subject>"), one-liners from cold_template.FOLLOWUP_TEXTS, due 3 and
7 business days after the first email. They stop on any reply, opt-out or bounce: all of those end
up in suppression.csv (check_replies.py, mark-replied) and are re-checked right before every send.
Drafts are linted (cold_lint.py) at enqueue and again right before sending.

Draft format (JSON list), same keys as ../queue.json:
  {"to", "subject", "body", "business", "state", "batch_date"}
The body must NOT contain the footer; send.py appends the opt-out line + mailing address.
Optional keys: "from" (pin one of our inbox addresses) and, for a one-off after-hours batch,
"send_now": true + "send_now_until": "<ISO timestamp with offset>" (bypasses ONLY the hours/weekday
window until that time; suppression, dedupe, lint, verifier and daily caps still apply).

Files (all inside sender/ unless config says otherwise):
  config.json        real config (gitignored).  config.example.json is the template.
  secrets.env        KEY=VALUE app passwords (gitignored, chmod 600).  Env vars win.
  queue-v2.json      the new sender's own queue (the live routine's ../queue.json is never written)
  send-log.csv       one row per attempt (live and dry-run, marked in the "mode" column)
  state.json         per-inbox counts + next allowed send time (state.dryrun.json in dry-run)
"""
import argparse
import os
import random
import re
import smtplib
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cold_lint as L  # noqa: E402
import cold_template as T  # noqa: E402
import mnm_common as C  # noqa: E402
import verify_email  # noqa: E402

LOG_FIELDS = ["timestamp", "mode", "inbox", "to", "business", "state", "subject",
              "message_id", "result", "detail"]

# Content rules from TEMPLATE.md / Michael (checked again right before every send).
BANNED_PATTERNS = [
    (re.compile(r"\bpreview\b", re.I), "says 'preview'"),
    (re.compile(r"\$\s?\d"), "mentions a price"),
    (re.compile(r"\b(mockup|mock-up|concept)\b", re.I), "calls the site a mockup/concept"),
    (re.compile(r"\[[^\]]+\]"), "leftover [placeholder]"),
    (re.compile(r"\{(?!PARTNER\})[A-Z_]+\}"), "leftover {PLACEHOLDER}"),
]
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"')\]]+", re.I)


class Config:
    def __init__(self, path):
        cfg = C.load_json(path, None)
        if cfg is None:
            raise SystemExit("No config at %s. Copy config.example.json to config.json." % path)
        self.raw = cfg
        self.dir = os.path.dirname(os.path.abspath(path))

        def p(key, default):
            v = cfg.get("paths", {}).get(key, default)
            return v if os.path.isabs(v) else os.path.normpath(os.path.join(self.dir, v))
        self.suppression = p("suppression_csv", "../suppression.csv")
        self.leads = p("leads_csv", "../leads.csv")
        self.legacy_queue = p("legacy_queue_json", "../queue.json")
        self.queue = p("queue_json", "queue-v2.json")
        self.send_log = p("send_log_csv", "send-log.csv")
        self.state = p("state_json", "state.json")
        self.secrets = p("secrets_env", "secrets.env")
        self.live_enabled = bool(cfg.get("live_enabled", False))
        self.mailing_address = cfg.get("mailing_address", C.ADDRESS_PLACEHOLDER)
        self.reply_to = cfg.get("reply_to", C.BUSINESS_EMAIL)
        self.from_name = cfg.get("from_name", "Michael Abate")
        self.footer_tpl = cfg.get("footer", DEFAULT_FOOTER)
        self.followup_footer_tpl = cfg.get("followup_footer", DEFAULT_FOLLOWUP_FOOTER)
        self.allowed_urls = cfg.get("allowed_urls", [])
        self.personas = dict(T.PERSONAS)
        for k, v in (cfg.get("personas") or {}).items():
            self.personas[k] = dict(self.personas.get(k, {}), **v)
        fu = cfg.get("followups") or {}
        self.followups_enabled = bool(fu.get("enabled", False))   # off unless the config opts in
        self.followup_steps = fu.get("steps") or [{"after_business_days": 3}, {"after_business_days": 7}]
        self.followup_min_gap = int(fu.get("min_gap_business_days", 2))
        self.inboxes = [i for i in cfg.get("inboxes", []) if i.get("enabled", True)]
        self.ramp = cfg.get("ramp", {"start": 10, "step": 3, "every_days": 3, "max": 30})
        self.gap = cfg.get("gap_minutes", [3, 9])
        self.global_gap = cfg.get("global_gap_seconds", [20, 90])
        self.hours = cfg.get("business_hours", {"start": "09:00", "end": "16:30"})
        self.skip_dates = cfg.get("skip_dates", [])
        self.daily_total_cap = int(cfg.get("daily_total_cap", 270))
        self.update_leads_csv = bool(cfg.get("update_leads_csv", False))
        self.smtp_host = cfg.get("smtp_host", "smtp.gmail.com")
        self.smtp_port = int(cfg.get("smtp_port", 587))
        self.imap_host = cfg.get("imap_host", "imap.gmail.com")
        self.imap_port = int(cfg.get("imap_port", 993))

    def address_ready(self):
        a = (self.mailing_address or "").strip()
        return bool(a) and C.ADDRESS_PLACEHOLDER not in a


DEFAULT_FOOTER = ("\n\n{SENDER_NAME}\nM&M Websites, {SENDER_TOWN}\nmnmwebsitesforyou.com\n\n{MAILING_ADDRESS}\n"
                  "Not interested? Reply \"no thanks\" and I won't email you again.")
DEFAULT_FOLLOWUP_FOOTER = ("\n\n{SENDER_NAME}\n\n{MAILING_ADDRESS}\n"
                           "Not interested? Reply \"no thanks\" and I won't email you again.")


# --------------------------------------------------------------------------- #
# Secrets (never printed)
# --------------------------------------------------------------------------- #
def load_secrets(path):
    out = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def secret_key(inbox):
    return inbox.get("password_env") or (
        "MNM_SMTP_PASSWORD_" + re.sub(r"[^A-Z0-9]", "_", inbox["address"].upper()))


def get_secret(inbox, secrets):
    k = secret_key(inbox)
    return os.environ.get(k) or secrets.get(k)


# --------------------------------------------------------------------------- #
# Message building + content checks
# --------------------------------------------------------------------------- #
def content_problems(item, cfg):
    probs = []
    text = (item.get("subject", "") + "\n" + item.get("body", ""))
    for rx, why in BANNED_PATTERNS:
        if rx.search(text):
            probs.append(why)
    for u in URL_RE.findall(item.get("body", "")):
        if u.rstrip(".,") not in cfg.allowed_urls:
            probs.append("link not on the allowed list: %s" % u)
    if "not interested" in item.get("body", "").lower() or C.ADDRESS_PLACEHOLDER in item.get("body", ""):
        probs.append("body already has a footer; send.py adds it")
    if "already built" not in item.get("body", "").lower():
        probs.append("missing the 'already built a full website' line")
    errs, _warns = L.lint_draft(item, list(cfg.personas.values()))
    probs += ["cold-email lint: " + e for e in errs]
    for k in ("to", "subject", "body", "business", "state"):
        if not (item.get(k) or "").strip():
            probs.append("missing %s" % k)
    fr = item.get("from")
    if fr and fr.lower() not in {i["address"].lower() for i in cfg.inboxes}:
        probs.append("'from' is not one of our enabled inboxes")
    if item.get("send_now") and not C.send_now_active(item, datetime.now(timezone.utc) - timedelta(days=3650)):
        probs.append("send_now needs a valid timezone-aware send_now_until")
    return probs


def build_message(item, inbox, cfg, now, step=0):
    """step 0 = the first email; step N = follow-up N, sent in the same thread as the first."""
    msg = EmailMessage()
    domain = inbox["address"].rsplit("@", 1)[1]
    msg["From"] = formataddr((inbox.get("from_name") or cfg.from_name, inbox["address"]))
    msg["To"] = item["to"]
    subject = item["subject"]
    if step:
        if not subject.lower().startswith("re:"):
            subject = "Re: " + subject
        msg["In-Reply-To"] = item["message_id"]
        msg["References"] = item["message_id"]
    msg["Subject"] = subject
    msg["Date"] = format_datetime(now)
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["Reply-To"] = cfg.reply_to
    msg["List-Unsubscribe"] = "<mailto:%s?subject=unsubscribe>" % inbox["address"]
    address = cfg.mailing_address if cfg.address_ready() else C.ADDRESS_PLACEHOLDER
    tpl = cfg.followup_footer_tpl if step else cfg.footer_tpl
    footer = T.render_footer(tpl, inbox, address, cfg.personas)
    text = T.FOLLOWUP_TEXTS[step] if step else T.render_body(item["body"], inbox, cfg.personas)
    msg.set_content(text.rstrip() + footer)
    return msg


# --------------------------------------------------------------------------- #
# Clocks: real (sleeps) or simulated (jumps ahead, for dry-runs/tests)
# --------------------------------------------------------------------------- #
class RealClock:
    def now(self):
        return datetime.now(timezone.utc)

    def sleep(self, seconds):
        time.sleep(max(0, seconds))


class SimClock:
    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += timedelta(seconds=max(1, seconds))


# --------------------------------------------------------------------------- #
# Transport
# --------------------------------------------------------------------------- #
class SmtpTransport:
    """Real SMTP (STARTTLS on 587). auth: app_password (default) or oauth2 (placeholder)."""

    def __init__(self, cfg, secrets):
        self.cfg, self.secrets = cfg, secrets

    def send(self, inbox, msg):
        auth = inbox.get("auth", "app_password")
        secret = get_secret(inbox, self.secrets)
        if not secret:
            raise PermissionError("no credential for %s (set %s)" % (inbox["address"], secret_key(inbox)))
        ctx = ssl.create_default_context()
        with smtplib.SMTP(self.cfg.smtp_host, self.cfg.smtp_port, timeout=60) as s:
            s.ehlo()
            s.starttls(context=ctx)
            s.ehlo()
            if auth == "oauth2":
                # Placeholder: secret must be a fresh OAuth2 access token (scope https://mail.google.com/).
                # Token refresh is not implemented; use app passwords unless Workspace blocks them.
                import base64
                tok = base64.b64encode(("user=%s\1auth=Bearer %s\1\1" % (inbox["address"], secret)).encode()).decode()
                code, resp = s.docmd("AUTH", "XOAUTH2 " + tok)
                if code != 235:
                    raise smtplib.SMTPAuthenticationError(code, resp)
            else:
                s.login(inbox["address"], secret)
            refused = s.send_message(msg)
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)


class DryRunTransport:
    def __init__(self):
        self.sent = []

    def send(self, inbox, msg):
        self.sent.append((inbox["address"], msg))


# --------------------------------------------------------------------------- #
# Sender
# --------------------------------------------------------------------------- #
class Sender:
    def __init__(self, cfg, mode="dry-run", clock=None, transport=None, rng=None, out=print):
        assert mode in ("dry-run", "live")
        self.cfg, self.mode = cfg, mode
        self.clock = clock or RealClock()
        self.rng = rng or random.Random()
        self.out = out
        if mode == "live":
            self.transport = transport or SmtpTransport(cfg, load_secrets(cfg.secrets))
            self.state_path = cfg.state
            self.queue_path = cfg.queue
        else:
            # Dry-run never touches SMTP, the real state, or the real queue statuses.
            self.transport = transport if isinstance(transport, DryRunTransport) else DryRunTransport()
            self.state_path = cfg.state.replace(".json", ".dryrun.json")
            self.queue_path = cfg.queue
        self.state = C.load_json(self.state_path, {"inboxes": {}, "days": {}})
        self.queue = C.load_json(self.queue_path, [])
        self.dry_status = {}  # dry-run outcomes kept in memory only
        self.dry_fu = {}      # dry-run follow-ups sent this run: queue index -> [steps]
        self.suppression = C.load_suppression(cfg.suppression)
        self.history = C.History(cfg.leads, cfg.legacy_queue, cfg.send_log)
        self.disabled = set()

    # ---- state helpers -------------------------------------------------- #
    def _inbox_state(self, addr, today):
        st = self.state["inboxes"].setdefault(addr, {})
        if st.get("day") != today:
            st["day"], st["sent_today"] = today, 0
        return st

    def inbox_cap(self, inbox, today_date):
        start = datetime.strptime(inbox.get("start_date", today_date.isoformat()), "%Y-%m-%d").date()
        if today_date < start:
            return 0
        ramp = dict(self.cfg.ramp)
        ramp["max"] = min(ramp["max"], int(inbox.get("max_per_day", ramp["max"])))
        return C.ramp_cap(start, today_date, ramp)

    def _today(self):
        # Caps reset at midnight US Eastern (earliest US business day).
        from zoneinfo import ZoneInfo
        return self.clock.now().astimezone(ZoneInfo("America/New_York")).date()

    def total_sent_today(self):
        return self.state["days"].get(self._today().isoformat(), 0)

    def pick_inbox(self, only=None):
        """Least-used inbox that is under its cap and not cooling down; `only` pins one address
        (a draft's optional "from")."""
        now, today = self.clock.now(), self._today()
        best, earliest = None, None
        for ib in self.cfg.inboxes:
            a = ib["address"]
            if only and a.lower() != only.lower():
                continue
            if a in self.disabled:
                continue
            st = self._inbox_state(a, today.isoformat())
            if st["sent_today"] >= self.inbox_cap(ib, today):
                continue
            nxt = datetime.fromisoformat(st["next_at"]) if st.get("next_at") else None
            if nxt and nxt > now:
                earliest = nxt if earliest is None or nxt < earliest else earliest
                continue
            if best is None or st["sent_today"] < self._inbox_state(best["address"], today.isoformat())["sent_today"]:
                best = ib
        return best, earliest

    def status_of(self, i):
        return self.dry_status.get(i) or self.queue[i].get("status", "queued")

    def set_status(self, i, status, **extra):
        if self.mode == "dry-run":
            self.dry_status[i] = status
            return
        self.queue[i]["status"] = status
        self.queue[i].update(extra)
        C.save_json_atomic(self.queue_path, self.queue)

    def log(self, inbox, item, msg_id, result, detail=""):
        C.append_csv(self.cfg.send_log, LOG_FIELDS, {
            "timestamp": self.clock.now().astimezone().isoformat(timespec="seconds"),
            "mode": self.mode, "inbox": inbox or "", "to": item.get("to", ""),
            "business": item.get("business", ""), "state": item.get("state", ""),
            "subject": item.get("subject", ""), "message_id": msg_id or "",
            "result": result, "detail": detail})

    # ---- gate checks ---------------------------------------------------- #
    def blockers(self, item):
        """Hard reasons this item must never be sent. Checked right before every send."""
        why = []
        if C.is_suppressed(item.get("to"), self.suppression):
            why.append("suppressed")
        c = self.history.contacted(item.get("to"), item.get("business"))
        if c:
            why.append(c)
        why += content_problems(item, self.cfg)
        v = item.get("verify_status")
        if v and v != "ok":
            why.append("verifier: %s" % v)
        return why

    def live_gate(self):
        probs = []
        if not self.cfg.live_enabled:
            probs.append('config "live_enabled" is false')
        if not self.cfg.address_ready():
            probs.append("mailing_address is not set")
        if not self.cfg.inboxes:
            probs.append("no enabled inboxes")
        return probs

    # ---- follow-ups (same thread, from the same inbox) ------------------- #
    def followups_done(self, i):
        done = [f.get("step") for f in (self.queue[i].get("followups") or [])]
        return sorted(set(done) | set(self.dry_fu.get(i, [])))

    def followup_blockers(self, i, step):
        """Hard reasons this follow-up must not go out (checked right before every send)."""
        item = self.queue[i]
        why = []
        if C.is_suppressed(item.get("to"), self.suppression):
            why.append("suppressed (opt-out, bounce or replied)")
        if item.get("status") != "sent" or item.get("replied") or item.get("followups_stopped"):
            why.append("not an active sent thread")
        if not item.get("message_id", "").startswith("<"):
            why.append("no Message-ID to thread on")
        if item.get("sent_from") not in {ib["address"] for ib in self.cfg.inboxes}:
            why.append("original was not sent from one of our inboxes")
        errs, _ = L.lint_followup("Re: " + item.get("subject", ""), T.FOLLOWUP_TEXTS.get(step, ""), step)
        why += ["follow-up lint: " + e for e in errs]
        return why

    def followups_due(self, now):
        """[(queue_index, step)] whose time has come (business days since the first email, ET)."""
        if not self.cfg.followups_enabled:
            return []
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        today = now.astimezone(et).date()
        out = []
        for i, it in enumerate(self.queue):
            if it.get("status") != "sent" or not it.get("sent_at") or not it.get("sent_from") \
                    or it.get("replied") or it.get("followups_stopped"):
                continue
            done = self.followups_done(i)
            step = len(done) + 1
            if step > len(self.cfg.followup_steps):
                continue
            try:
                first = datetime.fromisoformat(it["sent_at"]).astimezone(et).date()
            except ValueError:
                continue
            need = int(self.cfg.followup_steps[step - 1].get("after_business_days", 3))
            if C.business_days_between(first, today) < need:
                continue
            if step > 1:
                prev = [f for f in (it.get("followups") or []) if f.get("step") == step - 1]
                if prev:
                    pd = datetime.fromisoformat(prev[-1]["sent_at"]).astimezone(et).date()
                    if C.business_days_between(pd, today) < self.cfg.followup_min_gap:
                        continue
            out.append((i, step))
        return out

    def inbox_ready(self, addr, now):
        for ib in self.cfg.inboxes:
            if ib["address"] != addr or addr in self.disabled:
                continue
            today = self._today()
            st = self._inbox_state(addr, today.isoformat())
            if st["sent_today"] >= self.inbox_cap(ib, today):
                return None
            nxt = datetime.fromisoformat(st["next_at"]) if st.get("next_at") else None
            if nxt and nxt > now:
                return None
            return ib
        return None

    def record_followup(self, i, step, mid, now):
        if self.mode == "dry-run":
            self.dry_fu.setdefault(i, []).append(step)
            return
        self.queue[i].setdefault("followups", []).append(
            {"step": step, "sent_at": now.astimezone().isoformat(timespec="seconds"), "message_id": mid})
        C.save_json_atomic(self.queue_path, self.queue)

    def stop_followups(self, i, why):
        if self.mode == "live":
            self.queue[i]["followups_stopped"] = why
            C.save_json_atomic(self.queue_path, self.queue)
        else:
            self.dry_fu.setdefault(i, []).extend(range(1, len(self.cfg.followup_steps) + 1))

    # ---- main loop ------------------------------------------------------ #
    def run(self, once=False, max_sends=None, idle_exit_after=timedelta(minutes=30)):
        if self.mode == "live":
            g = self.live_gate()
            if g:
                raise SystemExit("Refusing to send live: " + "; ".join(g))
        sent = 0
        idle_since = None
        while True:
            # refresh suppression each loop so a fresh opt-out is honoured immediately
            self.suppression = C.load_suppression(self.cfg.suppression)
            if max_sends is not None and sent >= max_sends:
                break
            if self.total_sent_today() >= self.cfg.daily_total_cap:
                self.out("daily total cap reached (%d)" % self.cfg.daily_total_cap)
                break
            pending = [i for i in range(len(self.queue)) if self.status_of(i) == "queued"]
            now = self.clock.now()
            due_fu = self.followups_due(now)
            if not pending and not due_fu:
                self.out("queue empty")
                break
            # drop blocked items first
            for i in list(pending):
                why = self.blockers(self.queue[i])
                if why:
                    self.set_status(i, "skipped", skip_reason="; ".join(why))
                    self.log("", self.queue[i], "", "skipped", "; ".join(why))
                    pending.remove(i)
            ready = [i for i in pending if C.send_now_active(self.queue[i], now) or C.in_business_hours(
                now, self.queue[i].get("state"), self.cfg.hours["start"], self.cfg.hours["end"],
                self.cfg.skip_dates)]
            # follow-ups go first: same inbox and thread as the first email, one-liners
            fu_pick = None
            for i, step in due_fu:
                why = self.followup_blockers(i, step)
                if why:
                    self.log(self.queue[i].get("sent_from", ""), self.queue[i], "", "skipped",
                             "followup %d blocked: %s" % (step, "; ".join(why)))
                    self.stop_followups(i, "; ".join(why))
                    continue
                if not C.in_business_hours(now, self.queue[i].get("state"), self.cfg.hours["start"],
                                           self.cfg.hours["end"], self.cfg.skip_dates):
                    continue
                ib = self.inbox_ready(self.queue[i]["sent_from"], now)
                if ib is not None:
                    fu_pick = (i, step, ib)
                    break
            if fu_pick:
                idle_since = None
                g = self.state.get("global_next_at")
                if g and datetime.fromisoformat(g) > now:
                    self.clock.sleep((datetime.fromisoformat(g) - now).total_seconds())
                    continue
                if self.send_one(fu_pick[0], self.queue[fu_pick[0]], fu_pick[2], step=fu_pick[1]):
                    sent += 1
                    if once:
                        break
                continue
            if not pending:
                idle_since = idle_since or now
                if once or now - idle_since >= idle_exit_after:
                    self.out("no follow-up is sendable right now")
                    break
                self.clock.sleep(60)
                continue
            # first ready draft whose inbox is free (a draft's optional "from" pins its inbox)
            inbox, earliest, i = None, None, (ready[0] if ready else None)
            for j in ready:
                ib_j, e_j = self.pick_inbox(only=self.queue[j].get("from"))
                if e_j is not None and (earliest is None or e_j < earliest):
                    earliest = e_j
                if ib_j is not None:
                    inbox, i = ib_j, j
                    break
            if not ready:
                inbox, earliest = self.pick_inbox()
            g = self.state.get("global_next_at")
            if inbox is not None and g and datetime.fromisoformat(g) > now:
                self.clock.sleep((datetime.fromisoformat(g) - now).total_seconds())
                continue
            if not ready or inbox is None:
                if inbox is None and earliest is None:
                    self.out("all inboxes at today's cap")
                    break
                idle_since = idle_since or now
                if once or now - idle_since >= idle_exit_after:
                    self.out("nothing sendable right now (outside recipients' hours or inboxes cooling down)")
                    break
                wait = (earliest - now).total_seconds() if (inbox is None and earliest) else 60
                self.clock.sleep(min(max(wait, 1), 300))
                continue
            idle_since = None
            item = self.queue[i]
            ok = self.send_one(i, item, inbox)
            if ok:
                sent += 1
                if once:
                    break
        return sent

    def send_one(self, i, item, inbox, step=0):
        now = self.clock.now()
        today = self._today().isoformat()
        addr = inbox["address"]
        msg = build_message(item, inbox, self.cfg, now, step=step)
        mid = msg["Message-ID"]
        final = L.lint_rendered(msg.get_content())
        if final:
            self.log(addr, item, mid, "skipped", ("followup %d: " % step if step else "") + "; ".join(final))
            if step:
                self.stop_followups(i, "; ".join(final))
            else:
                self.set_status(i, "skipped", skip_reason="; ".join(final))
            return False
        st = self._inbox_state(addr, today)
        try:
            self.transport.send(inbox, msg)
        except (smtplib.SMTPAuthenticationError, PermissionError) as e:
            self.disabled.add(addr)
            self.log(addr, item, mid, "error", "auth problem; inbox disabled for this run: %s" % type(e).__name__)
            self.out("AUTH PROBLEM on %s - inbox disabled for this run" % addr)
            return False
        except smtplib.SMTPRecipientsRefused as e:
            code = next(iter(e.recipients.values()))[0] if e.recipients else 0
            if 500 <= code < 600:
                C.add_suppression(self.cfg.suppression, item["to"], "hard bounce at send (%d)" % code, today)
                self.set_status(i, "bounced", bounce_note="refused %d at send" % code)
            self.log(addr, item, mid, "refused", ("followup %d: " % step if step else "") + str(code))
            return False
        except Exception as e:  # network etc. -> leave queued, back off this inbox
            st["next_at"] = (now + timedelta(minutes=15)).isoformat()
            self.log(addr, item, mid, "error", "%s: %s" % (type(e).__name__, str(e)[:200]))
            self._save_state()
            return False
        st["sent_today"] += 1
        gap = self.rng.uniform(self.cfg.gap[0], self.cfg.gap[1])
        st["next_at"] = (now + timedelta(minutes=gap)).isoformat()
        self.state["days"][today] = self.state["days"].get(today, 0) + 1
        self.state["global_next_at"] = (now + timedelta(seconds=self.rng.uniform(*self.cfg.global_gap))).isoformat()
        if step:
            self.record_followup(i, step, mid, now)
        else:
            self.history.mark(item["to"], item["business"])
            if self.mode == "live" and self.cfg.update_leads_csv:
                mark_lead_sent(self.cfg.leads, item["to"], today)
            self.set_status(i, "sent", sent_at=now.astimezone().isoformat(timespec="seconds"),
                            message_id=mid, sent_from=addr)
        note = ("followup %d" % step) if step else ""
        self.log(addr, item, mid, "would_send" if self.mode == "dry-run" else "sent",
                 ("dry-run, nothing sent" if self.mode == "dry-run" else "") + ((" " if self.mode == "dry-run" and note else "") + note))
        self.out("%s %s -> %s (%s) via %s%s" % ("[DRY]" if self.mode == "dry-run" else "SENT",
                                                 now.astimezone().strftime("%a %H:%M %Z"),
                                                 item["to"], item["business"], addr,
                                                 " [follow-up %d]" % step if step else ""))
        self._save_state()
        return True

    def _save_state(self):
        C.save_json_atomic(self.state_path, self.state)


def mark_lead_sent(leads_path, to, today):
    """Optional (config update_leads_csv): flip leads.csv email_status to 'sent' so the
    old routine and tools/preflight.py also see the send. Off by default."""
    import csv
    rows = C.read_csv(leads_path)
    if not rows:
        return False
    hit = False
    for r in rows:
        if C.norm_email(r.get("email")) == C.norm_email(to) and r.get("email_status") != "sent":
            r["email_status"], r["contact_date"] = "sent", r.get("contact_date") or today
            hit = True
    if hit:
        tmp = leads_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, leads_path)
    return hit


def acquire_lock(path):
    """Single-instance lock so overlapping cron runs can't double-send."""
    import fcntl
    fh = open(path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another send.py run is already going (lock %s)" % path)
    return fh


# --------------------------------------------------------------------------- #
# Enqueue (verify + dedupe drafts before they enter queue-v2.json)
# --------------------------------------------------------------------------- #
def enqueue(cfg, drafts, resolver=None, out=print):
    queue = C.load_json(cfg.queue, [])
    supp = C.load_suppression(cfg.suppression)
    hist = C.History(cfg.leads, cfg.legacy_queue, cfg.send_log)
    seen_e = {C.norm_email(q["to"]) for q in queue}
    seen_b = {C.norm_business(q["business"]) for q in queue}
    added, rejected = 0, []
    for d in drafts:
        why = []
        if C.is_suppressed(d.get("to"), supp):
            why.append("suppressed")
        c = hist.contacted(d.get("to"), d.get("business"))
        if c:
            why.append(c)
        if C.norm_email(d.get("to")) in seen_e or C.norm_business(d.get("business")) in seen_b:
            why.append("already in queue-v2")
        if not C.recipient_zones(d.get("state")):
            why.append("unknown state / time zone")
        why += content_problems(d, cfg)
        v = verify_email.verify(d.get("to", ""), resolver=resolver) if resolver else verify_email.verify(d.get("to", ""))
        if v["status"] != "ok":
            why.append("verifier: %s (%s)" % (v["status"], "; ".join(v["notes"])))
        if why:
            rejected.append((d.get("to"), why))
            out("REJECT %s: %s" % (d.get("to"), "; ".join(why)))
            continue
        item = dict(d)
        item.update(status="queued", verify_status=v["status"],
                    queued_at=datetime.now().astimezone().isoformat(timespec="seconds"))
        queue.append(item)
        seen_e.add(C.norm_email(d["to"]))
        seen_b.add(C.norm_business(d["business"]))
        added += 1
    C.save_json_atomic(cfg.queue, queue)
    out("queued %d, rejected %d" % (added, len(rejected)))
    return added, rejected


def status(cfg, out=print):
    s = Sender(cfg, mode="live" if os.path.exists(cfg.state) else "dry-run", transport=DryRunTransport())
    today = s._today()
    out("Today (ET): %s   total sent: %d / %d" % (today, s.total_sent_today(), cfg.daily_total_cap))
    for ib in cfg.inboxes:
        st = s._inbox_state(ib["address"], today.isoformat())
        out("  %-40s cap %2d  sent %2d  creds %s" % (ib["address"], s.inbox_cap(ib, today), st["sent_today"],
                                                     "yes" if get_secret(ib, load_secrets(cfg.secrets)) else "MISSING"))
    from collections import Counter
    out("queue-v2: %s" % dict(Counter(q.get("status", "queued") for q in s.queue)))
    out("mailing address set: %s   live_enabled: %s" % (cfg.address_ready(), cfg.live_enabled))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(C.SENDER_DIR, "config.json"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("enqueue")
    e.add_argument("drafts")
    r = sub.add_parser("run")
    r.add_argument("--live", action="store_true", help="really send (also needs live_enabled + address)")
    r.add_argument("--simulate", action="store_true", help="dry-run with a fast-forward clock (no waiting)")
    r.add_argument("--start", help="simulated start time, ISO with offset (default now)")
    r.add_argument("--once", action="store_true")
    r.add_argument("--max", type=int)
    sub.add_parser("status")
    mr = sub.add_parser("mark-replied", help="someone replied: stop all follow-ups to these addresses")
    mr.add_argument("emails", nargs="+")
    pv = sub.add_parser("preview")
    pv.add_argument("index", type=int)
    pv.add_argument("--step", type=int, default=0)
    a = ap.parse_args(argv)
    cfg = Config(a.config)
    if a.cmd == "enqueue":
        enqueue(cfg, C.load_json(a.drafts, []))
    elif a.cmd == "status":
        status(cfg)
    elif a.cmd == "mark-replied":
        today = datetime.now().date().isoformat()
        for e in a.emails:
            added = C.add_suppression(cfg.suppression, e, "replied (follow-ups stopped)", today)
            print("%s %s" % ("suppressed" if added else "already listed:", C.norm_email(e)))
    elif a.cmd == "preview":
        q = C.load_json(cfg.queue, [])
        ib = cfg.inboxes[0] if cfg.inboxes else {"address": "sender@example.com"}
        print(build_message(q[a.index], ib, cfg, datetime.now(timezone.utc), step=a.step).as_string())
    elif a.cmd == "run":
        if a.live and a.simulate:
            raise SystemExit("--simulate is dry-run only")
        clock = None
        if a.simulate:
            start = datetime.fromisoformat(a.start) if a.start else datetime.now(timezone.utc)
            clock = SimClock(start.astimezone(timezone.utc))
        _lock = acquire_lock(os.path.join(cfg.dir, ".send.lock"))  # noqa: F841 (held until exit)
        s = Sender(cfg, mode="live" if a.live else "dry-run", clock=clock)
        n = s.run(once=a.once, max_sends=a.max,
                  idle_exit_after=timedelta(hours=12) if a.simulate else timedelta(minutes=30))
        print("%s: %d %s" % ("LIVE" if a.live else "DRY-RUN", n, "sent" if a.live else "would have been sent"))


if __name__ == "__main__":
    main()
