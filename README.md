# mnm-sender-public

Public, **code-only** repo for the M&M Websites cold-email sender worker. It is meant so Render can deploy from a public Git URL without a GitHub sign-in.

This repo has no passwords, no API keys, and no lead or mailing-list data. Runtime files (`leads.csv`, queues, suppression, send log, state, `secrets.env`) live on the Render disk, not here.

## Deploy on Render (M&M workspace)

Preferred: **New → Blueprint → Public Git Repository**

- Repository URL: `https://github.com/M-M-Websites/mnm-sender-public`
- Branch: `main`
- Blueprint path: `render.yaml` (repository root)
- If the form asks for values on the nine `MNM_SMTP_PASSWORD_*` keys (`sync: false`), type the literal word `placeholder`. Real passwords are pushed later from the box with `deploy/push_env_to_render.py` and must not be typed into the dashboard or chat.
- `MNM_MODE` stays `dry-run`. Do not set it to `live` until go-live is approved.

A service created from a public Git URL does **not** auto-deploy (Render has no GitHub webhook without a connected GitHub account). After code or env changes, use **Manual Deploy**, or `python3 deploy/push_env_to_render.py --service-id srv-XXXX --deploy` from the box.

Fallback if not using a Blueprint: **New → Background Worker → Public Git Repository**, same URL, then:

- Runtime: Python · Region: Ohio · Plan: `0.5c-512mb`
- Build: `pip install -r requirements.txt`
- Start: `python deploy/worker.py`
- Disk: 1 GB at `/var/data` (name `mnm-data`)
- Env: `PYTHON_VERSION=3.13.5`, `MNM_DATA_DIR=/var/data`, `MNM_MODE=dry-run`, plus the nine password keys (placeholder values only)

See `deploy/README.md` and `sender/SETUP.md` for worker behavior, seed upload, login checks, and go-live gates.
