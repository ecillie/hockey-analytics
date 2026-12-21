"""Typed development-URL inputs: DB_* parts, URL assembly and error naming.

Characterization tests pin the behavior through `load_database_settings`; the
rest exercise `DatabaseParts` / `assemble_database_url` directly (review F4, PH-9).
"""

import copy
import dataclasses
from collections.abc import Callable, Iterator, Mapping

import pytest
from pydantic import BaseModel, SecretStr, ValidationError

from app.util import config
from app.util.config import ConfigurationError, DatabaseSettings
from app.util.environment import load_database_settings

pytestmark = pytest.mark.unit

DEV = {"ENV": "dev", "DB_USER": "u", "DB_NAME": "d"}
SECRET_PASSWORD = " p@ss: w/d "
SECRET_PASSWORD_QUOTED = "%20p%40ss%3A%20w%2Fd%20"


def failing_names(error: ConfigurationError) -> set[str]:
    return {error.field, *(name for name, _ in error.others)}


def rejected(values: dict[str, str]) -> ConfigurationError:
    with pytest.raises(ConfigurationError) as failure:
        load_database_settings(values)
    return failure.value


@pytest.fixture
def make_parts():
    """Validate a plain mapping with DatabaseParts, failing while it is absent."""
    parts_class = getattr(config, "DatabaseParts", None)
    assert parts_class is not None, "DatabaseParts is not in place yet"

    def build(values: dict[str, str]):
        return parts_class.model_validate(values)

    return build


@pytest.fixture
def assemble():
    """The pure URL builder, failing while it is absent."""
    builder = getattr(config, "assemble_database_url", None)
    assert builder is not None, "assemble_database_url is not in place yet"
    return builder


