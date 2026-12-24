# Secure Multi-Cloud Backup and Data Protection Platform

Graduation project: a platform that encrypts files locally before distributing
the protected data across multiple third-party cloud storage providers, then
verifies integrity and reconstructs the original file on recovery.

## Architecture

Two separate programs: a Django JSON API backend, and a standalone PySide6
desktop application (no browser involved) that talks to it.

| Component | Module | Responsibility |
|---|---|---|
| `client/` | Client Application | PySide6 desktop GUI, calls the API |
| `accounts` | Authentication & Authorization | Registration, login, profile — exposed as `/api/accounts/` |
| `backups` | Backup & Recovery Manager | BackupJob, File, FileVersion, BackupSchedule, RecoveryOperation |
| `providers` | Cloud Provider Manager | CloudProvider, StorageLocation, provider adapters |
| `protection` | Data Protection Module | Local encryption, integrity hashing |
| `monitoring` | Monitoring & Logging | ActivityLog, dashboard |

Auth uses DRF token authentication (not browser sessions), since the desktop
client has no cookie store — the client sends `Authorization: Token <key>`.

## Report and defense material

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): components, flows, design decisions with alternatives, known limitations
- [docs/SECURITY.md](docs/SECURITY.md): each threat, the defence, and where the code and tests are
- [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md): a rehearsed 12-minute demo and likely examiner questions
- [docs/OBJECT_LOCK_PLAN.md](docs/OBJECT_LOCK_PLAN.md): the plan, decisions and progress of the optional locked copy

## Setup

The virtual environment lives **outside** this folder, at `C:\venvs\smcb`, not
in a local `venv/`. Reason: this project sits under a deeply nested path
(`...\American University of Maddaba Courses\Fall 2026\...`), and PySide6
ships files with very long internal paths — combined, that exceeds Windows'
260-character path limit and pip fails to install. A short venv path avoids
it entirely without needing to enable Windows Long Path support system-wide.

```bash
python -m venv /c/venvs/smcb
source /c/venvs/smcb/Scripts/activate
pip install -r requirements.txt
cp .env.example .env           # then edit SECRET_KEY and MASTER_KEK
python manage.py migrate
python -m config.devcerts      # once: creates a development CA and server certificate in certs/
python -m config.securerun     # starts the API over HTTPS on https://127.0.0.1:8443
```

In a second terminal, with the same venv active:

```bash
python -m client.main           # launches the desktop client
```

Database is SQLite for now; will move to PostgreSQL once the data model is in place.

## Secure communication (HTTPS)

The client and server talk over TLS, and the client will not send a password,
key or file to a server whose certificate it can't verify.

- `python -m config.devcerts` creates a private development CA and one server
  certificate for `localhost` / `127.0.0.1` in `certs/` (git-ignored). The CA's
  private key is discarded right after signing. The client trusts only
  `certs/dev-ca.pem`, and only for the local machine, so nothing is installed
  into the operating system's trusted certificates.
- The client refuses plain `http://` for any address except the local machine.
- To point the client elsewhere: `BACKUP_API_URL=https://backup.example.com/api`.
  A real server uses a certificate from a public CA, which the system already
  trusts. For a private CA set `BACKUP_CA_CERT` to its certificate file.
- With `DEBUG=False` the server enables HTTPS redirect, secure cookies and HSTS,
  and a test runs Django's `check --deploy` against that configuration.
- For quick local work without TLS, `python manage.py runserver` still works if the
  client is started with `BACKUP_API_URL=http://127.0.0.1:8000/api`; the login
  window then shows "Not encrypted".

The tests expect `DEBUG=True` (as in `.env.example`), since the production settings
redirect plain http to https.

## The master key (back it up)

`MASTER_KEK` in `.env` protects every file's encryption key and every provider's credentials. **If it is
lost, every backup becomes unreadable.** Three commands (run from the project folder, with the venv active):

```bash
python manage.py check_master_key                        # does the key in .env decrypt everything stored?
python manage.py backup_master_key D:\keys\smcb-key.json   # passphrase-protected copy; must be outside the project
python manage.py restore_master_key D:\keys\smcb-key.json  # recover it, prove it works, show the .env line
```

Keep the backup file and its passphrase in different places, away from this computer. Details and the
reasoning are in [docs/SECURITY.md](docs/SECURITY.md) §2b.

## Accounts and sessions

- A login token stops working `AUTH_TOKEN_LIFETIME_HOURS` (default 12) after it was
  issued. Logging in again issues a new one and ends any earlier session, so an
  account has one active session. When a session has expired the app returns to the
  login window with a notice, from whichever screen made the request.
- Changing the password (Settings) needs the current password, applies the same
  strength rules as registration (including "too similar to your email"), signs out
  every other session, and gives the app that made the change a fresh token.
