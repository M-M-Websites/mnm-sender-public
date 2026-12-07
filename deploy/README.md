# Render deployment (mnm-sender worker)

One paid Render **background worker** (`0.5c-512mb`, $7/mo) + 1 GB disk at `/var/data` ($0.25/mo), Ohio.
Render allows outbound SMTP 587 / IMAP 993 on paid services, which the old sandbox box could not.

| File | Purpose |
|---|---|
| `render.yaml` | Blueprint. 9 `MNM_SMTP_PASSWORD_*` (Zoho) + 3 `MNM_GMAIL_*` (Gmail API OAuth) declared `sync: false` (no values in git). `MNM_MODE=dry-run`. |
| `deploy/worker.py` | Loop. ET weekday 09:00-17:00 window; `send.py run` only when `MNM_MODE=live` AND config `live_enabled` is true AND disk is seeded; `check_replies.py` once a day after 16:00 ET. Default (dry-run) = a daily `status` heartbeat only. |
| `deploy/config.render.json` | Config with every data path under `/var/data`; copied to `/var/data/config.json` on start. `live_enabled: false`. |
| `deploy/seed_disk.py` | Seeds `/var/data` from `/var/data/incoming/seed.tgz` if the disk has no leads yet (allow-listed names only, 0600, tarball deleted after). |
| `deploy/check_logins.py` | Login-only test: SMTP 587 STARTTLS AUTH + IMAP 993 AUTH for every Zoho inbox; for the Gmail API inbox an OAuth token refresh + users.getProfile (address must match). Sends nothing, prints only `ok`/`FAIL(reason)` per inbox. |
| `deploy/push_env_to_render.py` | Run on the box (not on Render): reads `secrets.env` locally, PUTs the `MNM_SMTP_PASSWORD_*` / `MNM_GMAIL_*` env vars (expected from `config.render.json`: 9 + 3 = 12) through the Render REST API; `--only KEY` (repeatable) pushes just those. Prints key names + HTTP status only. |
| `deploy/gmail_oauth_setup.py` | Run on the box once: OAuth sign-in for mnmwebsitesforyou@gmail.com (PKCE, loopback), saves the 3 `MNM_GMAIL_*` values to `sender/secrets.env` (backup first, append-only). See "Gmail inbox (10th sender)". |

Data (leads, queue, suppression, send log, state, secrets) is **never** in git; `.gitignore` blocks it.

## Go-live gates (all required, Michael approves)
1. `python deploy/check_logins.py` on the worker shows `smtp=ok imap=ok` for every Zoho inbox and `gmail_api=ok` for the
   Gmail inbox (it shows `FAIL(no credential ...)` until its OAuth values are pushed, see "Gmail inbox (10th sender)").
2. Fresh seed uploaded right before cutover; live Gmail routine stopped (no double sending).
3. `deploy/config.render.json` -> `"live_enabled": true` committed, AND env `MNM_MODE=live`.

## Box <-> worker pipeline (relay), live since 2026-12-01

The box (leads, drafting routine, source of truth) and the Render worker (SMTP/IMAP, disk) talk
through a tiny private mailbox: **Cloudflare Worker `mnm-sender-relay` + one KV namespace** on the
M&M Cloudflare account (free tier), `https://mnm-sender-relay.mnmwebsitesforyou.workers.dev`.
Code: `deploy/relay/worker.js` (no secrets; only SHA-256 hashes of the tokens are bound).

* Two bearer tokens, two roles. Box token (only on the box, `secrets-backup/relay_tokens.env`) may
  write `box/*` + `inbox/*`. Worker token (Render env `MNM_RELAY_TOKEN`) may write only `outbox/*` and
  delete `inbox/*` except `inbox/index.json`. No token = 401. Nothing PII ever goes in git (public or private).
* Keys: `box/leads.csv`, `box/queue.json`, `box/suppression.csv` (history snapshot from the box) ·
  `inbox/drafts/<id>.json` (new drafts) · `inbox/cmd/<id>.json` (commands) · `inbox/index.json` (index of
  pending `inbox/drafts|cmd` keys, written only by the box) · `outbox/status.json`,
  `outbox/suppression.csv`, `outbox/send-log.csv`, `outbox/replies-report.md` (worker results).
