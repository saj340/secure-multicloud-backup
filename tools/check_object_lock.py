"""
Step 1.3 of docs/OBJECT_LOCK_PLAN.md: checks, against a REAL bucket, the things that cannot be
proven with the local test server. Run it yourself and paste the secret key at the hidden prompt:

    python tools/check_object_lock.py

It asks for the endpoint, region, bucket, key id and (hidden) secret key. Nothing is written to
disk except what you ask for with --save, and the secret is never printed.

What it does, all under one throw-away folder name in the bucket (it touches nothing else):
  1. asks the bucket whether Object Lock is enabled
  2. uploads ~1 KB of random bytes, locks that version for 1 day (governance), reads the lock back
  3. tries to delete the locked version (must be REFUSED)
  4. deletes the file by name, which in a versioned bucket only hides it, and reads the locked
     version back by its id
  5. tries sending the lock with the upload itself (informational)
  6. removes its own test objects using the bypass-governance permission, and checks none remain

If step 6 cannot remove them (the key lacks the bypass permission), the test files stay until the
1-day lock ends. They are ~1 KB each, but the script says so loudly.
"""

import getpass
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from providers.adapters.base import (  # noqa: E402
    ObjectLockedError,
    ObjectLockError,
    ObjectLockNotEnabledError,
    ObjectLockPermissionError,
    ProviderError,
)
from providers.adapters.s3 import S3Adapter  # noqa: E402

PASS, FAIL, INFO = "PASS", "FAIL", "INFO"


def run_checks(adapter, say=print):
    """Runs every check. Returns a list of (status, what, detail); never raises."""
    results = []

    def record(status, what, detail=""):
        results.append((status, what, detail))
        say(f"  [{status}] {what}" + (f"\n         {detail}" if detail else ""))

    client, bucket = adapter._client, adapter.bucket
    prefix = f"object-lock-check/{uuid.uuid4().hex[:10]}"
    path = f"{prefix}/test.bin"
    payload = os.urandom(1024)
    touched = []  # (key, version id) of everything this run created

    # 1 ------------------------------------------------------------------
    try:
        enabled = adapter.object_lock_enabled()
    except ObjectLockPermissionError as exc:
        record(FAIL, "Bucket reports whether Object Lock is enabled", f"key may not read it: {exc}")
        return results
    except ProviderError as exc:
        record(FAIL, "Bucket reports whether Object Lock is enabled", f"could not ask: {exc}")
        return results
    if not enabled:
        record(FAIL, "Object Lock is enabled on the bucket", "it is not: create the bucket with Object Lock on")
        return results
    record(PASS, "Object Lock is enabled on the bucket")

    # 2 ------------------------------------------------------------------
    locked = None
    try:
        locked = adapter.upload_locked(path, payload, retention_days=1)
        touched.append((adapter._key(path), locked.version_id))
        record(
            PASS,
            "Locked upload accepted and confirmed by the provider",
            f"{locked.mode} until {locked.retain_until:%Y-%m-%d %H:%M} UTC",
        )
    except ObjectLockPermissionError as exc:
        record(FAIL, "Locked upload", f"the key lacks a retention permission: {exc}")
    except ObjectLockNotEnabledError as exc:
        record(FAIL, "Locked upload", f"bucket cannot lock objects: {exc}")
    except (ObjectLockError, ProviderError, ValueError) as exc:
        record(FAIL, "Locked upload", str(exc))
    if locked is None:
        _cleanup(adapter, client, bucket, prefix, touched, record)
        return results

    head = client.head_object(Bucket=bucket, Key=adapter._key(path), VersionId=locked.version_id)
    has_fields = bool(head.get("ObjectLockMode") and head.get("ObjectLockRetainUntilDate"))
    record(
        INFO,
        "HEAD request returns the lock fields (decides the primary read-back)",
        "yes: HEAD is enough" if has_fields else "no: the separate retention call is used",
    )
    try:
        round_trip = adapter.download_version(path, locked.version_id) == payload
    except ProviderError as exc:
        round_trip = False
        record(FAIL, "Locked version reads back by its id", str(exc))
    else:
        record(PASS if round_trip else FAIL, "Locked version reads back by its id, identical bytes")

    # 3 ------------------------------------------------------------------
    try:
        adapter.delete_version(path, locked.version_id)
    except ObjectLockedError:
        record(PASS, "Deleting the locked version is REFUSED")
    except ProviderError as exc:
        record(INFO, "Deleting the locked version failed for another reason", str(exc))
    else:
        record(FAIL, "Deleting the locked version was ALLOWED", "the lock does not protect anything")

    # 4 ------------------------------------------------------------------
    try:
        adapter.delete(path)
    except ProviderError as exc:
        record(INFO, "Delete by name could not be tried", str(exc))
    else:
        try:
            still_there = adapter.download_version(path, locked.version_id) == payload
            problem = ""
        except ProviderError as exc:
            still_there, problem = False, str(exc)
        listing = client.list_object_versions(Bucket=bucket, Prefix=adapter._key(path))
        markers = listing.get("DeleteMarkers", [])
        for marker in markers:
            touched.append((marker["Key"], marker["VersionId"]))
        record(
            PASS if still_there else FAIL,
            "Delete by name hides the file but the locked version survives",
            f"{len(markers)} delete marker(s) created; locked version "
            + ("still readable by id" if still_there else f"NOT readable {problem}".strip()),
        )

    # 5 ------------------------------------------------------------------
    path2 = f"{prefix}/header.bin"
    try:
        until = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        sent = client.put_object(
            Bucket=bucket,
            Key=adapter._key(path2),
            Body=b"x",
            ObjectLockMode="GOVERNANCE",
            ObjectLockRetainUntilDate=until,
        )
        touched.append((adapter._key(path2), sent.get("VersionId")))
        record(INFO, "Lock can be sent with the upload itself", "accepted (not needed; we lock after uploading)")
    except Exception as exc:  # informational only
        code = getattr(exc, "response", {}).get("Error", {}).get("Code") or type(exc).__name__
        record(INFO, "Lock can be sent with the upload itself", f"not accepted ({code}); not needed")

    _cleanup(adapter, client, bucket, prefix, touched, record)
    return results


