"""Storage backend selection from validated settings (issue #285)."""

import importlib
from pathlib import Path
import traceback

import pytest

from app.util.config import ConfigurationError

BACKEND = "TRADEVALUE_STORAGE_BACKEND"
ROOT = "TRADEVALUE_STORAGE_ROOT"
ACCOUNT_URL = "TRADEVALUE_STORAGE_ACCOUNT_URL"
CONNECTION_STRING = "TRADEVALUE_STORAGE_CONNECTION_STRING"
INGESTION_CONTAINER = "TRADEVALUE_STORAGE_INGESTION_CONTAINER"
ML_CONTAINER = "TRADEVALUE_STORAGE_ML_CONTAINER"

SECRET_MARKER = "c2VjcmV0LW1hcmtlcg"
SECRET = f"AccountName=devaccount;AccountKey={SECRET_MARKER}=="
HTTPS_URL = "https://account.blob.core.windows.net"


def require(module: str, name: str):
    loaded = importlib.import_module(module)
    if not hasattr(loaded, name):
        raise ImportError(f"cannot import name {name!r} from {module!r}")
    return getattr(loaded, name)


@pytest.fixture
def load():
    return require("app.util.environment", "load_storage_settings")


def test_root_alone_selects_the_local_backend_and_default_containers(load, tmp_path):
    settings = load({ROOT: str(tmp_path)})

    assert settings.backend is require("app.util.config", "StorageBackend").LOCAL
    assert settings.local_root == Path(tmp_path)
    assert settings.ingestion_container == "ingestion-data"
    assert settings.ml_container == "ml-artifacts"


@pytest.mark.parametrize(
    ("credential", "value"),
    [
        pytest.param(ACCOUNT_URL, HTTPS_URL, id="account-url"),
        pytest.param(CONNECTION_STRING, SECRET, id="connection-string"),
    ],
)
def test_blob_backend_needs_one_credential_and_no_root(load, credential, value):
    settings = load(
        {
            BACKEND: "blob",
            credential: value,
            INGESTION_CONTAINER: "other-ingestion",
            ML_CONTAINER: "other-ml",
        }
    )

    assert settings.backend is require("app.util.config", "StorageBackend").BLOB
    assert settings.local_root is None
    if credential == ACCOUNT_URL:
        assert settings.account_url == value
        assert settings.connection_string is None
    else:
        assert settings.account_url is None
        assert settings.connection_string.get_secret_value() == value
    assert settings.ingestion_container == "other-ingestion"
    assert settings.ml_container == "other-ml"


def test_connection_string_is_absent_from_settings_text(load):
    settings = load({BACKEND: "blob", CONNECTION_STRING: SECRET})

    assert settings.connection_string.get_secret_value() == SECRET
    assert SECRET_MARKER not in repr(settings)
    assert SECRET_MARKER not in str(settings)


@pytest.mark.parametrize(
    ("values", "named"),
    [
        pytest.param({}, (ROOT,), id="nothing-set"),
        pytest.param({ROOT: "   "}, (ROOT,), id="blank-root"),
        pytest.param({CONNECTION_STRING: SECRET}, (ROOT,), id="local-without-root"),
        pytest.param(
            {BACKEND: "blob"},
            (ACCOUNT_URL, CONNECTION_STRING),
            id="blob-without-credential",
        ),
        pytest.param(
            {BACKEND: "blob", ACCOUNT_URL: HTTPS_URL, CONNECTION_STRING: SECRET},
            (ACCOUNT_URL, CONNECTION_STRING),
            id="blob-with-both-credentials",
        ),
        pytest.param(
            {BACKEND: "blob", ACCOUNT_URL: "http://account.blob.core.windows.net"},
            (ACCOUNT_URL,),
            id="http-account-url",
        ),
        pytest.param(
            {BACKEND: "blob", ACCOUNT_URL: "account.blob.core.windows.net"},
            (ACCOUNT_URL,),
            id="account-url-without-scheme",
        ),
        pytest.param(
            {
                BACKEND: "blob",
                ACCOUNT_URL: "http://account.blob.core.windows.net",
                CONNECTION_STRING: SECRET,
            },
            (ACCOUNT_URL, CONNECTION_STRING),
            id="bad-url-beside-secret",
        ),
        pytest.param(
            {BACKEND: "blob", ACCOUNT_URL: "https://:443"},
            (ACCOUNT_URL,),
            id="account-url-port-without-host",
        ),
        pytest.param(
            {BACKEND: "blob", ACCOUNT_URL: "https://@"},
            (ACCOUNT_URL,),
            id="account-url-empty-userinfo-without-host",
        ),
        pytest.param(
            {
                BACKEND: "blob",
                ACCOUNT_URL: f"{HTTPS_URL}?sv=2024-11-04&sig={SECRET_MARKER}",
            },
            (ACCOUNT_URL,),
            id="account-url-with-sas-query",
        ),
        pytest.param(
            {BACKEND: "blob", ACCOUNT_URL: f"{HTTPS_URL}#{SECRET_MARKER}"},
            (ACCOUNT_URL,),
            id="account-url-with-fragment",
        ),
        pytest.param(
            {
                BACKEND: "blob",
                ACCOUNT_URL: f"https://user:{SECRET_MARKER}@account.blob.core.windows.net",
            },
            (ACCOUNT_URL,),
            id="account-url-with-userinfo",
        ),
        pytest.param(
            {BACKEND: "blob", ACCOUNT_URL: f"https://[{SECRET_MARKER}]"},
            (ACCOUNT_URL,),
            id="account-url-with-bad-bracketed-host",
        ),
        pytest.param(
            {BACKEND: "blob", ACCOUNT_URL: SECRET},
            (ACCOUNT_URL,),
            id="connection-string-as-account-url",
        ),
        pytest.param(
            {BACKEND: "s3", ROOT: "/unused", CONNECTION_STRING: SECRET},
            (BACKEND,),
            id="unknown-backend",
        ),
    ],
)
def test_unusable_configuration_names_the_setting_without_the_secret(
    load, values, named
):
    with pytest.raises(ConfigurationError) as raised:
        load(values)

    message = str(raised.value)
    assert any(name in message for name in named), message
    assert SECRET_MARKER not in "".join(traceback.format_exception(raised.value))
    assert SECRET_MARKER not in repr(raised.value)
