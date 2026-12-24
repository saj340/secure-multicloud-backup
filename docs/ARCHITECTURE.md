# Architecture Overview

## 1. What the system does

A user selects files or folders on their own computer. The desktop application
encrypts them locally, and the server splits the encrypted data across several
cloud storage providers the user has connected, so that losing any one provider
does not lose the backup. When three or more providers take part, no single one
holds a complete copy; with only two, the pieces mirror each other and each holds
all of the encrypted data. On recovery the pieces are fetched, checked against
recorded hashes, reassembled, and decrypted on the user's computer.

## 2. Components

```
 +-------------------------+          HTTPS (TLS, certificate verified)          +---------------------------+
 |  Desktop client         |  <------------------------------------------------> |  Django REST API          |
 |  PySide6, runs alone    |     JSON requests, "Authorization: Token ..."       |  accounts  backups        |
 |                         |                                                     |  providers protection     |
 |  - encrypts / decrypts  |                                                     |  monitoring               |
 |  - reads / writes files |                                                     +-------------+-------------+
 |  - runs schedules       |                                                                   |
 +-------------------------+                                          storage adapter interface |
                                                                                               v
                                              +-----------------+   +-----------------+   +-----------------+
                                              | Provider A      |   | Provider B      |   | Provider C      |
                                              | (S3 / B2 / ...) |   | (S3 / B2 / ...) |   | (S3 / B2 / ...) |
                                              +-----------------+   +-----------------+   +-----------------+
```

| Part | Where | Responsibility |
|---|---|---|
| Desktop client | `client/` | GUI, local file access, **encryption and decryption**, scheduler |
| Authentication | `accounts/` | Registration, login, expiring tokens, password reset, rate limiting |
| Backup and recovery | `backups/` | Jobs, files, versions, schedules, recovery operations, the pipeline |
| Cloud providers | `providers/` | Provider records, encrypted credentials, adapters (local folder, S3, S3-compatible) |
| Data protection | `protection/` | Data-key handling, fragmentation with parity, integrity records |
| Monitoring | `monitoring/` | Activity log |

The client is a separate program from the server. It is not a website and needs no
browser.

## 3. Backup flow

1. The client asks the server to create a backup job and start a file version.
2. The server generates a random data key for that version and returns it over
   HTTPS. Only a copy wrapped with the master key is stored.
3. The client encrypts the file **locally** with that key (Fernet: AES-128-CBC with
   an HMAC-SHA256 authentication tag) and uploads only the ciphertext.
4. The server splits the ciphertext into n-1 equal data fragments plus one XOR
   parity fragment, where n is the number of currently healthy providers (at least 2).
5. Each fragment goes to a different provider through the adapter interface. The
   server records where each one is and its SHA-256 hash, plus a whole-file hash.
6. *Optional:* if the user asked for a locked copy, the server then uploads the whole
   ciphertext to one Object Lock provider, locks that version for the chosen period, reads
   the lock back from the provider, and only then records the copy as protected. A failure
   here is recorded and warned about but never undoes step 5.

## 4. Recovery flow

1. The client asks for a recovery of a chosen file version.
2. The server downloads the fragments from the providers that are reachable.
3. Each fragment is checked against its recorded hash. A missing or corrupted
   fragment is treated as lost.
4. If at most one fragment is lost, it is rebuilt from the others by XOR. The
   whole ciphertext is then verified against the whole-file hash.
5. The client receives the ciphertext and the data key, decrypts locally, and
   writes the file.

*Alternative route:* if the user chose "Restore from locked copy", steps 2 to 4 are replaced by
one read of the locked object from its provider, by version id, checked against the whole-file
hash. No other provider is contacted.

## 5. Key design decisions

Each row is a choice that had realistic alternatives; the reason is what to say
when asked "why".