- Only the name is editable in the profile; the email is the login identity.
- **Two-factor login (optional).** In Settings, *Turn on…* walks through it: confirm the password, scan a QR
  code with an authenticator app (Google Authenticator, Microsoft Authenticator, Authy), type the code it
  shows, then save eight one-time backup codes (shown once). After that, logging in asks for a code after the
  password; a backup code works instead of the app, once. Turning it off or making new backup codes needs the
  password and a code. A code can be used only once, and wrong codes are rate limited per account. See
  [docs/SECURITY.md](docs/SECURITY.md) §5b. Needs `pip install -r requirements.txt` (adds `pyotp` and `segno`)
  and `python manage.py migrate`.
- Guessable operations are rate limited (`RATE_LIMITS` in `config/settings.py`, code in
  `accounts/ratelimit.py`): 5 failed logins per IP and email per 15 minutes (30 per IP
  across accounts), 3 reset codes per email per hour, wrong reset codes, wrong current
  passwords in Settings, and sign-ups. A blocked request gets a 429 with `Retry-After`,
  and is refused before the password is checked, so a guesser can't learn whether a
  guess was right. Unknown emails are counted and answered exactly like real ones.
  Counters live in the database (hashed), so they survive restarts.
- Limits are per client IP. Behind a reverse proxy every request appears to come from
  the proxy, so it would need to pass the real client address through before this is
  useful in production.

## Scheduled backups

Files and encryption live on the user's computer, so scheduled backups run there too:
in the desktop app, **while it is open and someone is logged in**. The server stores
the schedules and decides when each is due; the app checks once a minute, runs what
is due, and reports the result back.

- A schedule is daily or weekly at a time of day. The time is the user's local time
  (the app sends its UTC offset with the schedule, so "Monday 02:00" means that).
  A daylight-saving change moves it by an hour until the schedule is next edited.
- If the app was closed at the scheduled time, the backup runs when it is next
  opened. Several missed times still mean one run.
- Each run is stored as its own dated backup (for example `Documents 2026-09-21 02:00`),
  so files that appeared or disappeared since last time never leave stale entries.
- A run that can't happen (folder missing, fewer than two providers) is recorded as
  failed and waits for the schedule's next time, rather than retrying every minute.
- It never starts while a backup or restore the user started is running.

Running while the app is closed would need a separate background service, which is
not built.

## First run

A new account's dashboard shows a **Getting started** checklist: connect at least two
providers, run a first backup, restore a file to check that it works. Each step is ticked
only when it has really succeeded, later steps stay locked until the one before is done,
and the buttons jump to the right screen. The checklist disappears for good once a backup
and a restore have both completed.

## Backup sets

A **backup set** is a named group of folders and files that you back up together: for example
"My documents" covering three folders. The **Backup Sets** screen lets you add, edit and delete
sets, and **Back up now** runs one. The dashboard also lists your first few sets with their own
Back up now buttons.

A set remembers the *places*, not the files inside them, so every run looks inside them again and
files you added since last time are included. Each run is stored as its own dated backup
(for example `My documents 2026-10-26 14:30`), the same way scheduled backups are, and how the
last run went is shown next to the set. Deleting a set keeps the backups it already made.
As with schedules, the paths are those of the computer where the set was saved.

## Restoring a whole backup

On **Recover Files**, select a backup (or any file inside it) and press **Restore whole backup**,
then choose a folder. Every file of that backup comes back, each at its newest complete version,
with its folder layout kept relative to the folder the files share (files from different drives get
the drive letter as a folder). If some files already exist there you are asked once whether to
replace them or keep them. One file failing doesn't stop the others: the result says how many were
restored, how many were left alone, and lists each failure with its reason.

File paths come from the server, so they are treated as untrusted: a path that would be written
outside the folder you chose is refused and reported.

## Locked copy (Object Lock, optional)

On **New Backup**, tick *Also keep a locked, protected copy (Object Lock)* to have one extra
encrypted copy of each file stored at a provider whose bucket has **S3 Object Lock** switched on.
The provider itself then refuses to delete or change that copy until the release date you choose
(1 to 3,000 days, shown as an exact date before you start). Only providers that report Object Lock
are offered, and each backup needs a fresh confirmation that you understand the trade-off:

- **One provider holds a whole file.** It is still encrypted, but the property that with three or
  more providers none holds a whole file does not apply to files backed up this way. That is why the
  option is off by default. See [docs/SECURITY.md](docs/SECURITY.md) §3b.
- **Governance mode only.** A key with the special bypass permission can still lift the lock. It
  protects against ordinary deletion, overwriting and mistakes, not against such a key.
- **Only "protected" when the provider confirms it.** The copy counts only after reading back the
  lock mode and date from the provider. If that fails, the ordinary backup stays valid, the copy is
  marked failed, and you see a warning.