class TestDevelopmentUrlCharacterization:
    """Today's observable dev URL assembly, pinned through the public loader."""

    def url(self, values: dict[str, str]) -> str:
        return load_database_settings(values).database_url.get_secret_value()

    def test_defaults_are_localhost_and_5432(self):
        assert self.url(DEV) == "postgresql://u@localhost:5432/d"

    # Rejects: a changed default host or port, or a stray ":" / empty credentials
    # segment when no password is configured.

    def test_host_and_port_are_honored(self):
        values = DEV | {"DB_HOST": "db.internal", "DB_PORT": "6543"}
        assert self.url(values) == "postgresql://u@db.internal:6543/d"

    # Rejects: hard-coded localhost/5432, or host and port swapped.

    def test_password_is_quoted_and_kept_verbatim(self):
        url = self.url(DEV | {"DB_PASSWORD": SECRET_PASSWORD})
        assert url == f"postgresql://u:{SECRET_PASSWORD_QUOTED}@localhost:5432/d"

    # Rejects: stripping the password's leading/trailing spaces, or leaving "@",
    # ":" or "/" unescaped so the URL parses into the wrong host.

    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "blank"])
    def test_blank_password_means_no_password(self, blank):
        assert self.url(DEV | {"DB_PASSWORD": blank}) == (
            "postgresql://u@localhost:5432/d"
        )

    # Rejects: treating "" as a real password and emitting "u:@localhost".

    @pytest.mark.parametrize("port", ["1", "65535"], ids=["lowest", "highest"])
    def test_port_boundaries_are_accepted(self, port):
        assert self.url(DEV | {"DB_PORT": port}).endswith(f"localhost:{port}/d")

    # Rejects: an off-by-one range (1 < port < 65535) that refuses the edges.

    @pytest.mark.parametrize(
        ("environment", "scoped"),
        [
            pytest.param("dev", "DEV_DATABASE_URL", id="dev"),
            pytest.param("nonprod", "NONPROD_DATABASE_URL", id="nonprod"),
            pytest.param("prod", "PROD_DATABASE_URL", id="prod"),
        ],
    )
    def test_scoped_url_beats_generic_url_and_parts(self, environment, scoped):
        values = DEV | {
            "ENV": environment,
            scoped: "postgresql://scoped.test/s",
            "DATABASE_URL": "postgresql://generic.test/g",
        }
        assert self.url(values) == "postgresql://scoped.test/s"

    # Rejects: a generic URL (or the assembled parts) winning over the scoped
    # variable, or looking up the scoped name for the wrong environment.

    @pytest.mark.parametrize("spelling", ["Dev", "DEV", " dev "])
    def test_environment_is_case_insensitive(self, spelling):
        settings = load_database_settings(DEV | {"ENV": spelling})
        assert settings.environment.value == "dev"
        assert settings.database_url.get_secret_value() == (
            "postgresql://u@localhost:5432/d"
        )

    # Rejects: a case-sensitive ENV match that rejects "Dev" or skips assembly.

    def test_mixed_case_environment_selects_the_scoped_variable(self):
        values = {
            "ENV": "Prod",
            "PROD_DATABASE_URL": "postgresql://prod.test/p",
            "NONPROD_DATABASE_URL": "postgresql://nonprod.test/n",
        }
        assert self.url(values) == "postgresql://prod.test/p"

    # Rejects: lowercasing for validation but building the scoped name from the
    # raw spelling ("Prod_DATABASE_URL").

    def test_empty_url_variables_count_as_unset(self):
        values = DEV | {"DEV_DATABASE_URL": "", "DATABASE_URL": "   "}
        assert self.url(values) == "postgresql://u@localhost:5432/d"

    # Rejects: an empty scoped/generic URL being used as the URL, or blocking the
    # fallback to the DB_* parts.

    @pytest.mark.parametrize("environment", ["nonprod", "prod"])
    def test_missing_url_outside_dev_names_the_scoped_variable(self, environment):
        error = rejected(
            {"ENV": environment, "DB_USER": "u", "DB_NAME": "d", "DATABASE_URL": ""}
        )
        assert error.field == f"{environment.upper()}_DATABASE_URL"
        assert f"{environment.upper()}_DATABASE_URL" in str(error)

    # Rejects: assembling a URL from DB_* parts outside dev, or naming the wrong
    # environment's variable.

    @pytest.mark.parametrize("port", ["abc", "0", "70000", "-1"])
    def test_bad_port_names_db_port(self, port):
        error = rejected(DEV | {"DB_PORT": port})
        assert error.field == "DB_PORT"
        assert "DB_PORT" in str(error)

    # Rejects: a bad port that is silently defaulted, clamped, or reported under
    # another variable. The reason wording is pydantic's and is not pinned.

    def test_missing_user_names_db_user(self):
        error = rejected({"ENV": "dev", "DB_NAME": "d"})
        assert "DB_USER" in str(error)

    def test_missing_name_names_db_name(self):
        error = rejected({"ENV": "dev", "DB_USER": "u"})
        assert "DB_NAME" in str(error)

    # Rejects: a defaulted user or database name, or an error that names neither.

    def test_secrets_stay_out_of_repr_and_dump(self):
        settings = load_database_settings(DEV | {"DB_PASSWORD": "hunter2-secret"})
        for text in (repr(settings), str(settings.model_dump())):
            assert "hunter2-secret" not in text
            assert "postgresql://" not in text

    # Rejects: a plain-str password or URL field leaking through repr/model_dump.

    @pytest.mark.parametrize(
        "bad",
        [
            pytest.param({"DB_PORT": "abc"}, id="bad-port"),
            pytest.param({"DB_POOL_SIZE": "0"}, id="bad-pool"),
            pytest.param({"DB_PORT": "abc", "DB_POOL_SIZE": "0"}, id="both"),
        ],
    )
    def test_secrets_stay_out_of_errors(self, bad):
        error = rejected(DEV | {"DB_PASSWORD": "hunter2-secret"} | bad)
        assert "hunter2-secret" not in str(error)
        assert "hunter2-secret" not in repr(error.reason)

    # Rejects: a typed-parts error path that echoes the input mapping or the
    # password in a validation message.

    def test_process_environment_is_not_read(self, monkeypatch):
        monkeypatch.setenv("DB_PORT", "abc")
        monkeypatch.setenv("DB_HOST", "stray.example")
        assert self.url(DEV) == "postgresql://u@localhost:5432/d"

    # Rejects: a typed model that regains environment sources and lets stray
    # process variables override the given mapping.


