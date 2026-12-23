"""
Common interface every storage provider adapter implements.

Provider-specific code (SDKs, authentication, error types) stays inside
the adapter, so backup and recovery logic only ever talks to this
interface and providers can be added or swapped without touching it.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

# Object Lock settings shared by every adapter that supports it. Governance mode can still be
# lifted by a key with the special "bypass governance" permission, which keeps test data
# removable; compliance mode cannot be undone by anyone, so it is not offered.
LOCK_MODE = "GOVERNANCE"
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 3000


class ProviderError(Exception):
    """Base class for storage provider failures."""


class ProviderUnavailableError(ProviderError):
    """The provider can't be reached or used right now."""


class ObjectNotFoundError(ProviderError):
    """The requested remote object doesn't exist."""


class ProviderConfigurationError(ProviderError):
    """The provider can't be used as configured: unknown type, or missing/unreadable credentials."""


class StorageAdapter(ABC):
    @abstractmethod
    def upload(self, remote_path: str, data: bytes) -> None:
        """Store data at remote_path, replacing anything already there."""

    @abstractmethod
    def download(self, remote_path: str) -> bytes:
        """Return the bytes stored at remote_path. Raises ObjectNotFoundError if absent."""

    @abstractmethod
    def delete(self, remote_path: str) -> None:
        """Remove remote_path. Deleting something that doesn't exist is not an error."""

    @abstractmethod
    def exists(self, remote_path: str) -> bool:
        """Whether an object is stored at remote_path."""

    @abstractmethod
    def health_check(self) -> bool:
        """Whether the provider is currently reachable and usable."""


class ObjectLockError(ProviderError):
    """Object Lock could not be used, or the provider did not confirm what was asked."""


class ObjectLockNotEnabledError(ObjectLockError):
    """The bucket was not set up for Object Lock (it needs Object Lock and versioning)."""


class ObjectLockPermissionError(ObjectLockError):
    """The credentials are not allowed to read or set retention."""


class ObjectLockedError(ObjectLockError):
    """A delete was refused: the version is under retention (or the key may not delete it)."""


@dataclass(frozen=True)
class LockStatus:
    """What the provider says about one stored version. Both None means: not locked."""

    mode: str | None
    retain_until: datetime | None  # timezone-aware, UTC


@dataclass(frozen=True)
class LockedObject:
    """A stored version the provider has confirmed is locked."""

    version_id: str
    mode: str
    retain_until: datetime  # timezone-aware, UTC


class ObjectLockAdapter(StorageAdapter):
    """
    An adapter for storage that can lock objects against deletion for a period (S3 Object Lock).
    A separate interface, so adapters that cannot lock (the local folder) need not pretend to.
    """

    @abstractmethod
    def object_lock_enabled(self) -> bool:
        """Whether the bucket was set up with Object Lock. Raises ObjectLockError if unknowable."""

    @abstractmethod
    def upload_locked(self, remote_path: str, data: bytes, retention_days: int) -> LockedObject:
        """
        Store data and lock that version for retention_days. Returns only once the provider has
        confirmed the lock by reading it back; otherwise raises ObjectLockError and, when the
        object is still unlocked, removes it again.
        """

    @abstractmethod
    def lock_status(self, remote_path: str, version_id: str | None = None) -> LockStatus:
        """The lock the provider reports for a stored version. Raises if it cannot be confirmed."""

    @abstractmethod
    def download_version(self, remote_path: str, version_id: str) -> bytes:
        """
        Read one specific stored version. Needed because an ordinary delete by name only hides
        a locked object behind a delete marker; the locked version itself is still there.
        """

    @abstractmethod
    def delete_version(
        self, remote_path: str, version_id: str, bypass_governance: bool = False
    ) -> None:
        """
        Delete one specific version. Raises ObjectLockedError while retention is in force, unless
        bypass_governance is set and the credentials hold that permission.
        """
