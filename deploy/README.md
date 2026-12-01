# Render deployment (mnm-sender worker)

One paid Render **background worker** (`0.5c-512mb`, $7/mo) + 1 GB disk at `/var/data` ($0.25/mo), Ohio.
Render allows outbound SMTP 587 / IMAP 993 on paid services, which the old sandbox box could not.

| File | Purpose |
|---|---|
| `render.yaml` | Blueprint at repo root. 9 `MNM_SMTP_PASSWORD_*` declared `sync: false` (no values in git). `MNM_MODE=dry-run`. `autoDeployTrigger: off` because a Public Git Repository URL deploy has no auto-deploy webhook. |
| `deploy/worker.py` | Loop. ET weekday 09:00-17:00 window; `send.py run` only when `MNM_MODE=live` AND config `live_enabled` is true AND disk is seeded; `check_replies.py` once a day after 16:00 ET. Default (dry-run) = a daily `status` heartbeat only. |
| `deploy/config.render.json` | Config with every data path under `/var/data`; copied to `/var/data/config.json` on start. `live_enabled: false`. |
| `deploy/seed_disk.py` | Seeds `/var/data` from `/var/data/incoming/seed.tgz` if the disk has no leads yet (allow-listed names only, 0600, tarball deleted after). |
| `deploy/check_logins.py` | Login-only test: SMTP 587 STARTTLS AUTH + IMAP 993 AUTH for every inbox. Sends nothing, prints only `ok`/`FAIL(code)` per inbox. |
| `deploy/push_env_to_render.py` | Run on the box (not on Render): reads `secrets.env` locally, PUTs the 9 env vars through the Render REST API. Prints key names + HTTP status only. |

Data (leads, queue, suppression, send log, state, secrets) is **never** in git; `.gitignore` blocks it.

## Go-live gates (all required, Michael approves)
1. `python deploy/check_logins.py` on the worker shows 9/9 `smtp=ok imap=ok`.
2. Fresh seed uploaded right before cutover; live Gmail routine stopped (no double sending).
3. `deploy/config.render.json` -> `"live_enabled": true` committed, AND env `MNM_MODE=live`.

## Box <-> worker pipeline (relay), live since 2026-12-01

The box (leads, drafting routine, source of truth) and the Render worker (SMTP/IMAP, disk) talk
through a tiny private mailbox: **Cloudflare Worker `mnm-sender-relay` + one KV namespace** on the
M&M Cloudflare account (free tier), `https://mnm-sender-relay.mnmwebsitesforyou.workers.dev`.
Code: `deploy/relay/worker.js` (no secrets; only SHA-256 hashes of the tokens are bound).

* Two bearer tokens, two roles. Box token (only on the box, `secrets-backup/relay_tokens.env`) may
  write `box/*` + `inbox/*`. Worker token (Render env `MNM_RELAY_TOKEN`) may write only `outbox/*` and
  delete `inbox/*`. No token = 401. Nothing PII ever goes in git (public or private).
* Keys: `box/leads.csv`, `box/queue.json`, `box/suppression.csv` (history snapshot from the box) ·
  `inbox/drafts/<id>.json` (new drafts) · `inbox/cmd/<id>.json` (commands) · `outbox/status.json`,
  `outbox/suppression.csv`, `outbox/send-log.csv`, `outbox/replies-report.md` (worker results).
