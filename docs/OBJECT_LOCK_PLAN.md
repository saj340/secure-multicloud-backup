# Protected Multi-Cloud Backup: Implementation Plan (Tasks 59, 60, 61)

Draft of 23 December 2026. Status: **plan only, nothing implemented yet.**

This plan follows the steps the expansion description asks for: review the existing code, verify the
provider documentation, decide what to reuse, list what must change, and build one feature at a time.

## 1. What we are building

A user can switch on **"Protected copy"** for a backup. The existing backup is unchanged (encrypted,
split into pieces, spread over the providers). In addition, **one complete encrypted copy** of each
file version is stored at a provider that supports Object Lock, and locked for a retention period the
user chose. During that period the copy cannot be deleted or overwritten, even with the account's
normal key, which protects against accidental deletion, a hostile deletion and ransomware.

| Task | Stage | Goal |
|---|---|---|
| 59 | Stage 1 | Object Lock on Backblaze, on its own: adapter, capability check, retention, read-back, deletion test |
| 60 | Stage 2 | Connect it to the backup workflow, record it, show it in the app, recover from it |
| 61 | Stage 3 | Test partial failures and document the results |

The original readable file is never uploaded. Only ciphertext leaves the user's computer, as today.

## 2. What the existing code gives us (review findings)

| Area | Where | What it means for this feature |
|---|---|---|
| Backup flow | client encrypts (`client/backup_service.py`), then `POST` ciphertext to `backups/views.py`, which calls `store_ciphertext` in `backups/manager.py` | The **server already holds the whole ciphertext** at the moment it splits it. Storing a protected copy is one more step in that function. |
| Pieces | `StorageLocation` (one row per piece), `IntegrityRecord` (SHA-256 per piece and for the whole file) | A whole-file hash of the ciphertext **already exists**, so a protected copy can be verified with no new hashing code. |
| Recovery | `recover_ciphertext` rebuilds from pieces; `RecoveryKeyView` releases the data key | A second source (the protected copy) fits beside it. The client's decrypt step is unchanged. |
| Adapters | `providers/adapters/base.py` (5 methods), `s3.py` (boto3, already used for Backblaze, Storj, Filebase) | Reuse the S3 adapter. It has no lock features yet. |
| Capabilities | `providers/manager.py` builds adapters; no notion of what a provider can do | Needs a small capability check. |
| Version record | `FileVersion.protection_metadata` (JSON), `upload_status` | Not suited to queryable data such as expiry dates. |
| UI | New Backup screen (`client/windows/new_backup_page.py`), History, Recover, Cloud Providers | Option goes on New Backup; status shows on History and Recover. |
| Tests | 647 tests; `moto` is the fake S3 server used for adapter tests | See section 3: moto supports Object Lock, so most work needs no account. |

## 3. What is verified, and what is not

**From Backblaze's official documentation** (pages updated 2023 to 2025):

- Object Lock can be enabled when a bucket is created or on an existing bucket.
- Enabling it does nothing alone: objects are protected only once a default retention (1 to 3,000 days) or a per-object retention is set.
- The S3 API needs an application key made in the web interface or API (the master key is not supported). It needs the capabilities `writeBucketRetentions`, `readBucketRetentions`, `writeFileRetentions`, `readFileRetentions`, plus `bypassGovernance` to delete governance-locked files, plus the normal file permissions.

**From experiments with moto** (our test fake, version 5.2.3):

| Operation | Result |
|---|---|
| Create a bucket with Object Lock | works |
| `put_object_retention` | works |
| Read lock mode and date back with `head_object` | **works** |
| Delete a locked object version | refused (`AccessDenied`) |
| Delete with bypass-governance | allowed (this is how test data is cleaned up) |
| `get_object_retention` | **fails with HTTP 500 in moto** (a bug in the fake, for every date format) |

Consequence: the adapter reads the lock status with `head_object` first and falls back to
`get_object_retention`. Both are standard S3 calls; **which one Backblaze accepts must be checked on the
real account.**

**Not yet verified (must be checked on a real Backblaze account before relying on it):**

1. Whether Object Lock is available on a free account.
2. Whether `head_object` returns the lock fields on Backblaze, or only `get_object_retention` does.
3. Whether a bucket-restricted web-interface key gets the retention capabilities by default (one search summary said it does not; the official pages do not say).
4. Whether lock headers on `put_object` are accepted (the documentation does not cover them). The plan avoids relying on it: upload first, then `put_object_retention`, which is documented.
5. The delete behaviour in a versioned bucket: deleting by name only adds a delete marker, while the locked version stays. The deletion test must target the **version id**.

## 4. Design decisions