class TestDatabasePartsValidation:
    """DatabaseParts validated directly from a plain mapping."""

    def test_defaults(self, make_parts):
        parts = make_parts({"DB_USER": "u", "DB_NAME": "d"})
        assert (parts.user, parts.name) == ("u", "d")
        assert parts.host == "localhost"
        assert parts.port == 5432
        assert isinstance(parts.port, int)
        assert parts.password is None

    # Rejects: wrong defaults, or a port left as the string "5432".

    def test_values_are_read_from_db_variables(self, make_parts):
        parts = make_parts(
            {
                "DB_USER": "u",
                "DB_NAME": "d",
                "DB_HOST": "db.internal",
                "DB_PORT": "6543",
                "DB_PASSWORD": "pw",
            }
        )
        assert (parts.host, parts.port) == ("db.internal", 6543)
        assert isinstance(parts.password, SecretStr)
        assert parts.password.get_secret_value() == "pw"

    # Rejects: a wrong alias mapping (e.g. host read from DB_NAME) or a plain-str
    # password.

    def test_password_is_verbatim_and_secret(self, make_parts):
        parts = make_parts(
            {"DB_USER": "u", "DB_NAME": "d", "DB_PASSWORD": SECRET_PASSWORD}
        )
        assert parts.password.get_secret_value() == SECRET_PASSWORD
        assert SECRET_PASSWORD not in repr(parts)
        assert SECRET_PASSWORD not in str(parts.model_dump())

    # Rejects: the base-class strip applied to the password (no verbatim key), and
    # a password shown in repr or model_dump.

    def test_empty_values_count_as_unset(self, make_parts):
        parts = make_parts(
            {
                "DB_USER": "u",
                "DB_NAME": "d",
                "DB_HOST": "",
                "DB_PORT": "  ",
                "DB_PASSWORD": "",
            }
        )
        assert (parts.host, parts.port, parts.password) == ("localhost", 5432, None)

    # Rejects: "" kept as host/password or failing int parsing for a blank port.

    @pytest.mark.parametrize("port", ["abc", "0", "65536", "70000", "-1"])
    def test_bad_port_is_rejected_under_db_port(self, make_parts, port):
        with pytest.raises(ValidationError) as failure:
            make_parts({"DB_USER": "u", "DB_NAME": "d", "DB_PORT": port})
        assert [entry["loc"] for entry in failure.value.errors()] == [("DB_PORT",)]

    # Rejects: an unbounded port, or an error located under the field name
    # "port" instead of the variable the operator must fix.

    @pytest.mark.parametrize("port", ["1", "65535"])
    def test_port_boundaries_are_accepted(self, make_parts, port):
        parts = make_parts({"DB_USER": "u", "DB_NAME": "d", "DB_PORT": port})
        assert parts.port == int(port)

    # Rejects: exclusive bounds that refuse 1 or 65535.

    @pytest.mark.parametrize(
        ("values", "missing"),
        [
            pytest.param({"DB_NAME": "d"}, {"DB_USER"}, id="user"),
            pytest.param({"DB_USER": "u"}, {"DB_NAME"}, id="name"),
            pytest.param({}, {"DB_USER", "DB_NAME"}, id="both"),
        ],
    )
    def test_missing_required_parts_are_all_reported(self, make_parts, values, missing):
        with pytest.raises(ValidationError) as failure:
            make_parts(values)
        assert {entry["loc"][0] for entry in failure.value.errors()} == missing

    # Rejects: defaulting user or name, or stopping at the first missing part.

    def test_parts_are_frozen(self, make_parts):
        parts = make_parts({"DB_USER": "u", "DB_NAME": "d"})
        with pytest.raises(ValidationError):
            parts.port = 1

    # Rejects: a mutable parts model whose URL inputs change after validation.