* Worker side (`deploy/relay_sync.py`, called by `worker.py` every `worker.sync_minutes` = 5 and
  after every send run): installs the box history on the disk (this is also the disk seed), unions
  suppression, runs `send.py enqueue` on each new drafts file (verify + dedupe + content rules) and
  deletes it, runs allow-listed commands (`check_replies`, `status`, `smoke_test`,
  `unsuppress_internal`) once each, and publishes outbox/* (queue-v2 **without bodies**).
* Box side (`deploy/box_relay.py`): merges outbox status into `queue.json` / `leads.csv`, unions
  suppression (our own addresses are never imported), keeps copies in `relay-out/` (0600).

### Commands for the routine (run on the box from /workspace/mnm-outreach)

```bash
# 1. start of every run: pull what the worker did (sent / skipped / bounced / opt-outs) -> box files
python3 deploy/box_relay.py pull
# 2. build drafts as before, but save them to a file instead of sending from Gmail:
#    JSON list of {"to","subject","body","business","state","batch_date"}; body WITHOUT footer
#    (send.py adds the opt-out line + mailing address). Then hand them to the worker:
python3 deploy/box_relay.py submit drafts/drafts-YYYYMMDD-HHMM.json
#    -> queue.json gets them as status "submitted" (so they count for dedupe), leads.csv -> "queued"
# 3. optional: ask the worker for something now (runs within ~5 min), then pull again
python3 deploy/box_relay.py cmd status
python3 deploy/box_relay.py cmd check_replies --arg days=2
python3 deploy/box_relay.py show-cmd <c-YYYYMMDD-HHMMSS>
```

The worker then sends on its own: weekdays 09:00-17:00 ET worker window, recipient-local
09:00-16:30, ramp 5/inbox/day from 2026-12-01 (+3 every 3 business days, cap 30), gaps, suppression,
one email per person/business ever (history = box leads.csv + queue.json + the worker send log;
same email, same business, or same phone is blocked at send time). Replies
are checked daily at 16:00 ET (or on `cmd check_replies`). Hard/permanent bounces, opt-outs and
replies go onto `suppression.csv` (the do-not-email list) and are synced back to the box.

### Tests on the live system
`python3 deploy/box_relay.py cmd smoke_test --arg to=mnmwebsitesforyou@gmail.com --arg tag=t1 [--arg bounce=true]`
sends one tagged "[M&M internal test]" email from every inbox to our own address (refuses anything
that is not ours, never touches the queue, state or send log). After reply tests run
`cmd unsuppress_internal` to drop our own addresses from the worker's suppression list.

### Seeding / reseeding
`python3 deploy/box_relay.py push-history` (the worker installs it on its next sync).
`deploy/seed_disk.py` (tarball at /var/data/incoming/seed.tgz) still works as a manual fallback.

## Cold-email rules (template v3, 2026-12-01; follow-ups removed the same day)

* Every draft must pass `sender/cold_lint.py` (subject 2-4 words lowercase; body max 90 words; one named sender in
  first person with `{PARTNER}`; no links/LinkedIn/em dashes/price/"free"/"preview"/AI phrases; one question; easy out).
  `box_relay.py submit` fails early on violations; the worker re-checks at `send.py enqueue` and right before every send.
  Build compliant drafts with `python3 sender/cold_template.py leads.csv --status queued --out drafts/x.json`.
* The signature + opt-out footer are added per inbox by `send.py` (config `footer`, personas in
  config `personas`): `michael@` and `team@` sign as Michael Abate, `winston@` as Winston Moore.
* No follow-ups. Each person gets one cold email, ever, from any inbox. The same address (case and spaces ignored),
  the same business name, or the same phone (when we have it) is blocked at enqueue and again right before send,
  against leads.csv, both queues and the live send log. Hard/permanent bounces, opt-outs and replies land in
  `suppression.csv` (`check_replies.py` for mail in the sending inboxes; `send.py mark-replied EMAIL` for replies
  that arrive in the Gmail Reply-To inbox) and are never mailed again. Soft bounces are reported only.
  **The box routine must run `mark-replied` for every human reply it reads in the Gmail inbox, then
  `box_relay.py push-history`**, otherwise the worker cannot know about those replies.

## Replies, bounces and the routine's commands

* **Replies read in the Gmail Reply-To inbox must be reported** with `python3 deploy/box_relay.py mark-replied EMAIL...`
  (box suppression + queue + leads.csv, push-history, and a `mark_replied` command so the worker flags the address
  at once). Opt-out/bounce/reply mail that lands in the 9 sending inboxes is handled by the worker's `check_replies`.
  `box_relay.py pull` unions the worker's `suppression.csv` back into the box file and copies send status into `queue.json`.
* `cmd simulate --arg start=YYYY-MM-DD` runs `send.py run --simulate` (dry-run only) on the worker's real queue to
  show which first emails would go out on a future day. `cmd purge_internal` removes our own test rows from the
  worker queue; `box_relay.py purge-internal` does the same for the box `queue.json`.
* `python3 deploy/box_relay.py capacity` prints today's new-lead slots: sum of inbox caps (5 per inbox from
  2026-12-01, +3 every 3 business days, max 30, total cap 270) minus sends already made. Caps go 100% to new leads.

## Routine runbook (live since 2026-12-01; exact commands)

Run from `/workspace/mnm-outreach` on the box. Never print `secrets-backup/*`. Never send cold email from the Gmail inbox any more.

```bash
cd /workspace/mnm-outreach
# 1. what the worker did since last time (sent / bounced / skipped, opt-outs) -> queue.json, leads.csv, suppression.csv
python3 deploy/box_relay.py pull
# 2. read replies in mnmwebsitesforyou@gmail.com (Gmail connector user-Gmail--mnm, read-only: search_emails
#    "in:inbox newer_than:2d -from:mailer-daemon", read_email). For EVERY human reply, interested or "no thanks":
python3 deploy/box_relay.py mark-replied owner@theirbusiness.com --note "interested, asked for a time"
#    (suppresses the address permanently on the box AND on the worker, sets leads.csv response_status).
#    Never reply/archive/delete from the routine; interested replies go to Michael.
# 3. how many NEW leads to find today (inbox caps from the ramp minus already sent/submitted; caps go 100% to new leads)
python3 deploy/box_relay.py capacity
#    -> "find_this_many_new_leads": N
# 4. find N leads (existing lead-search process), append to leads.csv with email_status=queued (verified owner
#    first name only; website_status true; email verified), then build compliant drafts:
python3 sender/cold_template.py leads.csv --status queued --limit N --batch-date $(date +%F) --out drafts/batch-$(date +%F-%H%M).json
#    stderr lists "NEEDS HAND-WRITTEN OPENER" leads: write those as JSON by hand (same keys, body from TEMPLATE.md,
#    {PARTNER} token, no footer) and append to the file. Check them: python3 -c "import sys,json;sys.path.insert(0,'sender');import cold_lint as L;[print(d['to'],L.lint_draft(d)[0]) for d in json.load(open('drafts/FILE.json'))]"
# 5. hand them over (fails before upload if any draft breaks the cold-email rules)
python3 deploy/box_relay.py submit drafts/batch-YYYY-MM-DD-HHMM.json
# 6. daily check (any time after ~5 min): worker sync, caps, queue
python3 deploy/box_relay.py cmd status      # then, 5 min later:
python3 deploy/box_relay.py pull && python3 deploy/box_relay.py show-cmd <c-id printed above>
```

Daily capacity: each of the 9 inboxes may send 5/day on 2026-12-01..12-03, then +3 every 3 business days
(8, 11, 14, ... max 30; total cap 270/day). There are no follow-ups, so every slot is a new lead.
That is 45 new leads/day through 2026-12-03, then 72, 99, ... up to 270. `box_relay.py capacity` does the exact
arithmetic for any day (`--date YYYY-MM-DD`).
Drafts you submit are sent by the worker on its own the same day, in recipients' business hours (9:00-16:30 local),
weekdays, worker window 9:00-17:00 ET; whatever is left waits for the next business day.

## One-off after-hours override and per-draft inbox (2026-12-01)

Drafts may carry `"from": "<one of our 9 inbox addresses>"` (pins the sending inbox; unknown address = rejected) and,
for a single hand-approved batch, `"send_now": true` + `"send_now_until": "<ISO time with offset>"`. That bypasses ONLY
the weekday/hours window (worker window and recipient 9:00-16:30) until the expiry; suppression, dedupe, lint, verifier,
inbox caps and gaps still apply. The worker wakes outside its window only while such an unexpired queued draft exists.
