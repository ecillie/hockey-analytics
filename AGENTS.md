# Repository instructions

Python 3.12 (uv workspace: `backend/`, `ml/`), FastAPI, Alembic, PostgreSQL,
pytest, ruff, ty. Frontend lives in `frontend/`.

## Commands

Run from the repository root.

```bash
uv sync --locked --all-groups          # setup
uv run ruff check                      # lint
uv run ruff format --check             # format check
uv run ty check                        # type check
uv run python -m app.db.tooling.verify_python_rules   # structural rules (CI)
bash scripts/export-requirements.sh --check              # requirements match lock (CI)
bash scripts/verify-packages.sh                          # wheel contents (CI) (unverified: slow, CI only)
uv run python backend/export_openapi.py --check          # OpenAPI export is current (CI)
uv run python -m ml.evaluation.gate                      # ML metric gate (CI)
```

### Unit tests (no database)

```bash
env -u DATABASE_URL -u DEV_DATABASE_URL -u TEST_DATABASE_URL \
  ENV='' TRADEVALUE_ENV_FILE=/dev/null uv run python -m pytest --no-cov -m unit -q
```

Unit tests block sockets and never need PostgreSQL or live feeds. Scope a run
with a path, for example `uv run python -m pytest --no-cov -q tests/ml`.

### Integration tests (disposable PostgreSQL)

Integration tests truncate application tables. Use a newly created database
whose name starts with `tradevalue_test`; any other name fails setup. Never
point them at a development or hosted database.

```bash
docker run --detach --name tradevalue-test-db -p 127.0.0.1:55432:5432 \
  -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=tradevalue_test_local postgres:15-alpine   # (unverified: starts a container, not run here)
export TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:55432/tradevalue_test_local
export DATABASE_URL="$TEST_DATABASE_URL"
export DEV_DATABASE_URL="$TEST_DATABASE_URL"
export ENV=dev
export TRADEVALUE_ENV_FILE=/dev/null
uv run python -m alembic -c backend/alembic.ini upgrade head   # (unverified: needs the database)
uv run python -m pytest --no-cov -m integration -q   # (unverified: needs the database)
docker rm -f tradevalue-test-db   # (unverified: removes the container)
```

### Full suite

`uv run python -m pytest -q` (unverified: needs the database) runs `tests/backend` and `tests/ml` with the coverage gate
(`--cov-fail-under=58.80`) and needs the database above to finish without skips.

### Frontend

Run from `frontend/`:

```bash
npm ci                   # install (unverified)
npm run lint
npm test
npm run test:coverage    # (unverified)
npm run build            # (unverified)
npm run api:contract     # (unverified) checks src/api/generated.ts against docs/openapi.json; CI runs it
```

## Dependencies and the API contract

After editing dependencies in a workspace `pyproject.toml`, run `uv lock`, then
`bash scripts/export-requirements.sh` (deployment requirements are generated;
never edit them) and `uv sync --locked --all-groups`.

After changing API schemas, run `uv run python backend/export_openapi.py` to
regenerate `docs/openapi.json`, then `npm run api:generate` in `frontend/`. CI
checks both.

## Boundaries

- Every command takes `--help`; `uv run python <script> --help` is the reference
  for script options. Exit codes: `0` success, `1` failure, `2` invalid arguments or
  configuration (roster commands and the full-ingestion run, `run_all`, also use `2` for an incomplete run), `255` for
  Alembic command errors (`1` with `--raiseerr`).
- Tests carry `unit` or `integration` markers (strict). A test using the
  disposable-database fixture without `integration` fails collection.
- Do not edit applied Alembic revisions. Follow `backend/src/app/db/README.md`.
  The rebaseline (#267), which replaced the original revisions with one baseline,
  was the single owner-approved exception; the rule itself stays. New seasons
  arrive by a yearly data revision.
- Test-support packages (`*/tests/`) are excluded from built wheels.
- The approved framework exceptions (Alembic `env.py` calling `main()`,
  native-fault test support, the initial migration repair) do not permit
  import-time bootstrap in ordinary libraries or additional logging owners.
- Validate at boundaries with pydantic (settings, payloads, feeds); inside the
  application use frozen dataclasses; `ty` covers static types.

## Verification

Before declaring work done run lint, format check, `ty check` and the unit
tests above. CI also runs the full suite against PostgreSQL.

## Feature branches and pull requests

- Every pull request from a feature branch must target `Dev`.
- Start feature branches from current `origin/Dev`. Include required preceding
  work through `Dev` before starting a dependent feature.
- Use `--base Dev` when creating a feature PR with `gh pr create`.
- PR titles, including titles containing `Hotfix`, do not change this rule.
- `Dev` promotes to the current `Release-x.y.z` or `Hotfix-x.y.z` branch using
  the configured release type or an explicit Dev workflow selection. Release
  and dedicated hotfix branches promote to `Prod` for manual
  approval. These promotion PRs are distinct from feature PRs.
- Follow this rule if older plans or historical verification records describe
  feature PRs targeting release branches.

See [CI and release promotion](docs/ci-promotion.md) for the complete workflow.
