"""Repository syntax checks reject forbidden forms without executing source."""

from pathlib import Path
import json
import subprocess

import pytest

from app.util.tests.python_rules import SyntaxCase
from backend.database.verify_python_rules import (
    Rule,
    SourceScopeError,
    find_source_paths,
    inspect_source,
    main,
)


class TestForbiddenSyntax:
    cases = (
        pytest.param(
            SyntaxCase(source="value = lambda: 1", rules=(Rule.LAMBDA,), lines=(1,)),
            id="lambda",
        ),
        pytest.param(
            SyntaxCase(
                source="class Value:\n    @staticmethod\n    def read(): pass",
                rules=(Rule.STATIC_METHOD,),
                lines=(3,),
            ),
            id="static-method",
        ),
        pytest.param(
            SyntaxCase(
                source="class Value:\n    @classmethod\n    def read(cls): pass",
                rules=(),
                lines=(),
            ),
            id="class-method-requires-review",
        ),
        pytest.param(
            SyntaxCase(
                source="while True:\n    pass", rules=(Rule.UNBOUNDED_LOOP,), lines=(1,)
            ),
            id="unbounded-loop",
        ),
        pytest.param(
            SyntaxCase(
                source="from __future__ import annotations",
                rules=(Rule.POSTPONED_ANNOTATIONS,),
                lines=(1,),
            ),
            id="postponed-annotations",
        ),
        pytest.param(
            SyntaxCase(
                source="from typing import Any as Value",
                rules=(Rule.ANY_IMPORT,),
                lines=(1,),
            ),
            id="aliased-any",
        ),
        pytest.param(
            SyntaxCase(
                source="from typing_extensions import ClassVar",
                rules=(),
                lines=(),
            ),
            id="class-variable-context-requires-review",
        ),
        pytest.param(
            SyntaxCase(
                source="class _Value: pass", rules=(Rule.PRIVATE_CLASS,), lines=(1,)
            ),
            id="private-class",
        ),
        pytest.param(
            SyntaxCase(
                source="class Value:\n    def __post_init__(self): pass",
                rules=(Rule.POST_INIT,),
                lines=(2,),
            ),
            id="post-init",
        ),
        pytest.param(
            SyntaxCase(
                source='object.__setattr__(value, "field", 1)',
                rules=(Rule.FROZEN_MUTATION,),
                lines=(1,),
            ),
            id="frozen-mutation",
        ),
        pytest.param(
            SyntaxCase(source="match value:\n    case 1: pass", rules=(), lines=()),
            id="match-requires-review",
        ),
        pytest.param(
            SyntaxCase(source="del value", rules=(Rule.DELETE,), lines=(1,)),
            id="delete",
        ),
        pytest.param(
            SyntaxCase(
                source='text = "lambda: 1"\nwhile pending:\n    pending = False',
                rules=(),
                lines=(),
            ),
            id="source-strings-and-bounded-loop",
        ),
        pytest.param(
            SyntaxCase(
                source="class Value:\n    def read(self): return self.value",
                rules=(),
                lines=(),
            ),
            id="instance-method",
        ),
        pytest.param(
            SyntaxCase(
                source="from typing import Protocol\nclass Values(Protocol): pass",
                rules=(),
                lines=(),
            ),
            id="allowed-typing",
        ),
        pytest.param(
            SyntaxCase(
                source="class _Value:\n    read = lambda: 1",
                rules=(Rule.PRIVATE_CLASS, Rule.LAMBDA),
                lines=(1, 2),
            ),
            id="multiple-violations",
        ),
        pytest.param(
            SyntaxCase(
                source='raise RuntimeError("must not execute")', rules=(), lines=()
            ),
            id="no-source-execution",
        ),
        pytest.param(
            SyntaxCase(
                source='import os\nvalue = os.environ["A"]',
                rules=(Rule.ENVIRON_READ,),
                lines=(2,),
            ),
            id="environ",
        ),
        pytest.param(
            SyntaxCase(
                source='import os\nvalue = os.getenv("A")',
                rules=(Rule.ENVIRON_READ,),
                lines=(2,),
            ),
            id="getenv",
        ),
        pytest.param(
            SyntaxCase(
                source='import os\nvalue = os.environb[b"A"]',
                rules=(Rule.ENVIRON_READ,),
                lines=(2,),
            ),
            id="environb",
        ),
        pytest.param(
            SyntaxCase(
                source="from os import environ, getenv, environb",
                rules=(Rule.ENVIRON_READ,),
                lines=(1,),
            ),
            id="import-environment-names",
        ),
        pytest.param(
            SyntaxCase(
                source="import os\nvalue = os.path.join('a')",
                rules=(),
                lines=(),
            ),
            id="other-os-attributes",
        ),
    )

    @pytest.fixture(params=cases)
    def scenario(self, request):
        return request.param

    @pytest.fixture
    def path(self):
        return Path("example.py")

    def test_reports_syntax_and_source_location(self, scenario, path):
        violations = inspect_source(scenario.source, path)
        assert tuple(violation.rule for violation in violations) == scenario.rules
        assert tuple(violation.line for violation in violations) == scenario.lines
        assert all(violation.path == path for violation in violations)


