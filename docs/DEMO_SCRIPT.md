# Demo Script

Total time about 12 minutes. Every step says what to click, what to say, and what
the audience should see. Rehearse it once end to end the day before.

## The day before: run the automated rehearsal

With the server running, `python tools/rehearse_demo.py` performs every step of this
script through the same client code the app uses (backup, restore with hash comparison,
a provider down, a tampered fragment, two providers down, reconnect, schedule, activity,
and the locked copy of Part 8) and prints PASS or FAIL for each claim. All 35 checks should pass.
It does not replace a run-through with the real screens, but it tells you the system itself is healthy.
It creates a throwaway account and leaves its work files in your temp folder. Part 8 needs
`pip install -r requirements-dev.txt` (it uses a local stand-in for a cloud with Object Lock) and is
skipped with a message if that is missing, so the count is then 22. Part 8 deliberately destroys
the pieces of the backups made earlier in the run, so do not point the rehearsal at an account whose
data you want to keep.

## Before the audience arrives

1. Server terminal (venv active):
   ```bash
   python manage.py migrate
   python -m config.devcerts      # only if certs/ is missing
   python -m config.securerun
   ```
2. Prepare three empty folders that will act as cloud providers, for example
   `C:\demo\provider-a`, `C:\demo\provider-b`, `C:\demo\provider-c`.
3. Prepare a folder `C:\demo\documents` with 4 or 5 varied files (a text file, a PDF,
   an image, a spreadsheet).
4. Make sure `ALLOW_LOCAL_FOLDER_PROVIDERS` is on (it is when `DEBUG=True`), because
   the demo providers are folders.
5. Start the client (`python -m client.main`) and have the login window ready.

## Part 1: Account and secure connection (1 minute)

- Point at the login window: "It says the connection is encrypted. The app checks the
  server's certificate and will not talk to anything else."
- Register a new account. Say: "Accounts are our own system. Passwords are hashed with
  PBKDF2, one million rounds. Weak passwords are rejected."
- Log in. Point at the **Getting started** checklist on the dashboard: it tells a new
  user the three steps, ticks each one off only when it has really succeeded (a created
  but unfinished backup doesn't count), and its buttons jump to the right screen. It
  disappears once a backup and a restore have both worked.

## Part 2: Connect providers (2 minutes)

- Open **Cloud Providers**, click **Add provider**, type *Local folder*, name it
  "Cloud A", path `C:\demo\provider-a`. Repeat for B and C.
- Say: "These are folders standing in for cloud accounts, because the demo has no
  paid accounts. The real S3 and S3-compatible adapter is the same interface. It is
  tested against a local S3 server, and Backblaze, Wasabi or AWS need only a bucket
  and keys."
- Show all three as *Healthy*.

## Part 3: Encrypted, distributed backup (3 minutes)

- Open **New Backup**, choose `C:\demo\documents`, name it "Demo", start.
- While the progress bar runs, say: "Each file is encrypted here on this computer
  first. The server only ever receives ciphertext."
- Open File Explorer to `provider-a`, `-b`, `-c` side by side. Say: "The file is cut
  into two data pieces plus one parity piece, one per provider. None of these can be
  opened. Open one in Notepad, and it is unreadable, and no single folder has the
  whole file."
- Open **Cloud Providers**: the **Stored** column now shows how much each provider holds, and
  the three numbers are almost equal, because each provider holds one equal-sized piece.
- Open **Backup History**: show the files, sizes, version numbers, and status.

## Part 4: Recovery and verification (2 minutes)

- Open **Recover Files**, pick a file, choose a destination, recover.
- Compare the original and the recovered file: open both, or run
  ```bash
  certutil -hashfile C:\demo\documents\<file> SHA256
  certutil -hashfile C:\demo\restored\<file> SHA256
  ```
  Say: "Identical hashes, so the bytes are identical."

- Optional: on **Recover Files** select the whole backup and press **Restore whole backup…**, choose an
  empty folder. Every file comes back with its folder layout; compare a few hashes. Press it again
  into the same folder to show the "files already exist" question.

## Part 5: The strong demo: a provider goes down (2 minutes)

- In File Explorer **rename** `provider-b` to `provider-b-offline`.
- Open **Cloud Providers** (or press **Check status** if you are already there). The app
  re-checks providers when you open this screen and every 5 minutes, so `provider-b`
  turns to *Error* within a couple of seconds and a warning appears in the header.
- In **Recover Files**, recover the same file again.
- Say: "One provider is gone. The missing piece is rebuilt from the other data piece
  and the parity piece. Same result." Compare the hashes again.
- Rename the folder back and open the screen again (or press **Check status**); the status
  returns to *Connected* and the header warning disappears.
- Optional extra: in **Cloud Providers** select a provider, **Disconnect** it, then
  **Reconnect…** it with the same folder. The app reports that it found the stored
  backup pieces again. Reconnecting with a different, empty folder instead shows the
  "not found" warning.

## Part 6: Tampering is detected (1 minute)

- Open a fragment file in `provider-c`, change a few bytes in a hex editor or with
  ```bash
  python -c "p=r'C:\demo\provider-c\<fragment file>'; d=bytearray(open(p,'rb').read()); d[10]^=255; open(p,'wb').write(d)"
  ```
- Recover again. Say: "The hash no longer matches, so that piece is treated as
  lost and rebuilt. Corrupted data is never handed back silently."
- Open **Activity**: there is a *Warning: Fragment corrupted* entry naming the piece and the provider.
  Say: "The file came back intact, but I'm told that one provider handed back bad data, because
  that provider is now one failure away from losing the file." (Proven on real Backblaze, Storj and
  Filebase buckets: one cloud unreachable, and separately one piece overwritten with random bytes;
  every restored file was byte-for-byte identical.)

