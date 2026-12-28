"""The object-store contract, its errors and the key rules every backend shares."""

from typing import Protocol


class StorageKeyError(ValueError):
    """The key is not a safe relative object name."""


class ObjectNotFoundError(LookupError):
    """No object is stored under the key."""


class ObjectExistsError(RuntimeError):
    """An object is already stored under the key."""


class StorageUnavailableError(RuntimeError):
    """The backend could not complete the operation."""


class ObjectStore(Protocol):
    def read(self, key: str) -> bytes: ...

    def write(self, key: str, data: bytes, *, overwrite: bool = False) -> None: ...

    def exists(self, key: str) -> bool: ...


def check_key(key: str) -> None:
    """Accept only "/"-separated names with no empty, "." or ".." segment."""
    unsafe_segment = any(part in {"", ".", ".."} for part in key.split("/"))
    if unsafe_segment or "\\" in key or "\0" in key:
        raise StorageKeyError(f"unsafe object key: {key!r}")