class TestEnvironmentReadScope:
    source = 'import os\nvalue = os.environ["A"]\nother = os.getenv("B")'

    @pytest.mark.parametrize(
        "path",
        (
            Path("backend/src/app/util/environment.py"),
            Path("tests/backend/test_example.py"),
            Path("backend/src/app/util/tests/support.py"),
            Path("backend/src/app/util/observability/tests/support.py"),
            Path("ml/tests/test_example.py"),
        ),
    )
    def test_reader_and_tests_are_skipped(self, path):
        assert inspect_source(self.source, path) == ()

    def test_other_source_is_reported_with_lines(self):
        violations = inspect_source(self.source, Path("backend/src/app/zz.py"))
        assert tuple((v.rule, v.line) for v in violations) == (
            (Rule.ENVIRON_READ, 2),
            (Rule.ENVIRON_READ, 3),
        )

    def test_tests_path_still_gets_other_rules(self):
        violations = inspect_source("value = lambda: 1", Path("tests/x.py"))
        assert tuple(v.rule for v in violations) == (Rule.LAMBDA,)


class TestEnvironmentReadThroughAliases:
    reported_cases = (
        # Rejects an implementation that matches only the literal name "os".
        pytest.param(
            SyntaxCase(
                source='import os as o\nvalue = o.environ["A"]',
                rules=(Rule.ENVIRON_READ,),
                lines=(2,),
            ),
            id="short-alias-environ",
        ),
        pytest.param(
            SyntaxCase(
                source='import os as operating_system\nvalue = operating_system.getenv("B")',
                rules=(Rule.ENVIRON_READ,),
                lines=(2,),
            ),
            id="long-alias-getenv",
        ),
        # Rejects an implementation that handles only environ and getenv through aliases.
        pytest.param(
            SyntaxCase(
                source='import os as o\nvalue = o.environb[b"A"]',
                rules=(Rule.ENVIRON_READ,),
                lines=(2,),
            ),
            id="alias-environb",
        ),
        # Rejects an implementation that collects aliases from module-level imports only.
        pytest.param(
            SyntaxCase(
                source='def read():\n    import os as o\n    return o.environ["A"]',
                rules=(Rule.ENVIRON_READ,),
                lines=(3,),
            ),
            id="alias-imported-inside-function",
        ),
        # Rejects an implementation that remembers only the first or last alias.
        pytest.param(
            SyntaxCase(
                source=(
                    "import os as o\nimport os as p\n"
                    'first = o.environ["A"]\nsecond = p.getenv("B")'
                ),
                rules=(Rule.ENVIRON_READ, Rule.ENVIRON_READ),
                lines=(3, 4),
            ),
            id="two-aliases-in-one-file",
        ),
        # Characterization: the name form stays caught once aliases are supported.
        pytest.param(
            SyntaxCase(
                source="from os import environ as env",
                rules=(Rule.ENVIRON_READ,),
                lines=(1,),
            ),
            id="from-import-renamed-name",
        ),
    )
    ignored_cases = (
        # Rejects an implementation that flags any base name with attribute environ.
        pytest.param(
            SyntaxCase(
                source='o = something()\nvalue = o.environ["A"]', rules=(), lines=()
            ),
            id="unrelated-object-named-like-an-alias",
        ),
        # Rejects an implementation that flags aliases of any module, not os.
        pytest.param(
            SyntaxCase(
                source='import posix as o\nvalue = o.environ["A"]', rules=(), lines=()
            ),
            id="alias-of-another-module",
        ),
        # Rejects an implementation that flags every attribute read through an alias.
        pytest.param(
            SyntaxCase(
                source="import os as o\nvalue = o.path.join('a')", rules=(), lines=()
            ),
            id="alias-other-attributes",
        ),
        # Rejects an implementation that flags the alias import itself.
        pytest.param(
            SyntaxCase(source="import os as o", rules=(), lines=()),
            id="alias-import-without-environment-read",
        ),
    )

    @pytest.mark.parametrize("scenario", reported_cases)
    def test_environment_reads_are_reported_at_the_attribute_line(self, scenario):
        path = Path("backend/src/app/zz.py")
        violations = inspect_source(scenario.source, path)
        assert tuple(violation.rule for violation in violations) == scenario.rules
        assert tuple(violation.line for violation in violations) == scenario.lines

    @pytest.mark.parametrize("scenario", ignored_cases)
    def test_other_names_and_modules_are_not_reported(self, scenario):
        path = Path("backend/src/app/zz.py")
        assert inspect_source(scenario.source, path) == ()

    @pytest.mark.parametrize(
        "path",
        (
            Path("backend/src/app/util/environment.py"),
            Path("tests/backend/test_example.py"),
        ),
        ids=("environment-reader", "tests-path"),
    )
    def test_allowed_paths_stay_exempt_for_aliases(self, path):
        # Rejects an implementation that drops the path exemption for aliased reads.
        source = 'import os as o\nvalue = o.environ["A"]\nother = o.getenv("B")'
        assert inspect_source(source, path) == ()