def _cleanup(adapter, client, bucket, prefix, touched, record):
    """Remove only what this run created, using the bypass-governance permission."""
    failed = 0
    listing = client.list_object_versions(Bucket=bucket, Prefix=adapter._key(prefix + "/"))
    found = {
        (item["Key"], item["VersionId"])
        for kind in ("Versions", "DeleteMarkers")
        for item in listing.get(kind, [])
    } | {(k, v) for k, v in touched if v}
    for key, version_id in sorted(found):
        try:
            adapter.delete_version(key, version_id, bypass_governance=True)
        except ProviderError:
            failed += 1
    left = client.list_object_versions(Bucket=bucket, Prefix=adapter._key(prefix + "/"))
    remaining = len(left.get("Versions", [])) + len(left.get("DeleteMarkers", []))
    if remaining == 0:
        record(PASS, "Cleanup with bypass-governance: the test folder is empty again")
    else:
        record(
            FAIL,
            "Cleanup could NOT remove everything",
            f"{remaining} object(s) remain under '{prefix}/' (about 1 KB each). The key probably lacks "
            "the bypass-governance permission; they unlock by themselves after 1 day.",
        )


def main():
    save = None
    if "--save" in sys.argv:
        save = Path(sys.argv[sys.argv.index("--save") + 1])
    print(__doc__.split("What it does")[0].strip().splitlines()[0])
    endpoint = input("Endpoint URL (for Backblaze: https://s3.<region>.backblazeb2.com): ").strip()
    region = input("Region (for example us-west-004): ").strip()
    bucket = input("Bucket name: ").strip()
    key_id = input("Application key ID: ").strip()
    secret = getpass.getpass("Application key (hidden, paste it): ").strip()

    adapter = S3Adapter(bucket, key_id, secret, region=region or None, endpoint_url=endpoint or None)
    lines = [f"Object Lock check {datetime.now():%Y-%m-%d %H:%M}  bucket={bucket}  endpoint={endpoint}"]

    def say(text):
        print(text)
        lines.append(text)

    say("")
    results = run_checks(adapter, say)
    failures = [r for r in results if r[0] == FAIL]
    say("")
    say("RESULT: " + ("all required checks passed" if not failures else f"{len(failures)} check(s) FAILED"))
    if save:
        save.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"Saved to {save}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