## Part 7: Extra features, if time allows (1 minute)

- **Backup Schedules**: create a daily schedule, show *Run now*, and explain that it
  runs while the app is open and catches up when it is reopened.
- **Activity**: show the log of everything just done. Filter to warnings and point at
  the "Provider unreachable" entry from Part 5 and any failed sign-in.
- **Backup Sets**: add a set covering the demo folder and press **Back up now**; it is stored as
  a new dated backup. Then add a new file to that folder and press **Back up now** again: the new
  file is in the second backup, because a set remembers *places*, not files. The same button is on
  the dashboard.
- **Settings**: change password; mention that it signs out every other session and
  that login attempts are rate limited.
- **Two-factor login**: in Settings press *Turn on…*, confirm the password, scan the QR code with
  an authenticator app and type the 6-digit code, then save the backup codes. Log out and log in
  again: after the password the app asks for the code. Say: "A stolen or guessed password is no
  longer enough. A code works once, so a copied code can't be replayed, and wrong guesses are
  limited per account from any address." (Needs a phone with an authenticator app.)

## Part 8: The locked copy survives losing everything else (optional, 2 minutes)

This part needs a bucket with **Object Lock** enabled (for example Backblaze B2: create the bucket with
Object Lock on, and a key limited to it that may manage retention and bypass governance). The
rehearsal proves the same thing against a local stand-in; the live version needs a real bucket, so
prepare and test it the day before, and skip it if the bucket is not ready.

- Connect the Object Lock bucket as a provider (Providers, S3-compatible storage).
- **New Backup**: choose the demo folder and tick **Also keep a locked, protected copy (Object Lock)**.
  Read out the explanation that appears: one provider will hold a whole copy, still encrypted, that
  nobody can delete or change until the date shown. Choose that provider, 1 day, tick the confirmation,
  start the backup.
- Say: "The ordinary backup is split across providers as before. On top of that, one extra encrypted
  copy is locked at the provider itself, so even with my password and the provider's own keys, a
  deletion is refused until that date. It only counts as protected after the provider confirms the
  lock; if it can't, I'm told, and the ordinary backup is unaffected."
- **History**: the *Locked copy* column shows the provider and the release date for each file.
- The disaster: delete the ordinary pieces by hand (the three provider folders from Part 2), then
  open **Recover**. A normal restore now fails with a clear message that points at the locked copy.
- Select the file and press **Restore from locked copy…**. It comes back, and the recovery history
  says it was restored from the locked copy. Say: "The copy is checked against the fingerprint taken
  at backup time, so bad data is never handed back silently, and nothing falls back to this route
  without my choosing it."
- Be ready for the trade-off question (see below): with this option on, one provider holds a whole
  copy of the encrypted file, and the master key that decrypts it is held by this platform, not by them.

After the demo: delete the locked test files with the bypass permission (or wait for the 1 day to
pass), then empty the bucket, so no locked objects or storage charges are left behind.

## Questions to expect, and short answers

| Question | Answer |
|---|---|
| Can the platform read my files? | Technically yes: the server holds the master key that wraps the data keys. Chosen so password reset does not destroy backups; a zero-knowledge design is future work. |
| Why not derive the key from my password? | Reset would lose all data, and forgetting a password would too. |
| What if two providers fail? | Recovery reports failure. XOR parity tolerates one. Reed-Solomon would tolerate more; it is the documented upgrade. |
| Why XOR parity and not replication? | With three or more providers none holds a whole file, and the extra storage is 1/(n-1) instead of 100% or more. With only two providers it becomes mirroring: each holds all of the encrypted data. |
| Why not use an existing backup tool? | The project's point is the integration: local encryption, multi-provider distribution, integrity verification and recovery under failure. |
| Did you write your own encryption? | No. Fernet from the `cryptography` library and Django's password hasher; two-factor codes come from the `pyotp` library, and QR codes from `segno`. The custom part is the design around them. |
| What if I lose my phone? | One of the eight one-time backup codes works in place of the app; each is stored only as a hash and works once. Using one is logged as a warning. |
| Is it tested? | 811 automated tests, including end-to-end tests over real TLS and a local S3 server, provider outages and corrupted data. |
| Can someone find out which emails have accounts? | Password reset gives the same answer either way. The sign-up form does say "already exists", like most sign-up forms, but it is rate limited; closing it would need email confirmation of sign-ups, which is not built. |
| Did you test with real clouds? | Yes, by hand on Backblaze B2, Storj and Filebase: backup, restore, one provider unreachable, one piece overwritten with random bytes, and reconnecting. The automated tests use a local S3 server. The optional locked copy is not yet tried on a real account. |
| Can the locked copy be deleted? | Not by an ordinary delete or overwrite, even with the right password or key: the provider itself refuses until the release date. The limit is stated in SECURITY.md: governance mode can be lifted by a key that has the special bypass permission, so someone holding such a key can still remove it. That is deliberate, so a mistake or test data can be undone. Compliance mode, which nobody can override, closes it at a cost and is future work. |
| Doesn't the locked copy break "no provider holds a whole file"? | Yes, and the docs say so: when the option is on, one provider holds a whole file, still encrypted, and it is the user's explicit choice with the trade-off shown. The ordinary distributed backup is unchanged. |
| What if the provider cannot lock it? | It is not called protected. The ordinary backup stays valid, the copy is marked failed, and the user sees a warning. |
| What would you do next? | PostgreSQL, a background service for schedules, Reed-Solomon, master-key rotation or a key management service. |

## If something goes wrong

- **Client cannot connect:** is the server terminal still running and showing port
  8443? Are the certificates in `certs/` present?
- **Local folder not offered:** `DEBUG` must be `True` in `.env`.
- **A backup fails with fewer than two providers:** connect at least two healthy
  providers before starting.
