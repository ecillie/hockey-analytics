"""Object storage behind one contract, with a local folder or blob backend."""

import os
from collections.abc import Generator
from contextlib import contextmanager

from app.util.config import StorageBackend, StorageSettings
from app.util.storage.base import ObjectStore, StorageUnavailableError
from app.util.storage.local import LocalStore


@contextmanager
def open_store(settings: StorageSettings, container: str) -> Generator[ObjectStore]:
    """Open the backend the settings name, bound to one container."""
    if container in ("", ".", "..") or "/" in container or "\\" in container:
        raise StorageUnavailableError(f"invalid container name: {container!r}")
    if settings.backend is StorageBackend.BLOB:
        # Imported here so that local storage never loads the Azure SDK.
        from app.util.storage.blob import open_blob_store

        with open_blob_store(settings, container) as store:
            yield store
        return
    root = settings.local_root
    # A mistyped root must fail rather than start a new tree on the first write.
    if root is None or not os.path.isdir(root):
        raise StorageUnavailableError(f"storage root is not a directory: {root}")
    yield LocalStore(directory=root / container)
