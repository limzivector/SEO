"""
Phase 2A.6 — nightly encrypted state backup.

Tarballs .iron_mind_state/ + data/ (excluding regeneratable big dirs) into
data/backups/state_YYYY-MM-DD_HHMMSS.tar.gz. The .env file is encrypted
separately with Fernet (key derived from BACKUP_PASSPHRASE via PBKDF2) and
embedded inside the tarball as `env.encrypted` — plaintext .env never enters
the archive. Retention: last 14 daily, last 8 weekly (Sunday), last 6 monthly
(1st). Optional S3 upload if AWS_S3_BUCKET is set.

Run via: python backup_state.py [--dry-run]
Wired into iron_mind_v6.py scheduler at 02:00 PT.
"""
from __future__ import annotations

import argparse
import base64
import datetime as _dt
import io
import os
import re
import sys
import tarfile

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_DIRS = [".iron_mind_state", "data"]
EXCLUDE_PREFIXES = ("data/screenshots", "data/browser_profile", "data/backups")
BACKUPS_DIR = os.path.join(ROOT, "data", "backups")
ENV_FILE = os.path.join(ROOT, ".env")
PBKDF2_SALT = b"iron-mind-phase-2a-backup-v1"  # static salt: passphrase is the secret
PBKDF2_ITERATIONS = 600_000


def _derive_key(passphrase: str) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=PBKDF2_SALT,
        iterations=PBKDF2_ITERATIONS,
    )
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))


def run_restore_drill(backups_dir: str | None = None,
                       passphrase: str | None = None) -> dict:
    """Prove the newest offsite .enc actually restores: decrypt IN MEMORY
    (no plaintext touches disk), open the tarball, verify critical members.
    A backup that has never been decrypted is a hope, not a backup.
    Returns {ok, file, members, critical} or {ok: False, error}. Used by the
    monthly automated drill (iron_mind_tasks) and scripts/restore_drill.py."""
    import glob
    import io
    import tarfile
    try:
        if passphrase is None:
            with open(ENV_FILE, encoding="utf-8") as f:
                for line in f:
                    if line.strip().startswith("BACKUP_PASSPHRASE="):
                        passphrase = line.strip().split("=", 1)[1].strip().strip('"').strip("'")
                        break
        if not passphrase:
            return {"ok": False, "error": "BACKUP_PASSPHRASE not found"}
        if backups_dir is None:
            od = os.environ.get("ONEDRIVE") or os.path.join(os.path.expanduser("~"), "OneDrive")
            backups_dir = os.path.join(od, "IronMindBackups")
        encs = sorted(glob.glob(os.path.join(backups_dir, "*.enc")))
        if not encs:
            return {"ok": False, "error": f"no offsite .enc files in {backups_dir}"}
        newest = encs[-1]
        from cryptography.fernet import Fernet
        with open(newest, "rb") as f:
            blob = f.read()
        plain = Fernet(_derive_key(passphrase)).decrypt(blob)  # raises on wrong key/corrupt
        with tarfile.open(fileobj=io.BytesIO(plain), mode="r:gz") as tf:
            names = tf.getnames()
        crit = [n for n in names if "agentic_trader_state" in n or "wash_sale" in n
                or n.endswith("env.encrypted")]
        if not crit:
            return {"ok": False, "file": os.path.basename(newest),
                    "error": "decrypts but NO critical members found -- archive is wrong"}
        return {"ok": True, "file": os.path.basename(newest),
                "members": len(names), "critical": crit}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _encrypt_env(passphrase: str) -> bytes:
    if not os.path.exists(ENV_FILE):
        raise SystemExit(f"[backup_state] .env not found at {ENV_FILE}")
    from cryptography.fernet import Fernet
    with open(ENV_FILE, "rb") as f:
        return Fernet(_derive_key(passphrase)).encrypt(f.read())


def _enumerate(dry_run: bool = False):
    """Walk STATE_DIRS, yield (abs_path, arcname) pairs honoring excludes."""
    for top in STATE_DIRS:
        abs_top = os.path.join(ROOT, top)
        if not os.path.isdir(abs_top):
            continue
        for dirpath, dirnames, filenames in os.walk(abs_top):
            rel_dir = os.path.relpath(dirpath, ROOT).replace("\\", "/")
            if any(rel_dir == p or rel_dir.startswith(p + "/") for p in EXCLUDE_PREFIXES):
                dirnames[:] = []
                continue
            for fn in filenames:
                abs_p = os.path.join(dirpath, fn)
                arc = rel_dir + "/" + fn
                if arc.startswith("./"):
                    arc = arc[2:]
                yield abs_p, arc