class TestAssembleDatabaseUrl:
    """assemble_database_url is a pure function of the validated parts."""

    @pytest.mark.parametrize(
        ("values", "expected"),
        [
            pytest.param(
                {"DB_USER": "u", "DB_NAME": "d"},
                "postgresql://u@localhost:5432/d",
                id="defaults",
            ),
            pytest.param(
                {"DB_USER": "u", "DB_NAME": "d", "DB_HOST": "h", "DB_PORT": "1"},
                "postgresql://u@h:1/d",
                id="host-and-port",
            ),
            pytest.param(
                {"DB_USER": "u", "DB_NAME": "d", "DB_PASSWORD": SECRET_PASSWORD},
                f"postgresql://u:{SECRET_PASSWORD_QUOTED}@localhost:5432/d",
                id="password-verbatim-and-quoted",
            ),
            pytest.param(
                {"DB_USER": "trade value", "DB_NAME": "hockey/data"},
                "postgresql://trade%20value@localhost:5432/hockey%2Fdata",
                id="user-and-name-quoted-with-empty-safe-set",
            ),
        ],
    )
    def test_url_is_built_from_quoted_parts(
        self, make_parts, assemble, values, expected
    ):
        assert assemble(make_parts(values)).get_secret_value() == expected

    # Rejects: leaving "/" unquoted (default safe="/"), quoting the host, a
    # trailing ":" with no password, or a password segment before the user.

    def test_result_is_a_secret(self, make_parts, assemble):
        url = assemble(
            make_parts({"DB_USER": "u", "DB_NAME": "d", "DB_PASSWORD": "pw"})
        )
        assert isinstance(url, SecretStr)
        assert "pw" not in repr(url)

    # Rejects: returning a plain str that would leak the password in logs.

    def test_assembly_is_pure(self, make_parts, assemble):
        parts = make_parts({"DB_USER": "u", "DB_NAME": "d", "DB_PASSWORD": "pw"})
        before = parts.model_dump()
        first = assemble(parts).get_secret_value()
        assert assemble(parts).get_secret_value() == first
        assert parts.model_dump() == before

    # Rejects: an implementation that mutates its input or caches stale state.

    def test_loader_url_equals_assembled_url(self, make_parts, assemble):
        values = DEV | {
            "DB_HOST": "db.internal",
            "DB_PORT": "6543",
            "DB_PASSWORD": SECRET_PASSWORD,
        }
        expected = assemble(make_parts(values)).get_secret_value()
        settings = load_database_settings(values)
        assert settings.database_url.get_secret_value() == expected

    # Rejects: DatabaseSettings keeping a second, divergent assembly path.


class TestDatabaseSettingsErrorNaming:
    """Through the loader: every failing DB_* variable is named, and only those."""

    def test_missing_user_and_name_are_both_named(self):
        error = rejected({"ENV": "dev"})
        assert failing_names(error) == {"DB_USER", "DB_NAME"}

    # Rejects: today's single "DATABASE_URL requires ..." failure, which names
    # neither variable as its own failing field.

    def test_only_the_missing_part_is_named(self):
        error = rejected({"ENV": "dev", "DB_NAME": "d"})
        assert failing_names(error) == {"DB_USER"}
        assert "DB_NAME" not in str(error)

    # Rejects: a combined message that always lists both DB_USER and DB_NAME even
    # when only one is missing.

    def test_bad_port_and_bad_pool_size_are_both_named(self):
        error = rejected(DEV | {"DB_PORT": "abc", "DB_POOL_SIZE": "0"})
        message = str(error)
        assert "DB_PORT" in message
        assert "DB_POOL_SIZE" in message
        assert failing_names(error) == {"DB_PORT", "DB_POOL_SIZE"}

    # Rejects: today's first-error-wins behavior, where the port failure is raised
    # from resolve_inputs before pool size is validated.

    def test_bad_pool_size_alone_does_not_name_db_port(self):
        error = rejected(DEV | {"DB_POOL_SIZE": "0"})
        assert failing_names(error) == {"DB_POOL_SIZE"}
        assert "DB_PORT" not in str(error)

    # Rejects: an implementation that reports DB_PORT when only another variable
    # failed (a parts-validation error leaking into an unrelated failure).


