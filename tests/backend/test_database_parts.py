"""Typed development-URL inputs: DB_* parts, URL assembly and error naming.

Plain tests characterize behavior that holds today through `load_database_settings`.
Strict XFAIL tests await `DatabaseParts` / `assemble_database_url` (review F4, PH-9).
"""

import pytest
from pydantic import SecretStr, ValidationError

from app.util import config
from app.util.config import ConfigurationError
from app.util.environment import load_database_settings

pytestmark = pytest.mark.unit

awaiting_parts = pytest.mark.xfail(
    strict=True,
    reason="awaiting implementation: DatabaseParts is not in place yet",
)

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


@awaiting_parts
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


@awaiting_parts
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

    @pytest.mark.xfail(
        strict=True, reason="awaiting implementation: DatabaseParts is not in place yet"
    )
    def test_missing_user_and_name_are_both_named(self):
        error = rejected({"ENV": "dev"})
        assert failing_names(error) == {"DB_USER", "DB_NAME"}

    # Rejects: today's single "DATABASE_URL requires ..." failure, which names
    # neither variable as its own failing field.

    @pytest.mark.xfail(
        strict=True, reason="awaiting implementation: DatabaseParts is not in place yet"
    )
    def test_only_the_missing_part_is_named(self):
        error = rejected({"ENV": "dev", "DB_NAME": "d"})
        assert failing_names(error) == {"DB_USER"}
        assert "DB_NAME" not in str(error)

    # Rejects: a combined message that always lists both DB_USER and DB_NAME even
    # when only one is missing.

    @pytest.mark.xfail(
        strict=True, reason="awaiting implementation: DatabaseParts is not in place yet"
    )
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