def _prune(now: _dt.datetime):
    if not os.path.isdir(BACKUPS_DIR):
        return []
    pat = re.compile(r"^state_(\d{4}-\d{2}-\d{2})_(\d{6})\.tar\.gz$")
    rows = []
    for fn in os.listdir(BACKUPS_DIR):
        m = pat.match(fn)
        if not m:
            continue
        try:
            d = _dt.datetime.strptime(m.group(1) + m.group(2), "%Y-%m-%d%H%M%S")
        except ValueError:
            continue
        rows.append((d, fn))
    rows.sort(reverse=True)  # newest first
    keep = set()
    daily = [r for r in rows][:14]
    weekly = [r for r in rows if r[0].weekday() == 6][:8]
    monthly = [r for r in rows if r[0].day == 1][:6]
    for r in daily + weekly + monthly:
        keep.add(r[1])
    deleted = []
    for _, fn in rows:
        if fn not in keep:
            try:
                os.remove(os.path.join(BACKUPS_DIR, fn))
                deleted.append(fn)
            except OSError:
                pass
    return deleted


def _maybe_s3_upload(local_path: str):
    bucket = os.environ.get("AWS_S3_BUCKET")
    if not bucket:
        return None
    import boto3  # imported only when needed
    key = "iron-mind/" + os.path.basename(local_path)
    boto3.client("s3").upload_file(local_path, bucket, key)
    return f"s3://{bucket}/{key}"


def _maybe_offsite_copy(local_path: str, passphrase: str):
    """OFF-DISK copy (2026-06-09, operator-approved): a backup that only lives
    on the disk it protects is not a backup. Writes a FULLY-ENCRYPTED blob
    (whole tarball Fernet-encrypted with the same passphrase-derived key --
    NOTHING readable ever reaches the cloud, not just .env) into the OneDrive
    sync dir; OneDrive's own process does the upload, so zero latency lands on
    any agent path. Newest 14 kept. Fail-open: a OneDrive hiccup never breaks
    the local backup. Restore: see RECOVERY.md (decrypt .enc -> .tar.gz)."""
    try:
        od = os.environ.get("ONEDRIVE") or os.path.join(os.path.expanduser("~"), "OneDrive")
        if not os.path.isdir(od):
            return None
        dst_dir = os.path.join(od, "IronMindBackups")
        os.makedirs(dst_dir, exist_ok=True)
        from cryptography.fernet import Fernet
        with open(local_path, "rb") as f:
            blob = Fernet(_derive_key(passphrase)).encrypt(f.read())
        dst = os.path.join(dst_dir, os.path.basename(local_path) + ".enc")
        tmp = dst + ".tmp"
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, dst)
        offs = sorted(f for f in os.listdir(dst_dir)
                      if f.startswith("state_") and f.endswith(".tar.gz.enc"))
        for old in offs[:-2]:
            try:
                os.remove(os.path.join(dst_dir, old))
            except OSError:
                pass
        return dst
    except Exception as e:
        print(f"[backup_state] offsite copy failed (local backup still good): {e}")
        return None


def run_backup(dry_run: bool = False) -> str:
    passphrase = os.environ.get("BACKUP_PASSPHRASE")
    if not passphrase or len(passphrase) < 16:
        raise SystemExit("[backup_state] BACKUP_PASSPHRASE env var missing or <16 chars — refusing to run")
    now = _dt.datetime.now()
    stamp = now.strftime("%Y-%m-%d_%H%M%S")
    files = list(_enumerate(dry_run))
    if dry_run:
        print(f"[backup_state] DRY-RUN — would archive {len(files)} files into state_{stamp}.tar.gz")
        for _, arc in files[:25]:
            print(f"  {arc}")
        if len(files) > 25:
            print(f"  ... +{len(files) - 25} more")
        print(f"[backup_state] would also embed env.encrypted ({os.path.getsize(ENV_FILE)} bytes plaintext)")
        return ""
    os.makedirs(BACKUPS_DIR, exist_ok=True)
    out_path = os.path.join(BACKUPS_DIR, f"state_{stamp}.tar.gz")
    enc = _encrypt_env(passphrase)
    with tarfile.open(out_path, "w:gz") as tar:
        for abs_p, arc in files:
            try:
                tar.add(abs_p, arcname=arc)
            except (OSError, PermissionError):
                continue
        info = tarfile.TarInfo(name="env.encrypted")
        info.size = len(enc)
        info.mtime = int(now.timestamp())
        tar.addfile(info, io.BytesIO(enc))
    deleted = _prune(now)
    s3_url = _maybe_s3_upload(out_path)
    offsite = _maybe_offsite_copy(out_path, passphrase)
    size_mb = os.path.getsize(out_path) / 1024 / 1024
    print(f"[backup_state] wrote {out_path} ({size_mb:.2f} MB, {len(files) + 1} entries)")
    if offsite:
        print(f"[backup_state] offsite copy: {offsite}")
    if deleted:
        print(f"[backup_state] pruned {len(deleted)} old: {', '.join(deleted[:5])}{'...' if len(deleted) > 5 else ''}")
    if s3_url:
        print(f"[backup_state] uploaded {s3_url}")
    return out_path


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    try:
        run_backup(dry_run=args.dry_run)
    except SystemExit:
        raise
    except Exception as e:
        print(f"[backup_state] FAILED: {e}", file=sys.stderr)
        sys.exit(1)