PASSWORD = "SEKRET-pw/1"
PASSWORD_QUOTED = "SEKRET-pw%2F1"
WITH_PASSWORD = DEV | {"DB_PASSWORD": PASSWORD}


def reachable(root: object) -> Iterator[object]:
    """Every object reachable through containers and models, SecretStr opaque."""
    pending = [root]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if id(item) in seen or isinstance(item, SecretStr):
            continue
        seen.add(id(item))
        yield item
        if isinstance(item, Mapping):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            pending.extend(item)
        elif isinstance(item, BaseModel):
            pending.extend(vars(item).values())
            pending.append(item.model_extra)
        elif dataclasses.is_dataclass(item) and not isinstance(item, type):
            pending.extend(vars(item).values())


def plain_password_holders(root: object) -> list[object]:
    """Plain strings reachable from root that contain the password, quoted or not."""
    return [
        item
        for item in reachable(root)
        if isinstance(item, str) and (PASSWORD in item or PASSWORD_QUOTED in item)
    ]


def mutable_containers(root: object) -> list[object]:
    return [item for item in reachable(root) if isinstance(item, (dict, list, set))]


def same_object(settings: DatabaseSettings) -> DatabaseSettings:
    return settings


def shallow_copy(settings: DatabaseSettings) -> DatabaseSettings:
    return settings.model_copy()


def deep_copy(settings: DatabaseSettings) -> DatabaseSettings:
    return copy.deepcopy(settings)


VIEWS: dict[str, Callable[[DatabaseSettings], DatabaseSettings]] = {
    "direct": same_object,
    "model_copy": shallow_copy,
    "deepcopy": deep_copy,
}
SCOPED_URLS = [
    pytest.param("dev", "DEV_DATABASE_URL", id="dev"),
    pytest.param("nonprod", "NONPROD_DATABASE_URL", id="nonprod"),
    pytest.param("prod", "PROD_DATABASE_URL", id="prod"),
]


