"""
Storage adapter for S3 and S3-compatible services (Amazon S3, Backblaze B2,
Wasabi, Cloudflare R2, MinIO, ...), through boto3.

All the boto3 specifics (client setup, error codes) stay in here; callers
only see the StorageAdapter interface and its errors.
"""

from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .base import (
    LOCK_MODE,
    MAX_RETENTION_DAYS,
    MIN_RETENTION_DAYS,
    LockedObject,
    LockStatus,
    ObjectLockedError,
    ObjectLockAdapter,
    ObjectLockError,
    ObjectLockNotEnabledError,
    ObjectLockPermissionError,
    ObjectNotFoundError,
    ProviderUnavailableError,
)

NOT_FOUND_CODES = {"NoSuchKey", "404", "NotFound"}
PERMISSION_CODES = {"AccessDenied", "403", "Forbidden", "AccessDeniedException"}
# What S3 services answer when a bucket or object has no lock configured.
NO_LOCK_CONFIG_CODES = {"ObjectLockConfigurationNotFoundError", "NoSuchObjectLockConfiguration"}
BUCKET_NOT_LOCKABLE_CODES = {"InvalidRequest", "InvalidBucketState", "InvalidArgument"}
# A provider may round the date it stores; anything within this of the request counts as confirmed.
DATE_TOLERANCE = timedelta(seconds=2)


def _error_code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "")


