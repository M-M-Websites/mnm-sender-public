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