class TestSettingsStateHoldsNoPlainSecret:
    """PH-12: the frozen settings object must not retain the DB_* password."""

    def test_leak_detector_sees_a_plain_password_in_a_nested_container(self):
        # Self-check so the XFAIL tests below cannot pass vacuously.
        nested = {"outer": [("x", {"inner": f"u:{PASSWORD}@h"})]}
        assert plain_password_holders(nested) == [f"u:{PASSWORD}@h"]
        assert plain_password_holders({"p": SecretStr(PASSWORD)}) == []

    # Rejects: a walker that skips containers or SecretStr-blind string matching,
    # which would let the XFAIL tests below pass on any implementation.

    @pytest.mark.parametrize("view", VIEWS, ids=list(VIEWS))
    def test_dev_assembly_leaves_no_plain_password_in_state(self, view):
        settings = VIEWS[view](load_database_settings(WITH_PASSWORD))
        assert plain_password_holders(vars(settings)) == []
        assert settings.database_url.get_secret_value().startswith("postgresql://u:")

    # Rejects: the password kept as a plain str in part_inputs (today), moved into
    # a differently named plain-str field, kept in a dict with wrapped values, or
    # a repr-only fix. The last assertion proves the URL still carries the secret
    # (an implementation that simply drops the password fails it).

    @pytest.mark.parametrize(("environment", "scoped"), SCOPED_URLS)
    def test_scoped_url_leaves_no_unused_password_in_state(self, environment, scoped):
        values = WITH_PASSWORD | {
            "ENV": environment,
            scoped: "postgresql://scoped.test/s",
        }
        settings = load_database_settings(values)
        assert plain_password_holders(vars(settings)) == []
        assert settings.database_url.get_secret_value() == "postgresql://scoped.test/s"

    # Rejects: retaining the unused DB_PASSWORD when a scoped URL wins.

    def test_generic_url_leaves_no_unused_password_in_state(self):
        values = WITH_PASSWORD | {"DATABASE_URL": "postgresql://generic.test/g"}
        settings = load_database_settings(values)
        assert plain_password_holders(vars(settings)) == []
        assert settings.database_url.get_secret_value() == "postgresql://generic.test/g"

    # Rejects: retaining the unused DB_PASSWORD when DATABASE_URL is given.

    @pytest.mark.parametrize(
        "values",
        [
            pytest.param(WITH_PASSWORD, id="dev-assembled"),
            pytest.param(
                WITH_PASSWORD | {"DATABASE_URL": "postgresql://generic.test/g"},
                id="generic-url",
            ),
        ],
    )
    def test_state_has_no_mutable_container(self, values):
        settings = load_database_settings(values)
        assert mutable_containers(settings) == []

    # Rejects: a frozen model whose part_inputs (or any replacement) is still a
    # mutable dict/list/set, so the "frozen" settings can be changed in place.


class TestSettingsIdentity:
    """Hash and equality of frozen settings; hashing worked before the typed parts."""

    @pytest.mark.parametrize(
        "values",
        [
            pytest.param(WITH_PASSWORD, id="dev-assembled"),
            pytest.param({"ENV": "prod", "DATABASE_URL": "postgresql://h/d"}, id="url"),
        ],
    )
    def test_identical_mappings_give_equal_hashes(self, values):
        first = load_database_settings(dict(values))
        second = load_database_settings(dict(values))
        assert isinstance(hash(first), int)
        assert hash(first) == hash(second)

    # Rejects: a dict-bearing model (TypeError today), or a hash that depends on
    # object identity so two equal settings hash differently.

    @pytest.mark.parametrize(
        "values",
        [
            pytest.param(WITH_PASSWORD, id="dev-assembled"),
            pytest.param({"ENV": "prod", "DATABASE_URL": "postgresql://h/d"}, id="url"),
        ],
    )
    def test_identical_mappings_are_equal(self, values):
        assert load_database_settings(dict(values)) == load_database_settings(
            dict(values)
        )

    # Rejects: identity-based equality after a fix that swaps the dict for an
    # opaque object.

    def test_different_passwords_are_unequal(self):
        first = load_database_settings(DEV | {"DB_PASSWORD": "one"})
        second = load_database_settings(DEV | {"DB_PASSWORD": "two"})
        assert first != second

    # Rejects: a fix that hides the secret by excluding the URL (or password) from
    # equality, so settings that connect differently compare equal.


class TestMalformedUrlNamesAnEnvironmentVariable:
    """PH-13: the failing name is an environment variable, not a Python attribute."""

    @pytest.mark.parametrize(("environment", "scoped"), SCOPED_URLS)
    def test_malformed_scoped_url_names_a_variable(self, environment, scoped):
        error = rejected({"ENV": environment, scoped: "notaurl"})
        assert error.field in {"DATABASE_URL", scoped}
        assert error.field in str(error)
        assert "database_url " not in str(error)

    # Rejects: the attribute name "database_url" leaking (today), or a fix naming
    # another environment's scoped variable.

    def test_malformed_assembled_url_names_a_variable(self):
        error = rejected(DEV | {"DB_HOST": "a b:c"})
        assert error.field == error.field.upper()
        assert error.field in str(error)
        assert "database_url " not in str(error)

    # Rejects: an assembled-URL failure still reported under the lowercase
    # attribute name.

    @pytest.mark.parametrize("environment", ["dev", "nonprod", "prod"])
    def test_malformed_generic_url_names_database_url(self, environment):
        error = rejected({"ENV": environment, "DATABASE_URL": "notaurl"})
        assert error.field == "DATABASE_URL"
        assert str(error).startswith("DATABASE_URL ")

    # Rejects: a fix that renames or drops the DATABASE_URL name for a directly
    # supplied malformed URL while repairing the scoped path.