PLAIN_OS_PENDING = pytest.mark.xfail(
    strict=True,
    reason="awaiting implementation: plain os name is no longer banned after alias tracking",
)


class TestPlainOsNameStaysBanned:
    reported_cases = (
        # Rejects an implementation that treats only imports named exactly "os"
        # as binding the name, so "import os.path" leaves "os" unbanned.
        pytest.param(
            SyntaxCase(
                source='import os.path\nvalue = os.environ["A"]',
                rules=(Rule.ENVIRON_READ,),
                lines=(2,),
            ),
            id="dotted-import-environ",
            marks=PLAIN_OS_PENDING,
        ),
        # Rejects the same defect for getenv, so a fix cannot cover environ alone.
        pytest.param(
            SyntaxCase(
                source='import os.path\nvalue = os.getenv("B")',
                rules=(Rule.ENVIRON_READ,),
                lines=(2,),
            ),
            id="dotted-import-getenv",
            marks=PLAIN_OS_PENDING,
        ),
        # Rejects an implementation that bans the name only when some import binds it.
        pytest.param(
            SyntaxCase(
                source='value = os.environ["A"]',
                rules=(Rule.ENVIRON_READ,),
                lines=(1,),
            ),
            id="no-import-environ",
            marks=PLAIN_OS_PENDING,
        ),
        # Rejects an implementation that bans environ and getenv but not environb
        # for the plain name.
        pytest.param(
            SyntaxCase(
                source='value = os.environb[b"A"]',
                rules=(Rule.ENVIRON_READ,),
                lines=(1,),
            ),
            id="no-import-environb",
            marks=PLAIN_OS_PENDING,
        ),
        # Rejects an implementation that replaces the literal name "os" with the
        # collected aliases instead of adding them to it.
        pytest.param(
            SyntaxCase(
                source='import os as o\nfirst = o.environ["A"]\nsecond = os.getenv("B")',
                rules=(Rule.ENVIRON_READ, Rule.ENVIRON_READ),
                lines=(2, 3),
            ),
            id="alias-and-plain-name-in-one-file",
            marks=PLAIN_OS_PENDING,
        ),
    )
    ignored_cases = (
        # Rejects an implementation that treats "import os.path as p" as binding os.
        pytest.param(
            SyntaxCase(
                source='import os.path as p\nvalue = p.environ["A"]',
                rules=(),
                lines=(),
            ),
            id="dotted-import-alias-is-not-os",
        ),
        # Rejects an implementation that flags every base name once any os alias
        # exists in the file.
        pytest.param(
            SyntaxCase(
                source='import os as p\no = something()\nvalue = o.environ["A"]',
                rules=(),
                lines=(),
            ),
            id="unrelated-name-beside-an-os-alias",
        ),
    )

    @pytest.mark.parametrize("scenario", reported_cases)
    def test_plain_os_name_reads_are_reported(self, scenario):
        path = Path("backend/src/app/zz.py")
        violations = inspect_source(scenario.source, path)
        assert tuple(violation.rule for violation in violations) == scenario.rules
        assert tuple(violation.line for violation in violations) == scenario.lines

    @pytest.mark.parametrize("scenario", ignored_cases)
    def test_names_that_do_not_bind_os_are_not_reported(self, scenario):
        path = Path("backend/src/app/zz.py")
        assert inspect_source(scenario.source, path) == ()

    @pytest.mark.parametrize(
        "path",
        (
            Path("backend/src/app/util/environment.py"),
            Path("tests/backend/test_example.py"),
        ),
        ids=("environment-reader", "tests-path"),
    )
    def test_allowed_paths_stay_exempt_for_the_plain_os_name(self, path):
        # Rejects an implementation that restores the plain-name ban without
        # keeping the path exemption.
        source = 'import os.path\nvalue = os.environ["A"]\nother = os.getenv("B")'
        assert inspect_source(source, path) == ()


