#!/usr/bin/env python3
"""Seed the persistent disk (/var/data) from an uploaded tarball, only if it is not seeded yet.

    python3 deploy/seed_disk.py [--tarball /var/data/incoming/seed.tgz] [--data-dir /var/data] [--force] [--keep]

* No-op when the disk already has leads.csv (unless --force).
* Only these members are accepted (flat names, regular files, no links/paths):
  leads.csv, queue.json, suppression.csv, queue-v2.json, state.json, send-log.csv, replies-state.json
* Files are written with mode 0600. The tarball is deleted after a successful seed unless --keep.
* Prints file names and byte counts only, never file contents.
"""
import argparse
import os
import sys
import tarfile

ALLOWED = ("leads.csv", "queue.json", "suppression.csv", "queue-v2.json", "state.json",
           "send-log.csv", "replies-state.json")


def seed(tarball, data_dir, force=False, keep=False, log=print):
    if not os.path.exists(tarball):
        log("no tarball at %s" % tarball)
        return False
    if os.path.exists(os.path.join(data_dir, "leads.csv")) and not force:
        log("disk already seeded (leads.csv exists); use --force to overwrite")
        return False
    os.makedirs(data_dir, exist_ok=True)
    wrote = []
    with tarfile.open(tarball, "r:*") as tf:
        members = tf.getmembers()
        for m in members:
            if m.name not in ALLOWED or not m.isreg():
                raise ValueError("unexpected tar member: %r" % m.name)
        for m in members:
            data = tf.extractfile(m).read()
            dst = os.path.join(data_dir, m.name)
            tmp = dst + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, dst)
            wrote.append((m.name, len(data)))
    for name, n in wrote:
        log("seeded %s (%d bytes)" % (name, n))
    if not keep:
        os.remove(tarball)
        log("removed %s" % tarball)
    return True


def seed_if_needed(data_dir, log=print):
    tarball = os.path.join(data_dir, "incoming", "seed.tgz")
    if os.path.exists(tarball) and not os.path.exists(os.path.join(data_dir, "leads.csv")):
        return seed(tarball, data_dir, log=log)
    return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tarball")
    ap.add_argument("--data-dir", default=os.environ.get("MNM_DATA_DIR", "/var/data"))
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args(argv)
    tarball = a.tarball or os.path.join(a.data_dir, "incoming", "seed.tgz")
    ok = seed(tarball, a.data_dir, force=a.force, keep=a.keep)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