* **No KV list polling (2026-12-07).** Cloudflare's free plan allows 1,000 KV *list* ops/day; the old two
  lists per 5-minute sync used ~570-712. Now:
  - The box is the only writer of `inbox/*`, so it owns the index: every `submit` / `cmd` / `mark-replied`
    records the key in a local flock-ed ledger (`relay-index.json` next to `leads.csv`, 0600, key names only) and
    publishes `inbox/index.json` right after the key itself. `pull` drops the ids the worker reports as processed
    (status `drafts` / `cmds`), re-checks entries older than 3 days (dropped only if the key is gone), and
    republishes only on change or when the remote index is missing. The first run with no ledger seeds it with ONE
    KV list (`source=kv`) plus any existing remote index, so keys written before the index are kept.
    `python3 deploy/box_relay.py index [--reseed]` shows / republishes / rebuilds it.
  - The Render worker reads `inbox/index.json` with one GET per sync (no list), never writes it, and remembers
    processed + deleted keys in `relay-state.json`, so entries the box has not pruned yet cost no reads or deletes.
    A key in the index that is not readable yet (KV is eventually consistent) is retried, never marked processed;
    after 24 h it is recorded as vanished (and pruned by the box). It lists KV only (a) once per disk
    (`index_reconciled`, `source=kv`) to catch pre-index keys and (b) while no index exists at all.
  - `worker.js` answers `GET /v1/list?prefix=inbox/...` from the index (keeping only keys that still exist: KV
    reads, not list ops), so clients that still call `/v1/list` also stop costing list ops. A real KV list
    happens only with `source=kv`, for prefixes outside `inbox/`, when the index is missing/malformed, or when
    more than 200 entries would need checking. Index PUTs are validated (`{"keys": [inbox/drafts|cmd/<id>.json]}`).
  - Budget (simulated busy send day, `sender/tests/test_relay_index.py`): 0 list ops, ~110 writes, ~1,250 reads
    (free plan: 1,000 lists, 1,000 writes, 100,000 reads per day). Sync interval and send timing are unchanged.
  - Rollout order (each step is compatible with the others in any state): (1) box code (this folder; the next
    hourly `pull` seeds + publishes the index; the current worker ignores it), (2) redeploy `deploy/relay/worker.js`
    (`wrangler deploy`; old Render code's lists are then served from the index), (3) Render worker (git push of
    `deploy/relay_sync.py` + `relay_client.py`; its first sync does the one-time `source=kv` reconciliation).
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
09:00-16:30, ramp 5/inbox/day from 2026-12-01 (+3 every 3 business days, cap 30; the Gmail inbox from 2026-12-02, cap 10), gaps, suppression,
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
  config `personas`): `michael@` and `team@` sign as Michael Abate, `winston@` as Winston Moore, and the Gmail inbox
  (mnmwebsitesforyou@gmail.com) as Michael Abate.
* No follow-ups. Each person gets one cold email, ever, from any inbox. The same address (case and spaces ignored),
  the same business name, or the same phone (when we have it) is blocked at enqueue and again right before send,
  against leads.csv, both queues and the live send log. Hard/permanent bounces, opt-outs and replies land in
  `suppression.csv` (`check_replies.py` for mail in the sending inboxes, including replies in the Gmail inbox that are
  threaded to one of our sent Message-IDs once its OAuth values exist (Gmail API, read-only); `send.py mark-replied EMAIL` for any other
  reply that arrives in the Gmail Reply-To inbox) and are never mailed again. Soft bounces are reported only.
  **The box routine must keep running `mark-replied` for every human reply it reads in the Gmail inbox, then
  `box_relay.py push-history`**: the worker only catches threaded replies, and only once the Gmail credential is set.

## Replies, bounces and the routine's commands

* **Replies read in the Gmail Reply-To inbox must be reported** with `python3 deploy/box_relay.py mark-replied EMAIL...`
  (box suppression + queue + leads.csv, push-history, and a `mark_replied` command so the worker flags the address
  at once). Opt-out/bounce/reply mail that lands in the 9 Zoho sending inboxes is handled by the worker's `check_replies`;
  in the Gmail inbox it only keeps mail provably about our cold emails (see "Gmail inbox (10th sender)").
  `box_relay.py pull` unions the worker's `suppression.csv` back into the box file and copies send status into `queue.json`.
* `cmd simulate --arg start=YYYY-MM-DD` runs `send.py run --simulate` (dry-run only) on the worker's real queue to
  show which first emails would go out on a future day. `cmd purge_internal` removes our own test rows from the
  worker queue; `box_relay.py purge-internal` does the same for the box `queue.json`.
* `python3 deploy/box_relay.py capacity` prints today's new-lead slots: sum of inbox caps (5 per inbox from
  2026-12-01, +3 every 3 business days, max 30; the Gmail inbox from 2026-12-02, max 10; total cap 280) minus sends
  already made. Caps go 100% to new leads.