class TestEnvironmentErrorNaming:
    """PH-14: pin today's ENV naming; other fields are deliberately not pinned."""

    @pytest.mark.parametrize(
        "values",
        [
            pytest.param({}, id="missing"),
            pytest.param({"ENV": "qa"}, id="invalid"),
        ],
    )
    def test_missing_or_invalid_env_names_env(self, values):
        error = rejected(values)
        assert error.field == "ENV"
        assert "ENV" in str(error)

    # Rejects: an ENV failure reported under "environment" (the attribute) or a
    # DB_*/URL variable.


def direct_settings(values: Mapping[str, object]) -> DatabaseSettings:
    """Validate a mapping that may hold non-str values, as a direct caller would.

    `load_database_settings` is typed for str values; this mirrors its error
    conversion for the by-name cases where a caller passes ints or SecretStr.
    """
    try:
        return DatabaseSettings.model_validate(values)
    except ValidationError as error:
        raise config.configuration_error(error) from None


def rejected_direct(values: Mapping[str, object]) -> ConfigurationError:
    with pytest.raises(ConfigurationError) as failure:
        direct_settings(values)
    return failure.value


def in_order(values: Mapping[str, str], keys: tuple[str, ...]) -> dict[str, str]:
    assert set(keys) == set(values), "the ordering must list exactly the given keys"
    return {key: values[key] for key in keys}


FULL_VALUES = DEV | {"DB_HOST": "db.internal", "DB_PORT": "6543", "DB_PASSWORD": "pw"}
KEY_ORDERINGS = [
    pytest.param(
        ("ENV", "DB_USER", "DB_NAME", "DB_HOST", "DB_PORT", "DB_PASSWORD"),
        ("DB_PASSWORD", "DB_PORT", "DB_HOST", "DB_NAME", "DB_USER", "ENV"),
        id="reversed",
    ),
    pytest.param(
        ("ENV", "DB_USER", "DB_NAME", "DB_HOST", "DB_PORT", "DB_PASSWORD"),
        ("DB_HOST", "DB_PASSWORD", "ENV", "DB_NAME", "DB_PORT", "DB_USER"),
        id="shuffled",
    ),
]


class TestSettingsIgnoreInputOrder:
    """PH-16: mapping key order is not part of the settings' identity."""

    @pytest.mark.xfail(
        strict=True,
        reason="awaiting implementation: part_inputs follows input key order",
    )
    @pytest.mark.parametrize(("first", "second"), KEY_ORDERINGS)
    def test_key_order_does_not_change_equality_or_hash_with_password(
        self, first, second
    ):
        one = load_database_settings(in_order(FULL_VALUES, first))
        two = load_database_settings(in_order(FULL_VALUES, second))
        assert one == two
        assert hash(one) == hash(two)

    # Rejects: sorting only the keys of a copy used for the URL while the stored
    # tuple still follows input order, or fixing __eq__ but not __hash__ (the
    # hash assertion), or comparing only the URL and ignoring the other fields.

    @pytest.mark.xfail(
        strict=True,
        reason="awaiting implementation: part_inputs follows input key order",
    )
    def test_key_order_does_not_change_equality_or_hash_without_password(self):
        without_password = {k: v for k, v in FULL_VALUES.items() if k != "DB_PASSWORD"}
        keys = tuple(without_password)
        one = load_database_settings(in_order(without_password, keys))
        two = load_database_settings(in_order(without_password, keys[::-1]))
        assert one == two
        assert hash(one) == hash(two)

    # Rejects: an order fix that only handles the SecretStr-wrapped password, so
    # the plain DB_* pairs still differ by position.

    def test_a_different_port_is_unequal(self):
        one = load_database_settings(FULL_VALUES)
        two = load_database_settings(FULL_VALUES | {"DB_PORT": "6544"})
        assert one != two

    # Rejects: an order-independence fix that discards the DB_* values from
    # identity altogether (for example comparing only ENV), which would make
    # settings that connect to different ports compare equal.


