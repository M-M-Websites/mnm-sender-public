# M&M Websites — spare-domain sender: setup steps

## CURRENT PLAN: Zoho Mail (US datacenter). Read this section first.

Status (2026-12-01): domains, DNS (MX, SPF, DKIM `zmail`, DMARC), Zoho Mail Lite 5GB (9 users, paid through
2027-11-30) and the 9 mailboxes exist. `config.json` is wired for Zoho with `live_enabled: false`. Nothing has
been sent from the new inboxes. The Google Workspace sections further down are the OLD plan, kept for reference only
(sections 1-4 do not apply; sections 5-8 still apply with the Zoho values below).

Inboxes: michael@, winston@, team@ at getmnmwebsites.com, trymnmwebsites.com, mnmwebsiteshq.com, plus (since 2026-12-02,
Michael's request) the business Gmail mnmwebsitesforyou@gmail.com as the 10th sending inbox, sending through the Gmail
API with OAuth (see "Gmail inbox (10th sender)" below; its secrets.env keys are the three `MNM_GMAIL_*` values).
Display names: Michael Abate, Winston Moore, M&M Websites (set per inbox via `from_name` in config.json).
Passwords: `secrets.env` (chmod 600, keys `MNM_SMTP_PASSWORD_<ADDR>`, the address upper-cased with non-alphanumerics as `_`).
That file is the ONLY copy; a backup is in `../secrets-backup/secrets.env.bak` (chmod 600). Never print, log, move or overwrite either.

### Zoho settings used by config.json
| Setting | Value |
|---|---|
| smtp_host / smtp_port | `smtppro.zoho.com` / `587` (STARTTLS; send.py's transport already does STARTTLS). 465 SSL also works from a normal network. |
| imap_host / imap_port | `imappro.zoho.com` / `993` (check_replies.py reads these from config; default is still Gmail for old configs) |
| login | the full address + the password from secrets.env (`auth: app_password`) |
| start_date | `2026-12-02` for all 9 inboxes (ramp built in: **5**/day/inbox for the first 3 business days, +3 every 3 business days, max 30). Gentler than the original 10, for brand-new domains. |
| reply_to | mnmwebsitesforyou@gmail.com (unchanged) |
| per-inbox overrides | an inbox may set its own `smtp_host`/`smtp_port`/`imap_host`/`imap_port` (else the global values above). No real inbox uses them now: the Gmail inbox uses `"transport": "gmail_api"` (Gmail API + OAuth, no SMTP/IMAP). |
| live_enabled | `false` until Michael OKs go-live |
| mailing_address | `3379 Aztec Rd, Doraville, GA 30340` (set 2026-12-01; was the v1 address Michael confirmed for this step) |

If a login fails with an authentication error from a normal network: in Zoho Mail for that user, Settings > Mail Accounts >
IMAP Access must be enabled (and SMTP/IMAP allowed in the Admin Console > Mail Administration > Policy). If the user has
two-factor authentication on, Zoho requires an application-specific password (accounts.zoho.com > Security > App Passwords)
instead of the normal password; put that in secrets.env under the same key.

### BLOCKER found 2026-12-01: this box cannot reach SMTP/IMAP
The box's network egress is an HTTP/HTTPS-only intercepting proxy. Every hostname resolves to the fake address 198.18.0.1
(smtppro.zoho.com, smtp.zoho.com, imappro.zoho.com, mail.zoho.com alike; the real addresses are e.g. 136.143.191.24 for
smtppro). TCP to 198.18.0.1 on ports 25, 465, 587 and 993 is accepted by the proxy but nothing is forwarded:
- port 465 / 993 (implicit TLS): `SSLEOFError: UNEXPECTED_EOF` instantly (python smtplib/imaplib and `openssl s_client`);
- port 587 / 25: connection opens but no SMTP banner ever arrives (timeout);
- smtp.zoho.com and smtppro.zoho.com behave the same, so it is not a Zoho-side problem.
No proxy env vars for mail exist (only an internal `SAND_EGRESS_TUNNEL_PROXY_ADDR`, not a documented mail route) and
/home/box/reference/ has nothing about opening mail ports. HTTPS works: `https://mail.zoho.com/api/...` and
`https://accounts.zoho.com/oauth/v2/token` return real Zoho JSON (INVALID_OAUTHTOKEN / invalid_client for bogus credentials).
So `python3 send.py run --live` and `python3 check_replies.py` cannot work from this box as is.

Ways forward (pick one):
A. Run the sender (send.py + check_replies.py + secrets.env copy) on a host whose network allows outbound 587/993
   (Michael's own computer or a small VPS). `config.json` needs no change. Moving secrets.env needs Michael's OK.
B. Use the Zoho Mail REST API over HTTPS (works from this box). Needs one OAuth refresh token per mailbox (below) and a new
   `ZohoApiTransport` in send.py plus an API-based reply fetcher in check_replies.py (not written yet). Limitations: the send
   API (`POST /api/accounts/{accountId}/messages`) documents only fromAddress/toAddress/cc/bcc/subject/content/mailFormat/
   askReceipt/schedule. It does not document custom headers, so the `List-Unsubscribe` and `Reply-To` headers send.py adds
   today would be lost (replies would then land in each Zoho inbox, which check_replies would have to read).

### Zoho REST API setup (option B), exact browser steps
The access token belongs to the user who authorizes it, and `fromAddress` must be that same account, so there is no
admin token that sends as the other 8 users: each of the 9 mailboxes needs its own refresh token. One OAuth client can
serve all 9.
Scopes: `ZohoMail.accounts.READ` (find each user's accountId via `GET https://mail.zoho.com/api/accounts`),
`ZohoMail.messages.CREATE` (send). For reading replies/bounces also `ZohoMail.messages.READ` and `ZohoMail.folders.READ`.
1. Sign in at https://api-console.zoho.com as the admin (mnmwebsitesforyou@gmail.com Zoho login, US datacenter) > GET STARTED >
   "Server-based Applications" > Client Name `mnm-sender`, Homepage URL `https://mnmwebsitesforyou.com`,
   Authorized Redirect URI `https://mnmwebsitesforyou.com/zoho-oauth` (the page may 404; only the `code=` in the address bar
   is needed) > CREATE. Copy Client ID and Client Secret into secrets.env as `ZOHO_CLIENT_ID` / `ZOHO_CLIENT_SECRET`.
2. For EACH of the 9 users, signed in as that user at https://accounts.zoho.com, open
   `https://accounts.zoho.com/oauth/v2/auth?client_id=<CLIENT_ID>&response_type=code&redirect_uri=https://mnmwebsitesforyou.com/zoho-oauth&scope=ZohoMail.accounts.READ,ZohoMail.messages.CREATE,ZohoMail.messages.READ,ZohoMail.folders.READ&access_type=offline&prompt=consent`
   > Accept. Copy the `code` value from the redirected URL within 2 minutes (it expires).
3. From the box (HTTPS works): `POST https://accounts.zoho.com/oauth/v2/token` with grant_type=authorization_code,
   client_id, client_secret, redirect_uri, code. Save the returned `refresh_token` as `ZOHO_REFRESH_TOKEN_<ADDR>` in
   secrets.env. Access tokens last 1 hour; refresh with grant_type=refresh_token.
   (Alternative without a redirect URI: sign in as each user at api-console.zoho.com > Self Client > Generate Code with the
   same scopes > exchange the code the same way. That makes 9 separate Self Clients.)
4. `GET https://mail.zoho.com/api/accounts` with `Authorization: Zoho-oauthtoken <access_token>` and note `accountId` per user.

### Go-live checklist (either option)
1. Pick transport A or B and get Michael's OK on it (A moves secrets.env off this box).
2. Test login on all 9 inboxes WITHOUT sending (SMTP: connect, STARTTLS, AUTH, QUIT; IMAP: login, select INBOX read-only).
3. Michael confirms `mailing_address`; set it in config.json.
4. `python3 send.py run --simulate` (dry run) and `python3 -m unittest discover -s tests` (50 tests) must pass.
5. Michael OKs go-live: set `live_enabled: true`, retarget the routine `m-m-lead-search-cold-email-30-day`
   (it still sends from mnmwebsitesforyou@gmail.com) to write drafts and run `send.py enqueue`, and add `check_replies.py`
   to the daily check. Check the ramp (first day 90 emails total across 9 brand-new inboxes) is slow enough;
   lower `ramp.start` in config.json if you want a gentler warm-up.
6. Zoho's anti-spam terms apply to cold email: watch bounces (pause above ~3% hard bounces) and complaints.

---
# (OLD PLAN, superseded by Zoho above) Google Workspace version
Status (old): code ready and tested in dry-run. Nothing has been bought and nothing has been sent.
Michael approved 3 domains x 3 inboxes. Waiting on: card in the vault, and the mailing address confirmed.

Plan: 3 spare domains, 3 Google Workspace users each = 9 inboxes, all in ONE Workspace account
(domain 1 = primary, domains 2 and 3 = secondary domains). Signed up with mnmwebsitesforyou@gmail.com
as the recovery/contact email, never the personal Gmail.

## 1. Buy the 3 domains (~$32–35/yr total)
1. Cloudflare dashboard (mnmwebsitesforyou@gmail.com Google sign-in) > Domain Registration > Register.
2. Buy the 3 picked names from DOMAINS.md (suggested: getmnmwebsites.com, trymnmwebsites.com, mnmwebsiteshq.com).
   Registrant: Michael Abate / M&M Websites, WHOIS privacy on (Cloudflare default), auto-renew on.
3. Redirect each bare domain + www to https://mnmwebsitesforyou.com (Cloudflare Rules > Redirect Rules, 301),
   so anyone who types the domain lands on the real site.

## 2. Google Workspace (~$63/mo for 9 users)
1. workspace.google.com > Business Starter, sign up with domain 1, admin contact mnmwebsitesforyou@gmail.com.
2. Verify domain 1 (TXT record in Cloudflare).
3. Admin console > Account > Domains > Manage domains > Add a domain (secondary) for domains 2 and 3; verify each.
4. Create 3 users per domain (9 licences): michael@, winston@, team@ (display names "Michael Abate",
   "Winston Moore", "M&M Websites"). Add a short plain signature and a profile photo to each.
5. Security > Authentication > 2-Step Verification: allow users to turn it on.
6. Apps > Google Workspace > Gmail > End User Access: POP and IMAP access ON.

## 3. DNS records for EACH of the 3 domains (Cloudflare DNS, proxy OFF / DNS only)
| Type | Name | Value |
|---|---|---|
| MX | @ | `smtp.google.com` priority 1 |
| TXT | @ | `v=spf1 include:_spf.google.com ~all` |
| TXT | google._domainkey | DKIM key from Admin console > Apps > Gmail > Authenticate email > (pick domain) > Generate new record, 2048-bit, selector `google`. Then click **Start authentication**. |
| TXT | _dmarc | `v=DMARC1; p=none; rua=mailto:team@<that domain>; adkim=r; aspf=r` |

- Move DMARC to `p=quarantine` after ~3 weeks of clean reports.
- Add all 3 domains to Google Postmaster Tools (free, TXT verification) to watch spam rate/reputation.
- Check each with `dig`/MXToolbox or by sending a test email to a personal mailbox and reading "Show original" (SPF/DKIM/DMARC = PASS).

## 4. App passwords (one per inbox)
1. Sign in as each user > myaccount.google.com/security > turn on 2-Step Verification.
2. myaccount.google.com/apppasswords > create "mnm-sender" > copy the 16-char password.
3. On the box: `cd /workspace/mnm-outreach/sender && cp secrets.env.example secrets.env && chmod 600 secrets.env`,
   then add one line per inbox, e.g. `MNM_SMTP_PASSWORD_MICHAEL_GETMNMWEBSITES_COM=...`.
   Never paste these in chat, email or git. (Saving them in the vault too is fine.)
   OAuth2 is wired as a placeholder only (`"auth": "oauth2"`, needs an access token); use app passwords.

## 5. Configure
1. `cp config.example.json config.json`
2. Replace DOMAIN1/2/3 with the real domains; set every `start_date` to the first sending day.
   Leave 7–14 days between buying the domains and the first send (brand-new domains look suspicious);
   in that window, send a few normal emails between the inboxes and mnmwebsitesforyou@gmail.com and reply to them.
3. Set `mailing_address` (v1 used 3379 Aztec Rd, Doraville, GA 30340 — Michael to confirm or give a PO box).
4. Keep `live_enabled: false` until the first dry-run looks right.
5. `python3 send.py status` — every inbox should show `creds yes`.

## 6. Ramp plan (built into send.py; counts business days from each inbox's start_date)
| Business days since start | Per inbox/day | 9 inboxes/day |
|---|---|---|
| 0–2 | 5 | 45 |
| 3–5 | 8 | 72 |
| 6–8 | 11 | 99 |
| 9–11 | 14 | 126 |
| 12–14 | 17 | 153 |
| 15–17 | 20 | 180 |
| 18–20 | 23 | 207 |
| 21–23 | 26 | 234 |
| 24–26 | 29 | 261 |
| 27+ | 30 | 270 (+10 from the Gmail inbox = 280, the `daily_total_cap`) |

The Gmail inbox follows the same ramp from its own `start_date` (2026-12-02) but `"max_per_day": 10` caps it at 10/day.

Pause the ramp (set `max_per_day` on an inbox, or `enabled: false`) if hard bounces go over ~3% or
Postmaster Tools shows spam rate above 0.1%. Never swap in new domains to dodge a block.

## 7. How it runs
```
cd /workspace/mnm-outreach/sender
python3 verify_email.py someone@shop.com            # check an address by hand
python3 send.py enqueue drafts.json                 # verify + dedupe drafts into queue-v2.json
python3 send.py preview 0                           # see exactly what item 0 will look like
python3 send.py run --simulate                      # dry-run a whole day instantly, sends nothing
python3 send.py run                                 # dry-run in real time
python3 send.py run --live                          # real sending (needs live_enabled + address + creds)
python3 check_replies.py                            # bounces/opt-outs -> suppression.csv, report interested
python3 -m unittest discover -s tests               # 50 tests, no network, no email
```
Sending rules enforced on every single send: recipient's local weekday 9:00–16:30 (every time zone in
their state; holidays in `skip_dates`), 3–9 min between sends per inbox and 20–90 s between any two sends,
per-inbox ramp caps, 280/day total, suppression.csv re-read before each send, nobody already in
leads.csv / queue.json / send-log.csv (by email or business name), no "preview"/price/mockup/extra links,
footer + List-Unsubscribe + Reply-To added. A lock file stops two runs overlapping.

Scheduling (after Michael OKs the switch-over): one cron line on the box, e.g.
`*/30 8-17 * * 1-5 cd /workspace/mnm-outreach/sender && python3 send.py run --live >> run.log 2>&1`
(America/New_York; the lock prevents doubles) and `python3 check_replies.py` once at ~4 PM ET.

## 8. Switch-over (needs Michael's OK; not done)
- The live routine `m-m-lead-search-cold-email-30-day` still sends ~30/day from mnmwebsitesforyou@gmail.com.
  Switching means: routine writes drafts.json + runs `send.py enqueue` instead of sending, and the 3 PM CT
  check also runs `check_replies.py`. Set `update_leads_csv: true` so leads.csv stays the single history.
- Note: the 11/19–11/20 bounces (5 addresses; see inbox-check.log on the box, not committed) are in inbox-check.log but suppression.csv is still empty.
  They are already blocked as "already contacted", but adding them to suppression.csv is cleaner.

## Risks to know
- Google Workspace's policy bans unsolicited bulk mail; this setup lowers the risk (low volume per inbox,
  opt-outs honored, real address) but doesn't remove it. For the 9 Zoho inboxes the worst case is losing the spare
  domains/inboxes. Since 2026-12-02 mnmwebsitesforyou@gmail.com also sends cold email (max 10/day): spam complaints
  there would hit the main business account itself (Stripe, Cloudflare, Search Console and client mail live there).
  If its bounces or complaints rise, set `"enabled": false` on that inbox first.
- No paid warm-up network; the slow ramp replaces it.
- The free verifier catches bad syntax, typos and dead domains, not dead mailboxes on live domains
  (e.g. a domain can pass MX yet bounce). The SMTP probe (`--smtp-probe`) can catch some, but port 25
  is usually blocked and Gmail/Outlook accept every RCPT anyway, so it's off by default.

## Gmail inbox (10th sender)

Added 2026-12-02 (Michael: "make sure that emails also send from our main gmail account, so its 10 in total").
Changed 2026-12-03: Michael decided there will be NO app password, NO 2-Step Verification and the account password is
never changed, so mnmwebsitesforyou@gmail.com sends through the **Gmail API with an OAuth2 refresh token**
(`"transport": "gmail_api"`), not SMTP, and its replies/bounces are read through the Gmail API (read-only), not IMAP.
It signs as Michael Abate (persona `michael`), max 10/day.

1. Google Cloud: a project with the Gmail API enabled, OAuth consent screen **External**, an OAuth client of type
   **Desktop**; download its JSON to `secrets-backup/gmail_oauth_client.json` and `chmod 600` it.
2. Set the consent screen to **In production** (Publish app). While it is in Testing, Google expires the refresh token
   after 7 days and the inbox then fails with `invalid_grant` (status / check_logins / check_replies print
   `refresh token expired or revoked: re-run deploy/gmail_oauth_setup.py`). No verification is needed for a
   single-owner app; the account sees an "unverified app" warning once while approving.
3. On the box: `python3 deploy/gmail_oauth_setup.py --client-json /workspace/mnm-outreach/secrets-backup/gmail_oauth_client.json`
   and approve as mnmwebsitesforyou@gmail.com (scopes `gmail.send` + `gmail.readonly`). It refuses any other account,
   backs up secrets.env and appends `MNM_GMAIL_CLIENT_ID`, `MNM_GMAIL_CLIENT_SECRET`, `MNM_GMAIL_REFRESH_TOKEN`.
4. Push only those three: `python3 deploy/push_env_to_render.py --service-id srv-dc7ibn17lnhs73a9uojg --only MNM_GMAIL_CLIENT_ID --only MNM_GMAIL_CLIENT_SECRET --only MNM_GMAIL_REFRESH_TOKEN --deploy`
5. Verify: `python3 deploy/check_logins.py` on the worker (`gmail_api=ok`), then
   `python3 deploy/box_relay.py cmd smoke_test --arg to=michael@getmnmwebsites.com --arg only=mnmwebsitesforyou@gmail.com`.

Until all three values exist, live runs simply skip this inbox (no error; the 9 Zoho inboxes are unchanged). Its
`"imap_scope": "ours_only"` makes `check_replies.py` ignore everything in that mailbox except DSN bounces for addresses
we emailed, replies threaded to our sent Message-IDs, and List-Unsubscribe "unsubscribe" mails from people we emailed.
Full details: `deploy/README.md`, section "Gmail inbox (10th sender)".
