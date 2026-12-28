"""Store objects as blobs in one Azure container, which must already exist."""

from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import partial
from urllib.parse import urlsplit

from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import ContainerClient, StorageErrorCode

from app.util.config import StorageSettings
from app.util.storage.base import (
    ObjectExistsError,
    ObjectNotFoundError,
    StorageUnavailableError,
    check_key,
)


def error_code(error: AzureError) -> str | None:
    """The service's error code, which the SDK attaches without declaring it."""
    return getattr(error, "error_code", None)


@dataclass(frozen=True, slots=True, kw_only=True)
class BlobStore:
    client: ContainerClient

    def read(self, key: str) -> bytes:
        check_key(key)
        try:
            return self.client.download_blob(key).readall()
        except ResourceNotFoundError as error:
            # A missing container is also "not found", but it is not a missing object.
            if error_code(error) != StorageErrorCode.blob_not_found:
                raise StorageUnavailableError(f"cannot read {key!r}") from error
            raise ObjectNotFoundError(f"no object at {key!r}") from error
        except AzureError as error:
            raise StorageUnavailableError(f"cannot read {key!r}") from error

    def write(self, key: str, data: bytes, *, overwrite: bool = False) -> None:
        check_key(key)
        try:
            self.client.upload_blob(key, data, overwrite=overwrite)
        except ResourceExistsError as error:
            if error_code(error) != StorageErrorCode.blob_already_exists:
                raise StorageUnavailableError(f"cannot write {key!r}") from error
            raise ObjectExistsError(f"an object already exists at {key!r}") from error
        except AzureError as error:
            raise StorageUnavailableError(f"cannot write {key!r}") from error

    def exists(self, key: str) -> bool:
        check_key(key)
        try:
            # BlobClient.exists() would report a missing container as a missing blob.
            self.client.get_blob_client(key).get_blob_properties()
        except ResourceNotFoundError as error:
            if error_code(error) != StorageErrorCode.blob_not_found:
                raise StorageUnavailableError(f"cannot check {key!r}") from error
            return False
        except AzureError as error:
            raise StorageUnavailableError(f"cannot check {key!r}") from error
        return True


def build_client(build: Callable[[], ContainerClient]) -> ContainerClient:
    try:
        client = build()
        # The SDK accepts a malformed port; reading it here makes it fail now.
        _ = urlsplit(client.url).port
    except ValueError:
        # The SDK's message can repeat the connection string, so drop the cause.
        raise StorageUnavailableError("invalid blob storage configuration") from None
    return client


@contextmanager
def open_blob_store(settings: StorageSettings, container: str) -> Generator[BlobStore]:
    """Use the connection string when set, else the account URL and Azure identity."""
    if settings.connection_string is not None:
        connect = partial(
            ContainerClient.from_connection_string,
            settings.connection_string.get_secret_value(),
            container,
        )
        with build_client(connect) as client:
            yield BlobStore(client=client)
        return
    if settings.account_url is None:
        raise StorageUnavailableError("no blob storage account is configured")
    with closing(DefaultAzureCredential()) as credential:
        connect = partial(
            ContainerClient, settings.account_url, container, credential=credential
        )
        with build_client(connect) as client:
            yield BlobStore(client=client)