| # | Decision | Options | Choice and why |
|---|---|---|---|
| D1 | Where to record a protected copy | (a) JSON in `protection_metadata`; (b) a `StorageLocation` row with a special index; (c) a new model | **(c) new model `ProtectedCopy`.** Expiry and status must be queryable. Reusing `StorageLocation` would be counted by storage totals, reconnect checks and the "pieces" logic. |
| D2 | Who uploads the copy | (a) the client, directly to the cloud; (b) the server | **(b) the server**, inside `store_ciphertext`. It already holds the ciphertext and the credentials; the client never receives cloud keys. |
| D3 | If the protected copy fails | (a) fail the whole backup; (b) keep the backup, mark the copy as failed | **(b).** The distributed backup is the primary guarantee. The user is told clearly that the protected copy failed, and it is never reported as protected. |
| D4 | Retention mode | governance or compliance | **Governance only, for now.** Compliance cannot be undone by anyone, which would lock test data and surprise users. Governance is deletable with the special permission, so test cleanup stays possible. |
| D5 | Retention period | free choice or presets | The user types a number of days (1 to 3,000, Backblaze's range). The screen shows the exact release date and says the copy **cannot be deleted before then**. Default for development: 1 day. |
| D6 | Which provider holds it | fixed Backblaze, or any capable provider | **Any connected provider whose bucket reports Object Lock enabled**, chosen in the app. Only Backblaze is tested. |
| D7 | When is it "protected" | when the upload finishes | **Only after the provider confirms**: read back the mode and the retain-until date and compare them with what was requested. |
| D8 | Recovery from the copy | new client logic or reuse | Reuse: add a `source` choice on the existing recovery download. The server fetches the one object, **checks the whole-file SHA-256**, and returns it. The client decrypts exactly as today. |
| D9 | Object names | descriptive | Ids only, as for pieces: `u{user}/job{job}/file{file}/v{n}/protected.bin`. The provider never learns file names. |
| D10 | Requiring the user's acknowledgement | UI only | **UI and server.** The server rejects a retention request that lacks `acknowledged: true`. |

## 5. Changes by file

| File | Change |
|---|---|
| `providers/adapters/base.py` | Add an optional `LockableAdapter` interface: `object_lock_enabled()`, `upload_locked(path, data, days)`, `lock_status(path, version_id)`. Existing adapters are untouched. |
| `providers/adapters/s3.py` | Implement it with boto3: `get_object_lock_configuration`, `put_object` then `put_object_retention` (storing the returned version id), read-back by `head_object` with fallback to `get_object_retention`. If retention cannot be set, delete the just-uploaded unlocked object. |
| `providers/manager.py` | `supports_object_lock(provider)` (a failed check means "no", never an error). |
| `providers/serializers.py`, `client/windows/providers_page.py` | Show "Object Lock" supported or not for each provider. |
| `backups/models.py` + new migration | New `ProtectedCopy`: file version (one to one), provider, remote path, remote version id, mode, retention days, retain-until, status (`pending`, `protected`, `failed`), verified at, error message, size. |
| `backups/serializers.py`, `backups/views.py` | Accept `protection: {retention_days, acknowledged}` when a version is started; return a `protection` summary on each version. |
| `backups/manager.py` | `store_protected_copy` called at the end of `store_ciphertext`; `recover_from_protected_copy`; activity log entries (`protected_copy_created`, `protected_copy_failed`). |
| `client/api_client.py`, `client/backup_service.py` | Send the protection option; add the recovery source choice. |
| `client/windows/new_backup_page.py` | "Protected copy" option: provider, number of days, the release date, an explanation, and a required confirmation. |
| `client/windows/history_page.py`, `recover_page.py`, `activity_page.py` | Show status and expiry; "Restore from protected copy" action; readable labels. |
| `docs/SECURITY.md`, `docs/ARCHITECTURE.md` | State the trade-off (section 7) and describe the new flow. |
| Tests | New files per stage, listed in section 8. |

Not touched: the encryption, fragmentation, key handling and the normal recovery path.

## 6. How the spec's security requirements are met

| Requirement | How |
|---|---|
| Files encrypted before upload | The copy is the same ciphertext the client already produced. No new plaintext path. |
| Credentials protected | The server uses the existing encrypted credentials. The client never sees them. |
| HTTPS | Unchanged. The adapter's endpoint checks still apply. |
| Users reach only their own backups | `ProtectedCopy` is reached only through the owner's file versions, with the same owner checks. Tested with a second user. |
| Integrity checked on recovery | Whole-file SHA-256 compared before returning data. A tampered copy is rejected. |
| Keys and metadata stay available | The wrapped key lives with the version as today. **Without the master key and the database the copy is unreadable, so the master-key backup tool matters even more.** |
| Object Lock verified through the provider's API | Read-back and comparison (D7). |
| Retention explained before enabling | UI text plus a server-side acknowledgement (D10). |
| No false success | Status is `protected` only after confirmation; otherwise `failed`, with a warning in the activity log. |
| No sensitive data in logs | Log entries carry ids, provider name and dates only. A test checks that no key or credential text appears. |
| Existing features keep working | The option is off by default, and the existing 647 tests must stay green after every step. |

## 7. The trade-off to state openly

Today, with three or more providers, **no single provider holds a whole file**. With a protected copy, **one provider holds the whole
ciphertext** of that file. It is still encrypted and the key is not stored with it, so the provider
cannot read it, but the sentence in `SECURITY.md` section 3 must say "unless the protected copy option
is on". This is why the option is off by default and explained before it is used.

## 8. Work plan: one small step at a time

**Stage 1 (Task 59). Most of it needs no cloud account, because moto supports Object Lock.**

| Step | Work | Done when |
|---|---|---|
| 1.1 | Adapter methods and capability check, with tests against moto | tests pass; mutations caught |
| 1.2 | Handling of failures: bucket without lock, key without permission (simulated), provider down | each gives a clear error, nothing left behind |
| 1.3 | **Real-account check** (needs the new Backblaze account): upload a small encrypted test file, lock it for 1 day, read it back, try to delete its version (must be refused), delete with bypass-governance (cleanup), confirm the bucket is empty | all five unverified points in section 3 answered and recorded as evidence |

**Stage 2 (Task 60).**

| Step | Work |
|---|---|
| 2.1 | `ProtectedCopy` model, migration, serializers, API option |
| 2.2 | `store_protected_copy` in the backup flow, including the failure rules (D3, D7) |
| 2.3 | Recovery from the protected copy with the hash check |
| 2.4 | New Backup option, status display, provider column |
| 2.5 | Run it for real with Storj and Backblaze: one file protected, then recovered |

**Stage 3 (Task 61).** Tests of partial failures, wrong credentials and permissions, recovery with one
provider down and from the protected copy, deletion attempts during retention, and the written results.

**Tests to write** (all against moto unless marked real): lock detection; locked upload and read-back;
deletion refused; bypass cleanup; retention failure removes the unlocked object; copy failure keeps the
main backup and reports `failed`; no `protected` status without confirmation; recovery from the copy
with two pieces lost; tampered copy rejected; other user denied; acknowledgement required; no secrets in
logs; existing flows unchanged; the UI option and confirmation; plus the real-account checks above.

## 9. What I need from you

1. **New Backblaze account** with a private bucket. Enable **Object Lock** on it, and tell me which options the page shows.
2. **An application key** limited to that bucket with the capabilities listed in section 3. If the web page cannot select the retention capabilities, I will give you the exact command line to create the key. **You type the key into the app yourself.**
3. Storj and Filebase accounts can wait until Stage 2 step 2.5.
4. Your decisions on D4 (governance only), D5 (1 to 3,000 days, default 1 for development) and D6 (any capable provider).

## 10. Risks

- Free-tier availability of Object Lock is unknown. If it needs a paid plan, Stage 1 step 1.3 changes and we use moto evidence plus a short paid test.
- `head_object` may not return lock fields on Backblaze. The fallback exists, and the real check decides which is primary.
- Locked test data cannot be deleted until it expires or is bypassed. Every test uses small files, 1 day, governance, and a key with `bypassGovernance`.
- Schedule: three tasks over Weeks 10 to 12 with other work in parallel. Stage 1 can finish early in Week 11 if the account exists by then.
- A provider that locks for a shorter time than asked is rejected by the adapter, but that object is already locked and the failed record has no version id for it, so it would stay at the provider unrecorded. Not seen in any test or provider; the real-account check should try to provoke or rule it out.

## 11. Progress (updated 23 December 2026)

| Step | State | Notes |
|---|---|---|
| 1.1 Adapter and capability check | Done, committed | 39 adapter tests; 26 + 4 mutations, all caught |
| 1.2 Failure handling | Done with 1.1 | Missing versioning, missing Object Lock, no permission, retention failure each give a clear error and leave nothing unlocked behind |
| 1.3 Real Backblaze check | **Waiting for the new account** | Still the only way to answer the five open questions in section 3 |
| 2.1 Model, API, request validation | Done, committed | Server enforces the acknowledgement, 1 to 3000 days and a live Object Lock check |
| 2.2 Storing the copy | Done, committed | Confirmed by read-back before it counts as protected; failures never touch the ordinary backup |
| 2.3 Recovery from the copy | Done | Read by version id (a delete marker cannot hide it), SHA-256 checked, explicit choice, no silent fallback |
| 2.4 Screens | Done | New Backup option with required confirmation, Locked copy column, Restore from locked copy, activity labels |
| 2.5 Real run with Storj and Backblaze | Waiting for accounts | |
| 3 Partial failures, written results | After 2.5 | Most partial-failure cases are already covered by moto tests; Stage 3 adds the real-cloud ones and the write-up |

Choices made while building, beyond the plan: the retention default stays at 1 day for now (to be
raised before release); locked copies are offered from New Backup only, not from scheduled runs or
backup sets; a failed copy is not retried automatically (a retry would need the ciphertext rebuilt from
the pieces, and is listed as future work); the provider list for the option is asked live, only when the
option is ticked.