## Routine runbook (live since 2026-12-01; exact commands)

Run from `/workspace/mnm-outreach` on the box. Never print `secrets-backup/*`. Never send cold email by hand or from the
routine: cold email from mnmwebsitesforyou@gmail.com goes ONLY through the worker (it is the 10th sending inbox).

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

Daily capacity: each of the 9 Zoho inboxes may send 5/day on 2026-12-01..12-03, then +3 every 3 business days
(8, 11, 14, ... max 30). The Gmail inbox ramps the same way from 2026-12-02 but never above 10/day. Total cap 280/day
(9 x 30 + 10). There are no follow-ups, so every slot is a new lead. `box_relay.py capacity` does the exact arithmetic
for any day (`--date YYYY-MM-DD`), e.g. 45 on 12-01, 50 on 12-02/12-03, 77 on 12-04, up to 280. It counts the Gmail
inbox even before its OAuth values exist; until then the worker skips that inbox and up to its cap's worth of
drafts simply wait for the next day.
Drafts you submit are sent by the worker on its own the same day, in recipients' business hours (9:00-16:30 local),
weekdays, worker window 9:00-17:00 ET; whatever is left waits for the next business day.

## One-off after-hours override and per-draft inbox (2026-12-01)

Drafts may carry `"from": "<one of our 10 inbox addresses>"` (pins the sending inbox; unknown address = rejected) and,
for a single hand-approved batch, `"send_now": true` + `"send_now_until": "<ISO time with offset>"`. That bypasses ONLY
the weekday/hours window (worker window and recipient 9:00-16:30) until the expiry; suppression, dedupe, lint, verifier,
inbox caps and gaps still apply. The worker wakes outside its window only while such an unexpired queued draft exists.

## Gmail inbox (10th sender, added 2026-12-02)

Michael's request: cold email also goes out from the business Gmail, **mnmwebsitesforyou@gmail.com** (also our
Reply-To), so there are 10 sending inboxes: the 9 Zoho ones + this one. It is sent ONLY by the worker, with the same
rules as every inbox (one email per person/business ever, dedupe at enqueue and at send, suppression, cold_lint,
recipient hours, gaps, ramp).

* **Transport: Gmail API + OAuth (since 2026-12-03).** Michael decided: no app password, no 2-Step Verification and the
  Gmail account password is never changed. So this inbox does NOT use SMTP/IMAP. It has `"transport": "gmail_api"`:
  sends with `POST https://gmail.googleapis.com/gmail/v1/users/me/messages/send` (body `{"raw": <base64url of the exact
  message send.py builds>}`), access token from `https://oauth2.googleapis.com/token` (grant `refresh_token`), cached
  in memory until shortly before it expires. All other inboxes keep SMTP exactly as before (`send.TransportRouter`
  picks per inbox; `send.py run`, `deploy/smoke_test.py` and status all use it). Stdlib only, no new dependencies.
* **Credentials** (environment first, then `secrets.env`; never in git, chat or logs): `MNM_GMAIL_CLIENT_ID`,
  `MNM_GMAIL_CLIENT_SECRET`, `MNM_GMAIL_REFRESH_TOKEN` (Render env vars of the same names, `sync: false` in
  `render.yaml`). OAuth scopes: `https://www.googleapis.com/auth/gmail.send` (send) and
  `https://www.googleapis.com/auth/gmail.readonly` (reply/bounce check; read-only). Nothing ever modifies, labels,
  trashes or deletes mail in that account.
* **Config** (`deploy/config.render.json`, `sender/config.json`, `sender/config.example.json`):
  `{"address": "mnmwebsitesforyou@gmail.com", "from_name": "Michael Abate", "persona": "michael", "transport": "gmail_api",
  "start_date": "2026-12-02", "enabled": true, "max_per_day": 10, "imap_scope": "ours_only"}`. It signs "Michael Abate /
  M&M Websites, Union City, GA". The message keeps our From, Reply-To, List-Unsubscribe and Message-ID; after each send
  the worker reads back the Message-ID Gmail stored (metadata only) and logs that one, plus `gmail id <id>` in the send
  log detail, so reply threading always uses the Message-ID that really went out.
* **Inert until the credentials exist.** In live mode an enabled inbox without all three values is silently skipped:
  no error, nothing disabled, the 9 Zoho inboxes behave exactly as before; `send.py status` shows `creds MISSING`.
  Once the Render env vars are set (and the deploy restarted the worker) the Gmail inbox joins the rotation by itself.