The *Locked copy* column in the history and on Recover Files shows where each copy is and until when.
If the ordinary pieces are lost, select the file and press **Restore from locked copy**: it is read
from the provider and checked against the fingerprint taken at backup time, and it is never used
unless you choose it. The bucket must be created with Object Lock on, with a key that may manage
retention (see the plan). `python tools/check_object_lock.py` checks a real bucket from your own
computer (the secret key is typed at a hidden prompt and never printed or stored).

The feature is tested against a local S3 server that supports Object Lock; a run on a real Backblaze
bucket is still to be done.

## Cloud providers

| Type | Notes |
|---|---|
| Local folder | Development and demos only. The API offers it only when `ALLOW_LOCAL_FOLDER_PROVIDERS` is on (defaults to `DEBUG`). |
| Amazon S3 | Bucket, region, access key ID and secret. Always reached at AWS's own addresses. |
| S3-compatible storage | Backblaze B2, Wasabi, Cloudflare R2, MinIO and others: endpoint URL, bucket, keys. |

In the Add-provider dialog, choosing **S3-compatible storage** offers a **Service** list (Backblaze B2, Storj,
Filebase, Wasabi, Cloudflare R2) that fills in the endpoint and region for you; only the bucket and keys are
typed (B2 and Wasabi ask for the bucket's region, R2 for the account ID). *Custom* keeps every field editable.

The Providers screen shows how much each provider holds (the **Stored** column). Each fragment's
size is recorded when it is uploaded; backups made before that was added were filled in by a
migration from the fragment size saved with each file version. Fragments of failed uploads are
not counted.

Provider health is re-checked in the background while someone is logged in: when the Providers
or Dashboard screen opens (at most every 30 seconds) and every 5 minutes. A provider that can't
be reached shows as *Error*, and a warning appears in the app's header on every screen.

Provider credentials are encrypted with the master key before they are stored.
An endpoint URL supplied for S3-compatible storage must be `https` and resolve to
public addresses outside development (`ALLOW_PRIVATE_S3_ENDPOINTS`), so a user can't
aim the server at internal services (server-side request forgery).

## Packaged desktop client (.exe)

```bash
pip install -r requirements-dev.txt
python build_client.py
```

This produces `dist/SecureBackup/SecureBackup.exe`, which runs without Python installed
(about 125 MB with its support files; move the whole `SecureBackup` folder). It is the
same client, so it still needs a server to talk to: start one with
`python -m config.securerun`, or set `BACKUP_API_URL` for another.

- The build runs in `C:\build\smcb` for the same long-path reason as the virtual
  environment, then copies the result into `dist/`.
- The development CA certificate (`certs/dev-ca.pem`) is copied next to the `.exe`,
  and the program trusts it for the local machine only, exactly like the source version.
  A build meant for a real server needs no certificate file, because the server's
  certificate comes from a public CA.
- The executable is not code-signed, so Windows SmartScreen may warn on first launch.
- Checked by launching the built program against the real HTTPS server: it logged in
  and loaded the dashboard, backups and schedules over verified TLS.

## Installer (SecureBackup-Setup.exe)

The packaged client can be wrapped in a normal Windows installer built with
[Inno Setup](https://jrsoftware.org/isinfo.php) (a build tool only; nothing from it ships in the project).

```bash
python build_client.py                                   # 1. build dist/SecureBackup
"%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" installer\SecureBackup.iss   # 2. compile the installer
```

Result: `dist/installer/SecureBackup-Setup.exe` (about 37 MB; `dist/` is git-ignored). Always rebuild step 1
first, so the installer contains the current code.

- **Per-user install.** No administrator prompt; the program goes to `%LocalAppData%\Programs\SecureBackup`,
  with a Start menu entry, an optional desktop shortcut and an entry in Windows' *Apps* list with Uninstall.
- **Client only.** The server is not installed. Start it on the computer that acts as the server
  (`python -m config.securerun`); with it off, the installed app shows "Could not reach the server".
  The installed client talks to `https://127.0.0.1:8443` and trusts the bundled `dev-ca.pem`, exactly like the
  packaged `.exe`, so it works as-is when the server runs on the same computer.
- The script's `AppId` identifies the program to Windows (a newer setup upgrades the old install); never change it.
- Checked by installing through the wizard, logging in to a running server, and uninstalling: the folder,
  the *Apps* entry and the Start menu entry were all removed.

## Tests

```bash
pip install -r requirements-dev.txt   # adds moto, a local fake S3 server the tests use
python manage.py test                 # about four minutes (811 tests); needs no cloud account
```

GitHub Actions (`.github/workflows/ci.yml`) runs the same suite on every push and pull request.

With the server running, `python tools/rehearse_demo.py` runs the whole demo script end to
end against it and reports PASS or FAIL for each step.