| Decision | Chosen | Alternatives considered | Why |
|---|---|---|---|
| Client type | Standalone PySide6 desktop app + JSON API | Web application; Electron | Requirement that it runs as its own program; encryption belongs on the user's machine; Python throughout |
| Backend | Django + Django REST Framework | Flask, FastAPI | Mature auth, ORM, migrations and test tooling; a small team can finish it |
| Authentication | Custom email-based user model, DRF tokens | Session cookies; third-party login | A desktop client has no cookie store; requirement to build accounts ourselves; Django's password hasher is still used, never custom crypto |
| Encryption | Envelope encryption: random key per file version, wrapped by a master key | Key derived from the login password; one key for everything | A password-derived key would make password reset destroy every backup. Per-version keys limit the damage of any one key leaking |
| Where encryption runs | On the client | On the server | Data is protected before it leaves the computer, as the project brief requires |
| Distribution | n-1 data fragments + 1 XOR parity | Full replication; k-of-n Reed-Solomon | Combines fragmentation (no provider holds the whole file) with redundancy (survives one failure) using very simple, testable code. With 2 providers it becomes mirroring. Full replication wastes space; Reed-Solomon is more code than the project needs |
| Providers | User-chosen; any number from 2 | Fixed three providers | The brief says providers depend on which accounts the user has |
| Cloud access | S3 API (covers AWS S3, Backblaze B2, Wasabi, R2, MinIO) | One SDK per vendor | One adapter reaches most providers; new ones need only a small class |
| Scheduling | Runs in the desktop app while open, catches up on next open | Server-side scheduler; OS service | The files and keys live on the user's computer, so the server cannot run a backup for them |
| Database | SQLite in development | PostgreSQL | Zero setup; Django's ORM makes the move a settings change (not yet done) |

## 6. Data model

`User`, `RateLimitCounter` (accounts) - `BackupJob`, `File`, `FileVersion`,
`BackupSchedule`, `BackupSet`, `RecoveryOperation`, `ProtectedCopy` (backups) - `CloudProvider`,
`StorageLocation` (providers) - `IntegrityRecord` (protection) - `ActivityLog`
(monitoring).

Relationships that matter: a `BackupJob` holds `File`s; each run adds a new
`FileVersion` per file, so history is never overwritten. A `FileVersion` has
several `StorageLocation`s, one per fragment, each pointing at a provider and
carrying its `fragment_index`. `IntegrityRecord` stores the hashes used to verify
both whole files and individual fragments.

## 7. Size of the work

About 8,360 lines of application code and 8,140 lines of tests (Python, counting
non-blank lines and excluding migrations and the `tools/` scripts), 35 API endpoints,
14 database models, 811 automated tests that run in about four minutes and need no
cloud account. (Counted on 23 December 2026; the figures change with every feature.)

| Area | Code | Tests |
|---|---:|---:|
| client | 4,827 | 3,906 |
| backups | 1,169 | 1,562 |
| providers | 859 | 1,209 |
| accounts | 663 | 700 |
| protection | 413 | 395 |
| config | 347 | 246 |
| monitoring | 80 | 125 |

## 8. Known limitations (state these before an examiner finds them)

- **Not zero-knowledge.** The server holds the master key and can decrypt stored
  data keys. This was a conscious choice (see the password-reset reasoning above).
- **Tolerates one provider failure**, not two. XOR parity protects against exactly one. The
  optional locked copy is a second route that survives more, at the price that one provider then
  holds a whole (encrypted) copy. See SECURITY.md §3b.
- **Reconnecting needs the same storage.** A disconnected provider can be reconnected
  in place with new credentials, which makes its stored fragments reachable again. If
  the credentials lead to a different bucket or folder, the app warns that fragments
  were not found, but it cannot prove the two places are the same; it only samples the
  25 most recent fragments.
- **Provider health is re-checked automatically** (on opening the Providers or Dashboard
  screen and every 5 minutes), but one failed check marks a provider as unreachable at once.
  A short network blip therefore shows a warning that clears at the next check. Requiring
  two failures in a row would remove that noise.
- **Schedules and backup sets store paths from one computer.** They are only meaningful on the
  computer where they were created.
- **Local-folder providers are for development and demos only.**
- **Scheduled backups need the app open.** A background service is not built.
- **Rate limits are per client IP**, which needs real-address forwarding behind a proxy.
- **DST** shifts a schedule by an hour until it is next edited.
- **One active session per account.**
- **SQLite** is used; the PostgreSQL move is not done.
- **Real-cloud testing is partial.** Backup, restore, a provider being unreachable, a corrupted piece
  and reconnecting were run by hand on real Backblaze B2, Storj and Filebase buckets; the automated
  tests use a local S3 server (moto). The optional locked copy (Object Lock) has so far only been
  tested against that local server, not on a real account.
- **A provider address is checked, then connected to.** The check that a user-supplied S3 endpoint
  resolves only to public addresses and the connection itself look the name up separately, so a
  hostile DNS server could in principle answer differently the second time (DNS rebinding). Closing it
  needs connecting to the checked address or an outbound firewall. See docs/SECURITY_REVIEW.md, F3.
- **Registration reveals whether an email already has an account.** Password reset does not; sign-up
  does, as most sign-up forms do, and it is rate limited. Hiding it would need email confirmation of
  sign-ups, which is not built. See docs/SECURITY_REVIEW.md, F4.