* **Errors:** 401 / `invalid_grant` / `invalid_client` / missing credential = auth problem (inbox disabled for that run,
  logged, never a crash, the draft stays queued). HTTP 400 that clearly says the recipient address is invalid = permanent
  refusal (suppression.csv + bounced, like an SMTP 550). 429, 403 rate limits, 5xx and network errors = soft (15 min back
  off for that inbox, draft stays queued). Response bodies and tokens are never printed or logged.
* **Refresh-token expiry (important):** while the Google Cloud OAuth consent screen is in **Testing** status, Google
  expires refresh tokens after **7 days**. Then every send/check from this inbox fails with `invalid_grant` and the inbox
  is auto-disabled for each run; `send.py status`, `check_replies.py` and `check_logins.py` print
  `refresh token expired or revoked: re-run deploy/gmail_oauth_setup.py`. Setting the app to **In production** (Google
  Cloud > OAuth consent screen > Publish app; no verification needed for a single-owner app, the account sees an
  "unverified app" warning once while approving) avoids the 7-day expiry.
* **Set up the token (once, on the box, Michael approves in the browser):**
  1. Google Cloud project with the Gmail API enabled, OAuth consent screen External, a **Desktop** OAuth client; save its
     JSON as `secrets-backup/gmail_oauth_client.json` and `chmod 600` it.
  2. `python3 deploy/gmail_oauth_setup.py --client-json /workspace/mnm-outreach/secrets-backup/gmail_oauth_client.json`
     (`--no-browser` to only print the URL, `--paste-redirect` if the 127.0.0.1 page cannot be reached). Sign in as
     mnmwebsitesforyou@gmail.com and allow both Gmail permissions. The script uses PKCE + a random state, requires a
     refresh token and both scopes, checks with users.getProfile that the account IS mnmwebsitesforyou@gmail.com
     (refuses any other account), backs up `sender/secrets.env` to `secrets-backup/secrets.env.bak-<timestamp>` and
     appends the three `MNM_GMAIL_*` lines (if they already exist it refuses; `--replace-gmail` rewrites only those three
     lines). It prints key names and scope names only, never a secret, and changes no Google account setting.
  3. Push only those three keys and redeploy (the nine Zoho passwords are not re-sent):
     `python3 deploy/push_env_to_render.py --service-id srv-dc7ibn17lnhs73a9uojg --only MNM_GMAIL_CLIENT_ID --only MNM_GMAIL_CLIENT_SECRET --only MNM_GMAIL_REFRESH_TOKEN --deploy`
* **Verify:**
  1. `python3 deploy/check_logins.py` on the worker: the `mnmwebsitesforyou@gmail.com` line shows `gmail_api=ok` (token
     refresh + users.getProfile, the returned address must be the inbox address; sends nothing).
  2. `python3 deploy/box_relay.py cmd smoke_test --arg to=michael@getmnmwebsites.com --arg only=mnmwebsitesforyou@gmail.com`,
     then `python3 deploy/box_relay.py pull` and `show-cmd <id>`: one tagged "[M&M internal test]" email from the Gmail
     inbox, `sent (gmail id ...)`.
  3. `python3 deploy/box_relay.py cmd status`: the Gmail line shows `creds yes  (gmail api)`.
* **Caps and limits:** 5/day on its first 3 business days, +3 every 3 business days, never above 10/day
  (`max_per_day`), versus up to 30/day for each Zoho inbox. `daily_total_cap` is 280 (9 x 30 + 10). Gmail's own limit
  for a consumer account is about 500 messages/day; we stay far below it.
* **Replies and bounces (`"imap_scope": "ours_only"`, via the Gmail API, no IMAP):** this inbox also holds Stripe,
  Cloudflare, Search Console and client mail, so `check_replies.py` only issues GET requests: users.messages.list
  (`in:anywhere newer_than:<days>d -in:sent -in:drafts -in:chats`, paginated, at most 500), then users.messages.get
  `format=metadata` (headers only) for the pre-filter and `format=raw` only for candidates. Our own sent mail and drafts
  are skipped. It keeps only:
  (a) DSN bounces whose recipient is an address in our send log,
  (b) messages whose In-Reply-To/References match a Message-ID in our send log (this also catches prospects replying
  to Zoho-sent mail, because Reply-To is this inbox),
  (c) "unsubscribe" mails from our List-Unsubscribe link sent by an address we emailed.
  Everything else is ignored: never suppressed, never in the report, its body is never downloaded. Kept hard bounces,
  opt-outs and replies go to `suppression.csv` as for any inbox; soft bounces are reported only. Unthreaded replies
  still need `mark-replied` from the routine.
