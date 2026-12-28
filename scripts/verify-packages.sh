#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
package_scratch=$(mktemp -d)
trap 'rm -rf "$package_scratch"' EXIT
uv build --package tradevalue-backend --out-dir "$package_scratch/wheels"
uv build --package tradevalue-ml --out-dir "$package_scratch/wheels"
unzip -Z1 "$package_scratch"/wheels/tradevalue_backend-*.whl > "$package_scratch/api-files"
unzip -Z1 "$package_scratch"/wheels/tradevalue_ml-*.whl > "$package_scratch/ml-files"
tar -tzf "$package_scratch"/wheels/tradevalue_backend-*.tar.gz >> "$package_scratch/api-files"
tar -tzf "$package_scratch"/wheels/tradevalue_ml-*.tar.gz >> "$package_scratch/ml-files"
if grep -E '(^|/)(tests|data|ml|ingestor)/|\.csv$|\.joblib$|\.pyc$|/\.env' "$package_scratch/api-files"; then exit 1; fi
if grep -E '(^|/)(tests|outputs)/|\.csv$|\.joblib$|\.pyc$|/\.env' "$package_scratch/ml-files"; then exit 1; fi
if grep -E 'app/db/(migrations|tooling)/' "$package_scratch/api-files"; then exit 1; fi
if grep -E 'app/util/storage/blob\.py$' "$package_scratch/api-files"; then exit 1; fi
# The list holds wheel and sdist paths, so each archive is checked on its own.
for module in base local; do
  grep -E "^app/util/storage/$module\.py$" "$package_scratch/api-files"
  grep -E "/src/app/util/storage/$module\.py$" "$package_scratch/api-files"
done
grep -E '^app/main.py$' "$package_scratch/api-files"
grep -E '^app/util/observability/(domain|formatting|policy|services|sinks|telemetry).py$' "$package_scratch/api-files"
grep -E '^ml/resources/skater_value_model_metadata.json$' "$package_scratch/ml-files"
uv venv --python 3.12 "$package_scratch/api-environment"
uv venv --python 3.12 "$package_scratch/ml-environment"
grep -v '^\.$' backend/requirements/requirements.txt > "$package_scratch/api-requirements.txt"
uv pip install --python "$package_scratch/api-environment/bin/python" -r "$package_scratch/api-requirements.txt" "$package_scratch"/wheels/tradevalue_backend-*.whl
uv pip install --python "$package_scratch/ml-environment/bin/python" -r ml/requirements.txt "$package_scratch"/wheels/*.whl
cd "$package_scratch"
env -u PYTHONPATH uv run --no-project --python "$package_scratch/api-environment/bin/python" python -c 'import importlib.util; from app.util.environment import load_logging_settings; from app.util.observability.formatting import SafeFormatter; assert load_logging_settings({}).level.name == "INFO"; assert importlib.util.find_spec("app.util.observability.tests") is None; print(SafeFormatter.__module__)'
env -u PYTHONPATH uv run --no-project --python "$package_scratch/api-environment/bin/python" python -c 'import importlib.util; import app.db.database, app.db.models as models; assert len(models.Base.metadata.tables) == 19; assert all(importlib.util.find_spec(name) is None for name in ("app.db.tooling", "app.db.migrations")); print(app.db.database.__name__, models.Base.__module__)'
env -u PYTHONPATH uv run --no-project --python "$package_scratch/ml-environment/bin/python" python -c 'from app.util.environment import load_logging_settings; from app.util.observability.sinks import build_diagnostic_handler; assert load_logging_settings({"LOG_LEVEL": "DEBUG"}).level.name == "DEBUG"; print(build_diagnostic_handler.__module__)'
env -u PYTHONPATH uv run --no-project --python "$package_scratch/api-environment/bin/python" python -c 'import importlib.util; import app.main, app.util.storage; assert importlib.util.find_spec("azure.storage") is None or importlib.util.find_spec("azure.storage.blob") is None; assert len(app.main.create_app().openapi()["paths"]) == 18; assert all(importlib.util.find_spec(name) is None for name in ("app.api.tests", "app.ingestor", "app.util.storage.blob", "pandas", "sklearn", "pytest", "hypothesis")); print(app.main.__file__)'
env -u PYTHONPATH uv run --no-project --python "$package_scratch/ml-environment/bin/python" python -c 'import importlib.util; import app.main, ml.features.build_features; from pathlib import Path; from ml.paths import artifact_directory; assert all(importlib.util.find_spec(name) is None for name in ("ml.tests", "pytest", "hypothesis")); assert artifact_directory(None, Path("models")) == Path.cwd().joinpath("ml", "models"); print(ml.features.build_features.__file__)'
uv run --no-project --python "$package_scratch/ml-environment/bin/python" python -m ml.evaluation.gate
