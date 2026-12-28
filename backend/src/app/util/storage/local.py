"""Store objects as files under one local directory."""

import os
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile

from app.util.storage.base import (
    ObjectExistsError,
    ObjectNotFoundError,
    StorageUnavailableError,
    check_key,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class LocalStore:
    directory: Path

    def read(self, key: str) -> bytes:
        path = self.locate(key)
        try:
            return path.read_bytes()
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError) as error:
            raise ObjectNotFoundError(f"no object at {key!r}") from error
        except OSError as error:
            raise StorageUnavailableError(f"cannot read {key!r}") from error

    def write(self, key: str, data: bytes, *, overwrite: bool = False) -> None:
        path = self.locate(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # The temporary file is removed on exit, whether or not it was published.
            with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as staged:
                staged.write(data)
                staged.close()
                if overwrite:
                    os.replace(staged.name, path)
                else:
                    publish_new(Path(staged.name), path, key)
        except OSError as error:
            raise StorageUnavailableError(f"cannot write {key!r}") from error

    def exists(self, key: str) -> bool:
        path = self.locate(key)
        try:
            return S_ISREG(path.stat().st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as error:
            raise StorageUnavailableError(f"cannot check {key!r}") from error

    def locate(self, key: str) -> Path:
        check_key(key)
        return self.directory / key


def publish_new(staged: Path, path: Path, key: str) -> None:
    """Link the staged file into place; linking fails if the name is taken."""
    try:
        os.link(staged, path)
    except FileExistsError as error:
        if path.is_dir():
            raise StorageUnavailableError(f"a directory is at {key!r}") from error
        raise ObjectExistsError(f"an object already exists at {key!r}") from error
