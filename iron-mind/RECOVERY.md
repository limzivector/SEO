# Iron Mind — Disaster Recovery

This document is how you bring Iron Mind back online from scratch after losing
the working directory (disk failure, stolen laptop, etc.). The two halves you
need are the **git remote** (code, config, history) and a recent **backup
tarball** (runtime state — episodes, embeddings, conversation, audit log,
etc.).

The encrypted `.env` is embedded inside the tarball. You cannot recover Iron
Mind without **both** the tarball and the `BACKUP_PASSPHRASE` value used at
backup time. Store the passphrase somewhere durable (1Password, hardware key,
fireproof safe). Losing it means losing every secret in `.env`.

---

## What gets backed up

`backup_state.py` (repo root) runs nightly at 02:00 PT — fired by the
critical-crons thread in `iron_mind_telegram.py` (catch-up window + disk-stamp
dedupe; the old v6-scheduler wiring was retired 2026-06-09) — and produces
`data/backups/state_YYYY-MM-DD_HHMMSS.tar.gz` containing:

- `.iron_mind_state/` — outbound log, shadow state, critic rejections
- `data/` — everything except the excluded big regeneratable dirs:
  - `data/screenshots/` (regeneratable — excluded)
  - `data/browser_profile/` (regeneratable, large — excluded)
  - `data/backups/` (don't recurse into ourselves)
- `env.encrypted` — Fernet-encrypted `.env` (key derived from
  `BACKUP_PASSPHRASE` via PBKDF2-SHA256, 600k iterations, static salt)

Retention: 14 daily, 8 weekly (Sunday), 6 monthly (1st of month).

If `AWS_S3_BUCKET` is set, the tarball is also uploaded to
`s3://$AWS_S3_BUCKET/iron-mind/`.

## Off-site copies

2026-06-09 (operator-approved): the nightly job also writes a FULLY-ENCRYPTED
copy — the whole tarball Fernet-encrypted with the `BACKUP_PASSPHRASE`-derived
key — to `OneDrive\IronMindBackups\state_*.tar.gz.enc` (newest 14 kept).
OneDrive replicates it off-machine; nothing readable ever reaches the cloud.

To restore from an offsite copy, decrypt first (same key derivation as step 4
below), then treat the result as a normal tarball:

```
python - <<'PY'
import base64, os
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32,
                 salt=b"iron-mind-phase-2a-backup-v1", iterations=600_000)
key = base64.urlsafe_b64encode(kdf.derive(os.environ["BACKUP_PASSPHRASE"].encode()))
src = "state_2026-06-09_020000.tar.gz.enc"
open(src[:-4], "wb").write(Fernet(key).decrypt(open(src, "rb").read()))
print("decrypted", src[:-4])
PY
```

Optional extras: set `AWS_S3_BUCKET` for S3 upload too, or rotate a USB stick.
A backup that only lives on the disk that died is not a backup.

---

## Recovery procedure

### 1. Clone the repo

```
git clone https://github.com/limzivector/iron-mind-private.git iron-mind
cd iron-mind
```

(Or whichever remote `git remote -v` showed before the disk died — the
authoritative copy is the GitHub remote that was pushed at the end of Phase
2A.6.)

### 2. Install Python dependencies

The Windows launcher auto-installs everything `iron_mind_v6.py` needs:

```
powershell -ExecutionPolicy Bypass -File .\install_iron_mind.ps1 -V6
```

On non-Windows or if you want to do it by hand:

```
python -m pip install tzdata pillow pyautogui pygetwindow send2trash playwright cryptography
python -m playwright install chromium
```

`cryptography` is required to decrypt `env.encrypted`. `boto3` is required
only if you used S3 upload.

### 3. Restore state directories from the latest tarball

Pick the most recent `state_*.tar.gz` from your off-site copy (or download
from S3). Extract into the repo root:

```
tar -xzf state_2026-05-09_020000.tar.gz
```

This restores `.iron_mind_state/` and `data/` (minus the excluded big dirs,
which regenerate themselves).

### 4. Decrypt `env.encrypted` → `.env`

Set `BACKUP_PASSPHRASE` in the shell to the value used at backup time, then:

```
python - <<'PY'
import base64, os
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

passphrase = os.environ["BACKUP_PASSPHRASE"].encode("utf-8")
kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32,
                 salt=b"iron-mind-phase-2a-backup-v1", iterations=600_000)
key = base64.urlsafe_b64encode(kdf.derive(passphrase))
with open("env.encrypted", "rb") as f:
    plaintext = Fernet(key).decrypt(f.read())
with open(".env", "wb") as f:
    f.write(plaintext)
print("decrypted .env (%d bytes)" % len(plaintext))
PY
```

(The salt and iteration count are also hardcoded in `backup_state.py` — keep
them in sync if you ever rotate.)

Verify the decrypt by `grep ALPACA_API_KEY_ID .env` — you should see one line.
If decryption raises `InvalidToken`, the passphrase is wrong; try a different
one. There is no recovery from a lost passphrase by design.

### 5. Restore `BACKUP_PASSPHRASE` to `.env`

The decrypted `.env` already contains `BACKUP_PASSPHRASE` (it was in `.env`
when the backup was made), so step 4 already restored it. If you rotated it
since the last backup, append the new value now.

### 6. Boot

The stack runs under PM2 (2026-06-09: `iron_mind_v6.py` is a library — there is
no standalone v6 mode and no watchdog.py/ps1 launcher chain anymore):

```
npm install -g pm2 pm2-windows-startup
pm2 start ecosystem.trader.config.js     # trader + trader-watchdog
pm2 start iron_mind_telegram.py --name iron-mind-telegram --interpreter python
pm2 start iron_mind_mcp.py --name iron-mind-mcp --interpreter python
pm2 start iron_mind_watchdog.py --name iron-mind-watchdog --interpreter python
pm2 start workspace_state_hub.py --name iron-mind-blackboard --interpreter python
pm2 save && pm2-startup install
```

### 7. Smoke checks (do all of these before trusting the recovery)

- [ ] `pm2 list` shows all six apps online; telegram log shows
  "critical crons started" + "sentinel scheduler started".
- [ ] `pm2 jlist` pid for iron-mind-mcp == owner of port 8765
  (`Get-NetTCPConnection -LocalPort 8765`) — the restart-divergence check.
- [ ] Telegram message arrives within 5 minutes (heartbeat or scheduled task).
- [ ] Robinhood round-trip works: ask Iron Mind for an account/positions check.
- [ ] `python backup_state.py --dry-run` enumerates the restored files
  cleanly.
- [ ] Force a real backup with `python backup_state.py` and confirm a fresh
  tarball appears under `data/backups/`.
- [ ] `git status` is clean — the recovery should not have introduced
  uncommitted changes.

If any of these fail, do not declare the recovery successful. The whole point
of this document is that you can trust it during a real outage.