def _utc(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


class S3Adapter(ObjectLockAdapter):
    def __init__(
        self,
        bucket,
        access_key_id,
        secret_access_key,
        region=None,
        endpoint_url=None,
        max_attempts=3,
    ):
        for name, value in (
            ("bucket", bucket),
            ("access_key_id", access_key_id),
            ("secret_access_key", secret_access_key),
        ):
            if not isinstance(value, str) or not value:
                raise ValueError(name)

        self.bucket = bucket
        self._client = boto3.client(
            "s3",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region or "us-east-1",
            endpoint_url=endpoint_url or None,
            config=Config(
                retries={"max_attempts": max_attempts, "mode": "standard"},
                connect_timeout=10,
                read_timeout=60,
                # Custom endpoints (B2, MinIO, ...) all accept path-style addressing.
                s3={"addressing_style": "path"} if endpoint_url else {},
                # Recent boto3 adds checksum headers and streaming trailers to every
                # request. Amazon accepts them, but several S3-compatible services
                # (Storj, for one) reject uploads with "MissingContentLength". Only
                # send them when an operation requires it.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def upload(self, remote_path: str, data: bytes) -> None:
        key = self._key(remote_path)
        try:
            self._client.put_object(Bucket=self.bucket, Key=key, Body=data)
        except (ClientError, BotoCoreError) as exc:
            raise ProviderUnavailableError(f"Could not upload to {self.bucket}: {exc}") from exc

    def download(self, remote_path: str) -> bytes:
        key = self._key(remote_path)
        try:
            return self._client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as exc:
            if _error_code(exc) in NOT_FOUND_CODES:
                raise ObjectNotFoundError(f"No object at {remote_path!r}") from exc
            raise ProviderUnavailableError(
                f"Could not download from {self.bucket}: {exc}"
            ) from exc
        except BotoCoreError as exc:
            raise ProviderUnavailableError(f"Could not download from {self.bucket}: {exc}") from exc

    def delete(self, remote_path: str) -> None:
        key = self._key(remote_path)
        try:
            self._client.delete_object(Bucket=self.bucket, Key=key)  # S3 deletes are idempotent
        except (ClientError, BotoCoreError) as exc:
            raise ProviderUnavailableError(f"Could not delete from {self.bucket}: {exc}") from exc

    def exists(self, remote_path: str) -> bool:
        key = self._key(remote_path)
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError as exc:
            if _error_code(exc) in NOT_FOUND_CODES:
                return False
            raise ProviderUnavailableError(f"Could not check {self.bucket}: {exc}") from exc
        except BotoCoreError as exc:
            raise ProviderUnavailableError(f"Could not check {self.bucket}: {exc}") from exc

    def health_check(self) -> bool:
        try:
            self._client.head_bucket(Bucket=self.bucket)
            return True
        except (ClientError, BotoCoreError):
            return False

    # ------------------------------------------------------------- Object Lock

    def object_lock_enabled(self) -> bool:
        try:
            config = self._client.get_object_lock_configuration(Bucket=self.bucket)
        except ClientError as exc:
            code = _error_code(exc)
            if code in NO_LOCK_CONFIG_CODES:
                return False
            if code in PERMISSION_CODES:
                raise ObjectLockPermissionError(
                    f"This key may not read the Object Lock settings of {self.bucket}."
                ) from exc
            raise ProviderUnavailableError(f"Could not check {self.bucket}: {exc}") from exc
        except BotoCoreError as exc:
            raise ProviderUnavailableError(f"Could not check {self.bucket}: {exc}") from exc
        return config.get("ObjectLockConfiguration", {}).get("ObjectLockEnabled") == "Enabled"

    def upload_locked(self, remote_path: str, data: bytes, retention_days: int) -> LockedObject:
        key = self._key(remote_path)
        if (
            isinstance(retention_days, bool)
            or not isinstance(retention_days, int)
            or not MIN_RETENTION_DAYS <= retention_days <= MAX_RETENTION_DAYS
        ):
            raise ValueError(
                f"Retention must be a whole number of days from {MIN_RETENTION_DAYS} "
                f"to {MAX_RETENTION_DAYS}."
            )
        # Whole seconds: providers store the date without fractions.
        retain_until = (datetime.now(timezone.utc) + timedelta(days=retention_days)).replace(
            microsecond=0
        )

        try:
            version_id = self._client.put_object(Bucket=self.bucket, Key=key, Body=data).get(
                "VersionId"
            )
        except (ClientError, BotoCoreError) as exc:
            raise ProviderUnavailableError(f"Could not upload to {self.bucket}: {exc}") from exc
        if not version_id or version_id == "null":
            # Object Lock works on versions; a bucket without versioning cannot lock anything.
            self._discard(key, version_id)
            raise ObjectLockNotEnabledError(
                f"{self.bucket} does not keep object versions, so it cannot lock them."
            )

        try:
            self._client.put_object_retention(
                Bucket=self.bucket,
                Key=key,
                VersionId=version_id,
                Retention={"Mode": LOCK_MODE, "RetainUntilDate": retain_until},
            )
        except ClientError as exc:
            self._discard(key, version_id)
            code = _error_code(exc)
            if code in PERMISSION_CODES:
                raise ObjectLockPermissionError(
                    f"This key may not set retention on {self.bucket}."
                ) from exc
            if code in BUCKET_NOT_LOCKABLE_CODES | NO_LOCK_CONFIG_CODES:
                raise ObjectLockNotEnabledError(
                    f"{self.bucket} was not created with Object Lock enabled."
                ) from exc
            raise ProviderUnavailableError(f"Could not lock the object: {exc}") from exc
        except BotoCoreError as exc:
            self._discard(key, version_id)
            raise ProviderUnavailableError(f"Could not lock the object: {exc}") from exc

        # Never report a lock the provider has not confirmed.
        status = self.lock_status(remote_path, version_id)
        if status.mode is None:
            self._discard(key, version_id)
            raise ObjectLockError("The provider did not apply the lock.")
        if (
            status.mode != LOCK_MODE
            or status.retain_until is None
            or status.retain_until < retain_until - DATE_TOLERANCE
        ):
            raise ObjectLockError(
                f"The provider reports a different lock ({status.mode} until "
                f"{status.retain_until}) than the one requested."
            )
        return LockedObject(version_id, status.mode, status.retain_until)

    def lock_status(self, remote_path: str, version_id: str | None = None) -> LockStatus:
        key = self._key(remote_path)
        kwargs = {"Bucket": self.bucket, "Key": key}
        if version_id:
            kwargs["VersionId"] = version_id
        try:
            head = self._client.head_object(**kwargs)
        except ClientError as exc:
            code = _error_code(exc)
            if code in NOT_FOUND_CODES:
                raise ObjectNotFoundError(f"No object at {remote_path!r}") from exc
            if code in PERMISSION_CODES:
                raise ObjectLockPermissionError(
                    f"This key may not read {remote_path!r} in {self.bucket}."
                ) from exc
            raise ProviderUnavailableError(f"Could not check {self.bucket}: {exc}") from exc
        except BotoCoreError as exc:
            raise ProviderUnavailableError(f"Could not check {self.bucket}: {exc}") from exc

        mode, until = head.get("ObjectLockMode"), head.get("ObjectLockRetainUntilDate")
        if mode and until:
            return LockStatus(mode, _utc(until))

        # The HEAD answer carried no lock fields (some services leave them out): ask directly.
        try:
            retention = self._client.get_object_retention(**kwargs)["Retention"]
        except ClientError as exc:
            code = _error_code(exc)
            if code in NO_LOCK_CONFIG_CODES:
                return LockStatus(None, None)  # the provider says: no lock on this version
            if code in PERMISSION_CODES:
                raise ObjectLockPermissionError(
                    f"This key may not read retention in {self.bucket}."
                ) from exc
            raise ObjectLockError(f"Could not confirm the lock status: {exc}") from exc
        except BotoCoreError as exc:
            raise ObjectLockError(f"Could not confirm the lock status: {exc}") from exc
        return LockStatus(retention.get("Mode"), _utc(retention.get("RetainUntilDate")))

    def download_version(self, remote_path: str, version_id: str) -> bytes:
        key = self._key(remote_path)
        try:
            return self._client.get_object(Bucket=self.bucket, Key=key, VersionId=version_id)[
                "Body"
            ].read()
        except ClientError as exc:
            if _error_code(exc) in NOT_FOUND_CODES | {"NoSuchVersion"}:
                raise ObjectNotFoundError(f"No stored version at {remote_path!r}") from exc
            raise ProviderUnavailableError(
                f"Could not download from {self.bucket}: {exc}"
            ) from exc
        except BotoCoreError as exc:
            raise ProviderUnavailableError(f"Could not download from {self.bucket}: {exc}") from exc

    def delete_version(
        self, remote_path: str, version_id: str, bypass_governance: bool = False
    ) -> None:
        key = self._key(remote_path)
        kwargs = {"Bucket": self.bucket, "Key": key, "VersionId": version_id}
        if bypass_governance:
            kwargs["BypassGovernanceRetention"] = True
        try:
            self._client.delete_object(**kwargs)
        except ClientError as exc:
            if _error_code(exc) in PERMISSION_CODES:
                raise ObjectLockedError(
                    "The provider refused the delete: the version is still under retention, "
                    "or this key may not delete it."
                ) from exc
            raise ProviderUnavailableError(f"Could not delete from {self.bucket}: {exc}") from exc
        except BotoCoreError as exc:
            raise ProviderUnavailableError(f"Could not delete from {self.bucket}: {exc}") from exc

    def _discard(self, key: str, version_id: str | None) -> None:
        """Remove an object we just uploaded and could not lock, so no unlocked copy is left."""
        kwargs = {"Bucket": self.bucket, "Key": key}
        if version_id and version_id != "null":
            kwargs["VersionId"] = version_id
        try:
            self._client.delete_object(**kwargs)
        except (ClientError, BotoCoreError):
            pass  # best effort: the caller is already reporting the real problem

    @staticmethod
    def _key(remote_path: str) -> str:
        if not remote_path or remote_path.startswith("/"):
            raise ValueError(f"Invalid remote path: {remote_path!r}")
        return remote_path