class TestNonStringPartsReachValidation:
    """PH-17: non-str DB_* values are validated, never silently dropped."""

    def test_string_port_lands_in_the_url(self):
        settings = direct_settings(DEV | {"DB_PORT": "6543"})
        assert settings.database_url.get_secret_value() == (
            "postgresql://u@localhost:6543/d"
        )

    # Rejects: nothing new today; characterizes the str form the int form must
    # match, so a regression there is not blamed on the non-str handling.

    @pytest.mark.xfail(
        strict=True,
        reason="awaiting implementation: resolve_inputs drops non-str DB_* values",
    )
    def test_int_port_lands_in_the_url(self):
        settings = direct_settings(DEV | {"DB_PORT": 6543})
        assert settings.database_url.get_secret_value() == (
            "postgresql://u@localhost:6543/d"
        )

    # Rejects: the filter that drops the int and falls back to port 5432, or an
    # implementation that keeps the int but formats it into a different port.

    @pytest.mark.xfail(
        strict=True,
        reason="awaiting implementation: resolve_inputs drops non-str DB_* values",
    )
    def test_secret_password_lands_in_the_url(self):
        settings = direct_settings(DEV | {"DB_PASSWORD": SecretStr("zz")})
        assert settings.database_url.get_secret_value() == (
            "postgresql://u:zz@localhost:5432/d"
        )

    # Rejects: dropping the SecretStr (URL without credentials), or coercing it
    # with str() so the URL carries the masked text "**********".

    @pytest.mark.xfail(
        strict=True,
        reason="awaiting implementation: resolve_inputs drops non-str DB_* values",
    )
    def test_secret_password_is_not_held_as_a_plain_string(self):
        settings = direct_settings(DEV | {"DB_PASSWORD": SecretStr(PASSWORD)})
        assert settings.database_url.get_secret_value() == (
            f"postgresql://u:{PASSWORD_QUOTED}@localhost:5432/d"
        )
        assert plain_password_holders(vars(settings)) == []

    # Rejects: storing the unwrapped password as a plain str in the settings state
    # to make the URL work; the first assertion rules out simply dropping it.

    @pytest.mark.xfail(
        strict=True,
        reason="awaiting implementation: resolve_inputs drops non-str DB_* values",
    )
    def test_non_string_password_names_db_password(self):
        error = rejected_direct(DEV | {"DB_PASSWORD": 12345})
        assert error.field == "DB_PASSWORD"
        assert "DB_PASSWORD" in str(error)

    # Rejects: the silent drop (no error, URL without credentials), or coercing
    # 12345 to "12345" so a bad value silently becomes a password.

    @pytest.mark.xfail(
        strict=True,
        reason="awaiting implementation: resolve_inputs drops non-str DB_* values",
    )
    def test_non_string_user_names_db_user_without_claiming_it_is_missing(self):
        error = rejected_direct({"ENV": "dev", "DB_USER": 5, "DB_NAME": "d"})
        assert error.field == "DB_USER"
        assert "Field required" not in str(error)

    # Rejects: the drop that turns a supplied-but-wrong DB_USER into "Field
    # required", telling the operator the variable is unset.