@pytest.mark.usefixtures("isolate_command_logging")
class TestSourceScope:
    @pytest.fixture
    def root(self, tmp_path):
        for directory in (
            "backend/src",
            "backend/database",
            "backend/migrations",
            "ml/src",
            "tests",
            "backend/.venv",
        ):
            tmp_path.joinpath(directory).mkdir(parents=True)
        for name in (
            "backend/__init__.py",
            "backend/export_openapi.py",
            "backend/src/source.py",
            "backend/.venv/dependency.py",
        ):
            tmp_path.joinpath(name).write_text("", encoding="utf-8")
        return tmp_path

    @pytest.fixture
    def violating_root(self, root):
        root.joinpath("backend/src/source.py").write_text(
            "value = lambda: 1", encoding="utf-8"
        )
        return root

    @pytest.fixture
    def malformed_root(self, root):
        root.joinpath("backend/src/source.py").write_text("def (", encoding="utf-8")
        return root

    def test_scope_excludes_dependencies_and_retired_text(self, root):
        assert {str(path.relative_to(root)) for path in find_source_paths(root)} == {
            "backend/__init__.py",
            "backend/export_openapi.py",
            "backend/src/source.py",
        }

    def test_missing_roots_fail_instead_of_reporting_success(self, tmp_path):
        with pytest.raises(SourceScopeError) as raised:
            find_source_paths(tmp_path)
        assert raised.value.root == tmp_path
        assert "backend/src" in raised.value.missing

    def test_clean_source_returns_success(self, root, capsys):
        assert main(["--root", str(root)]) == 0
        assert "semantic rules require manual review" in capsys.readouterr().out

    def test_violations_report_relative_paths_and_fail(
        self, violating_root, caplog, capsys
    ):
        assert main(["--root", str(violating_root)]) == 1
        assert "backend/src/source.py:1: lambda" in caplog.text
        events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
        violation = events[1]
        assert violation["event"] == "command.verification_failed"
        assert violation["source_module"] == "backend.src.source"
        assert violation["line"] == 1
        assert violation["stage"] == "lambda"
        assert events[-1]["outcome"] == "failed"
        assert str(violating_root) not in json.dumps(events)

    def test_invalid_syntax_fails_closed(self, malformed_root, caplog):
        assert main(["--root", str(malformed_root)]) == 1
        assert "SyntaxError" in caplog.text


class TestRepositoryScope:
    @pytest.fixture
    def root(self):
        return Path(__file__).resolve().parents[2]

    @pytest.fixture
    def tracked_sources(self, root):
        result = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return frozenset(
            root.joinpath(name) for name in result.stdout.split("\0") if name != ""
        )

    def test_every_tracked_python_source_is_in_scope(self, root, tracked_sources):
        assert tracked_sources.issubset(find_source_paths(root))
