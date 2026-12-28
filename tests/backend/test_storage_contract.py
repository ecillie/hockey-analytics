"""One object-store contract for the local and blob backends (issue #285).

The ``local-store`` cases build LocalStore directly; the ``local`` and ``blob``
cases go through open_store. Blob cases need TEST_STORAGE_CONNECTION_STRING.
"""

from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
import importlib
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import threading
import traceback
from uuid import uuid4

import pytest


LOCAL_BACKENDS = [
    pytest.param("local_store", id="local-store"),
    pytest.param("opened_local", id="local"),
]
ALL_BACKENDS = [
    *LOCAL_BACKENDS,
    pytest.param("opened_blob", marks=pytest.mark.integration, id="blob"),
]


def require(module: str, name: str):
    loaded = importlib.import_module(module)
    if not hasattr(loaded, name):
        raise ImportError(f"cannot import name {name!r} from {module!r}")
    return getattr(loaded, name)


def storage_error(name: str):
    return require("app.util.storage.base", name)


def read_tree(root: Path) -> dict[str, bytes | None]:
    """Everything on disk under root; directories map to None."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def read_container(client) -> dict[str, bytes | None]:
    return {
        blob.name: client.download_blob(blob.name).readall()
        for blob in client.list_blobs()
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class StoreScenario:
    store: object
    contents: Callable[[], dict[str, bytes | None]]

    def files(self) -> dict[str, bytes]:
        return {
            name: data for name, data in self.contents().items() if data is not None
        }


@pytest.fixture
def local_store(tmp_path: Path) -> StoreScenario:
    directory = tmp_path / "root" / "ingestion-data"
    directory.mkdir(parents=True)
    store = require("app.util.storage.local", "LocalStore")(directory=directory)
    return StoreScenario(store=store, contents=partial(read_tree, tmp_path))


@pytest.fixture
def local_settings(tmp_path: Path):
    root = tmp_path / "root"
    for container in ("ingestion-data", "ml-artifacts"):
        root.joinpath(container).mkdir(parents=True, exist_ok=True)
    load = require("app.util.environment", "load_storage_settings")
    return load({"TRADEVALUE_STORAGE_ROOT": str(root)})


@pytest.fixture
def opened_local(local_settings, tmp_path: Path) -> Generator[StoreScenario]:
    open_store = require("app.util.storage", "open_store")
    with open_store(local_settings, local_settings.ingestion_container) as store:
        yield StoreScenario(store=store, contents=partial(read_tree, tmp_path))


@pytest.fixture
def blob_connection_string() -> str:
    value = os.environ.get("TEST_STORAGE_CONNECTION_STRING")
    if not value:
        raise pytest.skip.Exception("blob tests require TEST_STORAGE_CONNECTION_STRING")
    return value


@pytest.fixture
def opened_blob(blob_connection_string: str) -> Generator[StoreScenario]:
    from azure.storage.blob import ContainerClient

    container = f"contract-{uuid4().hex}"
    with ContainerClient.from_connection_string(
        blob_connection_string, container
    ) as client:
        client.create_container()
        try:
            load = require("app.util.environment", "load_storage_settings")
            open_store = require("app.util.storage", "open_store")
            settings = load(
                {
                    "TRADEVALUE_STORAGE_BACKEND": "blob",
                    "TRADEVALUE_STORAGE_CONNECTION_STRING": blob_connection_string,
                }
            )
            with open_store(settings, container) as store:
                yield StoreScenario(
                    store=store, contents=partial(read_container, client)
                )
        finally:
            client.delete_container()


@pytest.fixture(params=ALL_BACKENDS)
def scenario(request: pytest.FixtureRequest) -> StoreScenario:
    return request.getfixturevalue(request.param)


@pytest.fixture(params=LOCAL_BACKENDS)
def local_scenario(request: pytest.FixtureRequest) -> StoreScenario:
    return request.getfixturevalue(request.param)


@pytest.mark.parametrize(
    ("key", "data"),
    [
        pytest.param("raw/2024/skaters.csv", b"\x00\xff\r\nplayer,1\n", id="nested"),
        pytest.param("models/v1..2/.manifest", b"{}", id="dots-inside-names"),
        pytest.param("empty.bin", b"", id="empty-object"),
    ],
)
def test_written_bytes_are_read_back_from_durable_storage(scenario, key, data):
    store = scenario.store
    assert store.exists(key) is False

    store.write(key, data)

    assert store.exists(key) is True
    assert store.read(key) == data
    ((name, stored),) = scenario.files().items()
    assert name == key or name.endswith(f"/{key}")
    assert stored == data


def test_existing_object_is_replaced_only_on_request(scenario):
    store = scenario.store
    exists_error = storage_error("ObjectExistsError")
    store.write("runs/a/report.json", b"first")
    store.write("runs/b/report.json", b"neighbour")

    with pytest.raises(exists_error):
        store.write("runs/a/report.json", b"second")

    assert store.read("runs/a/report.json") == b"first"
    assert sorted(scenario.files().values()) == [b"first", b"neighbour"]

    store.write("runs/a/report.json", b"2nd", overwrite=True)
    store.write("runs/c/report.json", b"created", overwrite=True)

    assert store.read("runs/a/report.json") == b"2nd"
    assert store.read("runs/b/report.json") == b"neighbour"
    assert store.read("runs/c/report.json") == b"created"
    assert sorted(scenario.files().values()) == [b"2nd", b"created", b"neighbour"]


def test_concurrent_creates_have_exactly_one_winner(scenario):
    store = scenario.store
    exists_error = storage_error("ObjectExistsError")
    writers, rounds = 8, 20

    def create(key: str, barrier: threading.Barrier, writer: int) -> int | None:
        barrier.wait(timeout=30)
        try:
            store.write(key, bytes([writer]) * 65536)
        except exists_error:
            return None
        return writer

    with ThreadPoolExecutor(max_workers=writers) as pool:
        for attempt in range(rounds):
            key = f"race/{attempt}.bin"
            contend = partial(create, key, threading.Barrier(writers))
            winners = [w for w in pool.map(contend, range(writers)) if w is not None]

            assert len(winners) == 1, f"round {attempt}: winners {winners}"
            assert store.read(key) == bytes([winners[0]]) * 65536

    assert len(scenario.files()) == rounds


def test_key_without_an_object_is_not_found(scenario):
    store = scenario.store
    not_found = storage_error("ObjectNotFoundError")
    store.write("season/2024/games.csv", b"games")

    for key in (
        "season/2025/games.csv",
        "season/2024",
        "season/2024/games.csv/part",
    ):
        assert store.exists(key) is False, key
        with pytest.raises(not_found):
            store.read(key)


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("", id="empty"),
        pytest.param(".", id="dot"),
        pytest.param("..", id="dot-dot"),
        pytest.param("../../sentinel.txt", id="climbs-out"),
        pytest.param("a/../b", id="inner-dot-dot"),
        pytest.param("a/./b", id="inner-dot"),
        pytest.param("a//b", id="empty-segment"),
        pytest.param("a/", id="trailing-slash"),
        pytest.param("a\\b", id="backslash"),
        pytest.param("a\ud800", id="unencodable"),
        pytest.param("{outside}/sentinel.txt", id="absolute"),
    ],
)
def test_unsafe_key_is_refused_without_touching_storage(scenario, tmp_path, key):
    store = scenario.store
    key_error = storage_error("StorageKeyError")
    tmp_path.joinpath("sentinel.txt").write_bytes(b"outside the store")
    key = key.format(outside=tmp_path.as_posix())
    before = scenario.contents()

    with pytest.raises(key_error):
        store.read(key)
    with pytest.raises(key_error):
        store.exists(key)
    with pytest.raises(key_error):
        store.write(key, b"intruder")
    with pytest.raises(key_error):
        store.write(key, b"intruder", overwrite=True)

    assert scenario.contents() == before
    assert tmp_path.joinpath("sentinel.txt").read_bytes() == b"outside the store"


@contextmanager
def capped_file_size(limit: int) -> Generator[None]:
    """Make the operating system fail any write that grows a file past limit."""
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        signal.signal(signal.SIGXFSZ, handler)


@pytest.mark.parametrize(
    ("key", "overwrite"),
    [
        pytest.param("big/new.bin", False, id="create"),
        pytest.param("big/kept.bin", True, id="overwrite"),
    ],
)
def test_write_failing_midway_leaves_storage_as_it_was(local_scenario, key, overwrite):
    store = local_scenario.store
    unavailable = storage_error("StorageUnavailableError")
    store.write("big/kept.bin", b"original")
    before = local_scenario.files()

    with capped_file_size(64 * 1024), pytest.raises(unavailable):
        store.write(key, b"x" * 1024 * 1024, overwrite=overwrite)

    assert local_scenario.files() == before


def test_unreadable_disk_is_unavailable_rather_than_missing(local_scenario, tmp_path):
    if os.geteuid() == 0:
        raise pytest.skip.Exception("permission bits do not stop the root user")
    store = local_scenario.store
    unavailable = storage_error("StorageUnavailableError")
    store.write("locked/object.bin", b"kept")
    (stored,) = tmp_path.rglob("object.bin")

    stored.parent.chmod(0)
    try:
        with pytest.raises(unavailable):
            store.read("locked/object.bin")
        with pytest.raises(unavailable):
            store.exists("locked/object.bin")
        with pytest.raises(unavailable):
            store.write("locked/other.bin", b"new")
    finally:
        stored.parent.chmod(0o700)

    assert list(local_scenario.files().values()) == [b"kept"]


@pytest.mark.parametrize(
    ("name", "base"),
    [
        pytest.param("StorageKeyError", ValueError, id="key"),
        pytest.param("ObjectNotFoundError", LookupError, id="not-found"),
        pytest.param("ObjectExistsError", RuntimeError, id="exists"),
        pytest.param("StorageUnavailableError", RuntimeError, id="unavailable"),
    ],
)
def test_storage_errors_are_distinct_and_keep_their_bases(name, base):
    names = (
        "StorageKeyError",
        "ObjectNotFoundError",
        "ObjectExistsError",
        "StorageUnavailableError",
    )
    error = storage_error(name)

    assert issubclass(error, base)
    assert [other for other in names if issubclass(error, storage_error(other))] == [
        name
    ]


def test_importing_the_package_loads_neither_blob_nor_azure():
    modules = ("app.util.storage", "app.util.storage.base", "app.util.storage.local")
    for module in modules:
        importlib.import_module(module)
    program = (
        "import sys\n"
        f"import {', '.join(modules)}\n"
        "print([name for name in sys.modules "
        "if name == 'app.util.storage.blob' or name.split('.')[0] == 'azure'])\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "[]"


@pytest.mark.parametrize(
    ("opened", "module", "name"),
    [
        pytest.param(
            "opened_local",
            "app.util.storage.local",
            "LocalStore",
            id="local",
        ),
        pytest.param(
            "opened_blob",
            "app.util.storage.blob",
            "BlobStore",
            marks=pytest.mark.integration,
            id="blob",
        ),
    ],
)
def test_open_store_returns_the_backend_the_settings_name(
    request, opened, module, name
):
    scenario = request.getfixturevalue(opened)

    assert isinstance(scenario.store, require(module, name))


def test_open_store_binds_each_local_store_to_its_container(local_settings):
    open_store = require("app.util.storage", "open_store")
    with (
        open_store(local_settings, local_settings.ingestion_container) as ingestion,
        open_store(local_settings, local_settings.ml_container) as artifacts,
    ):
        ingestion.write("shared/key", b"ingestion")

        assert artifacts.exists("shared/key") is False
        artifacts.write("shared/key", b"model")
        assert ingestion.read("shared/key") == b"ingestion"


def test_opening_a_local_store_loads_neither_blob_nor_azure(tmp_path):
    program = (
        "import sys\n"
        "from app.util.environment import load_storage_settings\n"
        "from app.util.storage import open_store\n"
        "settings = load_storage_settings({'TRADEVALUE_STORAGE_ROOT': sys.argv[1]})\n"
        "with open_store(settings, settings.ingestion_container) as store:\n"
        "    store.write('a/key', b'data')\n"
        "    assert store.read('a/key') == b'data'\n"
        "print([name for name in sys.modules "
        "if name == 'app.util.storage.blob' or name.split('.')[0] == 'azure'])\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "[]"


@pytest.mark.parametrize(
    "root",
    [
        pytest.param("mistyped", id="missing"),
        pytest.param("a-file", id="not-a-directory"),
    ],
)
def test_local_root_that_is_not_a_directory_is_unavailable(tmp_path, root):
    tmp_path.joinpath("a-file").write_bytes(b"")
    load = require("app.util.environment", "load_storage_settings")
    open_store = require("app.util.storage", "open_store")
    unavailable = storage_error("StorageUnavailableError")
    settings = load({"TRADEVALUE_STORAGE_ROOT": str(tmp_path / root)})
    before = read_tree(tmp_path)

    with (
        pytest.raises(unavailable),
        open_store(settings, settings.ingestion_container),
    ):
        pass

    assert read_tree(tmp_path) == before


def test_container_folder_is_created_on_first_write(tmp_path):
    load = require("app.util.environment", "load_storage_settings")
    open_store = require("app.util.storage", "open_store")
    settings = load({"TRADEVALUE_STORAGE_ROOT": str(tmp_path)})

    with open_store(settings, settings.ingestion_container) as store:
        assert store.exists("a/key") is False
        assert read_tree(tmp_path) == {}
        store.write("a/key", b"data")

    assert tmp_path.joinpath("ingestion-data", "a", "key").read_bytes() == b"data"


@pytest.mark.parametrize(
    ("connection_string", "container"),
    [
        pytest.param("MARKER", "c", id="no-equals"),
        pytest.param("AccountKey=MARKER", "c", id="key-without-account-name"),
        pytest.param("BlobEndpoint=https://", "c", id="no-host"),
        pytest.param(
            "BlobEndpoint=https://?sv=1&sig=MARKER", "c", id="no-host-with-sas"
        ),
        pytest.param(
            "BlobEndpoint=http://127.0.0.1:1O000/acct?sv=1&sig=MARKER",
            "c",
            id="bad-port",
        ),
        pytest.param(
            "BlobEndpoint=https://a.blob.core.windows.net?sv=1&sig=MARKER",
            "",
            id="empty-container",
        ),
    ],
)
def test_bad_blob_configuration_is_unavailable_and_hides_secrets(
    connection_string, container
):
    load = require("app.util.environment", "load_storage_settings")
    open_blob_store = require("app.util.storage.blob", "open_blob_store")
    unavailable = storage_error("StorageUnavailableError")
    settings = load(
        {
            "TRADEVALUE_STORAGE_BACKEND": "blob",
            "TRADEVALUE_STORAGE_CONNECTION_STRING": connection_string,
        }
    )

    with pytest.raises(unavailable) as raised, open_blob_store(settings, container):
        pass

    assert "MARKER" not in "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize("backend", ["local", "blob"])
@pytest.mark.parametrize(
    "container",
    [
        pytest.param("", id="empty"),
        pytest.param(".", id="dot"),
        pytest.param("..", id="dot-dot"),
        pytest.param("a/b", id="slash"),
        pytest.param("a\\b", id="backslash"),
    ],
)
def test_container_that_is_not_one_segment_is_unavailable(tmp_path, backend, container):
    load = require("app.util.environment", "load_storage_settings")
    open_store = require("app.util.storage", "open_store")
    unavailable = storage_error("StorageUnavailableError")
    settings = load(
        {
            "TRADEVALUE_STORAGE_BACKEND": backend,
            "TRADEVALUE_STORAGE_ROOT": str(tmp_path),
            "TRADEVALUE_STORAGE_CONNECTION_STRING": (
                "BlobEndpoint=https://a.blob.core.windows.net?sv=1&sig=MARKER"
            ),
        }
    )

    with pytest.raises(unavailable), open_store(settings, container):
        pass


@pytest.mark.parametrize(
    "body_error",
    [
        pytest.param(None, id="normal-exit"),
        pytest.param(ValueError("from the body"), id="body-raises"),
    ],
)
def test_managed_identity_credential_is_closed_once(monkeypatch, body_error):
    closes = []

    class RecordingCredential:
        def get_token(self, *scopes, **kwargs):
            raise AssertionError("no request should be made")

        def close(self) -> None:
            closes.append(self)

    blob = importlib.import_module("app.util.storage.blob")
    monkeypatch.setattr(blob, "DefaultAzureCredential", RecordingCredential)
    load = require("app.util.environment", "load_storage_settings")
    settings = load(
        {
            "TRADEVALUE_STORAGE_BACKEND": "blob",
            "TRADEVALUE_STORAGE_ACCOUNT_URL": "https://a.blob.core.windows.net",
        }
    )
    raised = None

    try:
        with blob.open_blob_store(settings, settings.ingestion_container):
            assert closes == []
            if body_error is not None:
                raise body_error
    except ValueError as error:
        raised = error

    assert raised is body_error
    assert len(closes) == 1


@pytest.mark.integration
def test_missing_blob_container_is_unavailable_and_is_not_created(
    blob_connection_string,
):
    from azure.storage.blob import ContainerClient

    load = require("app.util.environment", "load_storage_settings")
    open_store = require("app.util.storage", "open_store")
    unavailable = storage_error("StorageUnavailableError")
    container = f"contract-{uuid4().hex}"
    settings = load(
        {
            "TRADEVALUE_STORAGE_BACKEND": "blob",
            "TRADEVALUE_STORAGE_CONNECTION_STRING": blob_connection_string,
        }
    )

    with open_store(settings, container) as store:
        operations = (
            partial(store.read, "a/key"),
            partial(store.exists, "a/key"),
            partial(store.write, "a/key", b"data"),
            partial(store.write, "a/key", b"data", overwrite=True),
        )
        for operation in operations:
            with pytest.raises(unavailable):
                operation()

    with ContainerClient.from_connection_string(
        blob_connection_string, container
    ) as client:
        assert client.exists() is False


@pytest.mark.integration
@pytest.mark.usefixtures("blob_connection_string")
def test_unreachable_blob_service_is_unavailable_rather_than_missing():
    from azure.storage.blob import ContainerClient

    blob_store = require("app.util.storage.blob", "BlobStore")
    unavailable = storage_error("StorageUnavailableError")
    secret = "dW5yZWFjaGFibGUtc2VjcmV0"
    connection_string = (
        "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;"
        f"AccountKey={secret};BlobEndpoint=http://127.0.0.1:1/devstoreaccount1;"
    )

    with ContainerClient.from_connection_string(
        connection_string, "contract", retry_total=0, connection_timeout=2
    ) as client:
        store = blob_store(client=client)
        operations = (
            partial(store.read, "a/key"),
            partial(store.exists, "a/key"),
            partial(store.write, "a/key", b"data"),
            partial(store.write, "a/key", b"data", overwrite=True),
        )
        for operation in operations:
            with pytest.raises(unavailable) as raised:
                operation()

            assert secret not in "".join(traceback.format_exception(raised.value))
