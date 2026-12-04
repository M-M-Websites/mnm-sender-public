#!/usr/bin/env python3
"""Render background-worker entrypoint for the M&M sender.

A small, dependency-free loop (stdlib only; `tzdata` is installed for zoneinfo):

  * Every minute it looks at the clock in America/New_York (DST-aware).
  * Weekdays that are not in config "skip_dates", inside the send window
    (config "worker.window_et", default 09:00-17:00 ET):
      - MNM_MODE=live      -> runs `send.py run --live` (send.py itself still refuses unless
                              config.json has live_enabled=true and a mailing address; it also
                              enforces recipient hours, gaps, ramp caps, suppression, dedupe).
      - MNM_MODE=dry-run   -> (DEFAULT) runs `send.py status` once a day and sends nothing.
  * Once a day at/after config "worker.replies_et" (default 16:00 ET) it runs check_replies.py
    (with --dry-run unless MNM_MODE=live) so bounces and opt-outs reach suppression.csv.
  * Relay sync (deploy/relay_sync.py), when MNM_RELAY_TOKEN is set: every
    config "worker.sync_minutes" (default 10) and right after each send run, it pulls the box's
    history (leads.csv / queue.json / suppression.csv; this also seeds an empty disk), enqueues new
    drafts, runs allow-listed commands and publishes status back for the box.
  * On SIGTERM (deploys/restarts) it stops the child process and exits cleanly.

State lives on the persistent disk (MNM_DATA_DIR, default /var/data). The committed
deploy/config.render.json is copied to <data dir>/config.json on every start so the repo is the
source of truth and send.py's lock file, replies state and reports persist on the disk.

Nothing here prints passwords. Credentials arrive as MNM_SMTP_PASSWORD_* environment variables;
only a COUNT of how many are present is logged.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SENDER = os.path.join(REPO, "sender")
sys.path.insert(0, HERE)

ET = ZoneInfo("America/New_York")
DEFAULT_WINDOW = ("09:00", "17:00")
DEFAULT_REPLIES = "16:00"
HISTORY_FILES = ("leads.csv", "queue.json")  # needed so "one email per business" holds
STOP = False


def log(msg):
    print("%s ET  %s" % (datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def _hhmm(s):
    h, m = s.split(":")
    return dtime(int(h), int(m))


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def is_workday(now_et, skip_dates):
    return now_et.weekday() < 5 and now_et.date().isoformat() not in set(skip_dates or [])


def in_send_window(now_et, cfg):
    w = (cfg.get("worker") or {}).get("window_et") or list(DEFAULT_WINDOW)
    return is_workday(now_et, cfg.get("skip_dates")) and _hhmm(w[0]) <= now_et.time() < _hhmm(w[1])


def send_now_pending(cfg, now_utc=None):
    """True when the worker queue holds a draft with an unexpired one-off "send_now" override
    (see mnm_common.send_now_active). It opens the send loop outside the 09:00-17:00 ET window for
    those drafts only; send.py still enforces suppression, dedupe, lint and the daily caps."""
    sys.path.insert(0, SENDER)
    import mnm_common  # noqa: E402
    now_utc = now_utc or datetime.now(ZoneInfo("UTC"))
    q = load_json(((cfg.get("paths") or {}).get("queue_json")) or "", [])
    return any(isinstance(i, dict) and i.get("status") == "queued" and mnm_common.send_now_active(i, now_utc)
               for i in q)


def replies_due(now_et, cfg, wstate):
    rt = (cfg.get("worker") or {}).get("replies_et") or DEFAULT_REPLIES
    today = now_et.date().isoformat()
    return (is_workday(now_et, cfg.get("skip_dates")) and now_et.time() >= _hhmm(rt)
            and wstate.get("replies_done") != today and wstate.get("replies_tries_" + today, 0) < 3)


GMAIL_CRED_KEYS = ("MNM_GMAIL_CLIENT_ID", "MNM_GMAIL_CLIENT_SECRET", "MNM_GMAIL_REFRESH_TOKEN")  # = sender/gmail_api.py


def count_creds(cfg):
    """How many enabled inboxes have their credential in the environment (a COUNT only, never values).
    SMTP inbox: its MNM_SMTP_PASSWORD_<ADDR>. Gmail API inbox: all three MNM_GMAIL_* values."""
    n = 0
    for ib in cfg.get("inboxes", []):
        if not ib.get("enabled", True):
            continue
        if (ib.get("transport") or "smtp").strip().lower() == "gmail_api":
            if all(os.environ.get(k) for k in GMAIL_CRED_KEYS):
                n += 1
            continue
        key = ib.get("password_env") or ("MNM_SMTP_PASSWORD_" + "".join(
            c if c.isalnum() else "_" for c in ib["address"].upper()))
        if os.environ.get(key):
            n += 1
    return n


def prepare(data_dir):
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(os.path.join(data_dir, "incoming"), exist_ok=True)
    cfg_dst = os.path.join(data_dir, "config.json")
    shutil.copyfile(os.path.join(HERE, "config.render.json"), cfg_dst)
    os.chmod(cfg_dst, 0o600)
    return cfg_dst


def run_child(args, label):
    log("start %s" % label)
    p = subprocess.Popen([sys.executable] + args, cwd=SENDER)
    while p.poll() is None:
        if STOP:
            p.terminate()
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
            break
        time.sleep(1)
    log("end %s exit=%s" % (label, p.returncode))
    return p.returncode


def make_syncer(data_dir, cfg_path, mode):
    token = os.environ.get("MNM_RELAY_TOKEN", "").strip()
    if not token:
        log("relay: MNM_RELAY_TOKEN not set; relay sync off")
        return None
    import relay_client  # noqa: E402
    import relay_sync  # noqa: E402
    url = os.environ.get("MNM_RELAY_URL", relay_client.DEFAULT_URL)
    return relay_sync.WorkerSync(relay_client.Relay(token, url), data_dir, cfg_path, mode, log=log)


def do_sync(syncer):
    try:
        r = syncer.sync()
        if r.get("drafts") or r.get("cmds") or r.get("published"):
            log("relay: sync done %s" % r)
    except Exception as e:  # never crash-loop on a relay problem
        log("relay sync error: %s: %s" % (type(e).__name__, str(e)[:200]))


def sleep_interruptible(seconds):
    end = time.time() + seconds
    while time.time() < end and not STOP:
        time.sleep(min(1, end - time.time()))


def main():
    global STOP
    data_dir = os.environ.get("MNM_DATA_DIR", "/var/data")
    mode = os.environ.get("MNM_MODE", "dry-run").strip().lower()
    if mode not in ("dry-run", "live"):
        raise SystemExit("MNM_MODE must be 'dry-run' or 'live'")
    cfg_path = prepare(data_dir)
    cfg = load_json(cfg_path, {})
    state_path = os.path.join(data_dir, "worker-state.json")

    def _stop(*_):
        global STOP
        STOP = True
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    log("worker up: mode=%s live_enabled=%s data_dir=%s creds_present=%d/%d" % (
        mode, cfg.get("live_enabled"), data_dir, count_creds(cfg),
        len([i for i in cfg.get("inboxes", []) if i.get("enabled", True)])))

    import seed_disk  # noqa: E402  (deploy/seed_disk.py)
    syncer = make_syncer(data_dir, cfg_path, mode)
    sync_every = 60 * int((cfg.get("worker") or {}).get("sync_minutes", 10))
    last_sync = 0.0
    last_status_day = None
    while not STOP:
        now = datetime.now(ET)
        wstate = load_json(state_path, {})
        today = now.date().isoformat()

        if syncer and time.time() - last_sync >= sync_every:
            do_sync(syncer)
            last_sync = time.time()

        # seed from an uploaded tarball if the disk has no history yet
        try:
            seed_disk.seed_if_needed(data_dir, log=log)
        except Exception as e:  # never crash-loop on a bad upload
            log("seed error: %s" % type(e).__name__)

        have_history = all(os.path.exists(os.path.join(data_dir, f)) for f in HISTORY_FILES)

        if in_send_window(now, cfg) or (mode == "live" and send_now_pending(cfg)):
            if mode == "live":
                if not have_history:
                    log("live mode but disk is not seeded (leads.csv / queue.json missing); not sending")
                else:
                    run_child(["send.py", "--config", cfg_path, "run", "--live"], "send.py run --live")
                    if syncer:
                        do_sync(syncer)
                        last_sync = time.time()
            elif last_status_day != today:
                run_child(["send.py", "--config", cfg_path, "status"], "send.py status (dry-run heartbeat)")
                last_status_day = today

        if replies_due(now, cfg, wstate):
            args = ["check_replies.py", "--config", cfg_path]
            if mode != "live":
                args.append("--dry-run")
            rc = run_child(args, "check_replies.py" + ("" if mode == "live" else " --dry-run"))
            wstate = load_json(state_path, {})
            if rc == 0:
                wstate["replies_done"] = today
            else:
                k = "replies_tries_" + today
                wstate[k] = wstate.get(k, 0) + 1
            save_json(state_path, wstate)

        sleep_interruptible(300 if (mode == "live" and in_send_window(datetime.now(ET), cfg)) else 60)  # send_now drafts: next loop is <=60s
    log("worker stopped")


if __name__ == "__main__":
    main()
