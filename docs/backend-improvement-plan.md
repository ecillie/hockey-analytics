# Backend improvement plan: structure, ETL, ML data

Parent issue: #255. Milestone: Release-1.0.4. Every step below is one issue and
one PR to `Dev`.

Model: `tbl-take-home-assessment`, which has a flat layout with one job per
folder, SQLAlchemy models as the schema source, one loader shape for every
source, and a README that documents the layout and the data flow.

Order: first the schema source (models and a new baseline), then pure moves,
then renames and query conversions, then ETL behavior, then NHL Edge and ML
data. Move PRs are `git mv` plus import fixes only. Behavior changes land on a
layout that is already settled.

## Target layout

```
backend/
  data/                       local working folder for reference CSVs (gitignored; blob is the record)
  docker/                     Dockerfile, ingestion.Dockerfile, dockerignore   (step 12)
  requirements/               requirements*.txt, generated, never edited      (step 12)
  README.md
  pyproject.toml
  alembic.ini
  export_openapi.py
  src/app/
    main.py                   app factory (routers, middleware, error handlers)
    routes/                   HTTP only: health, players, teams, contracts
    api/                      what the routes use
      params/                 query and path parameter checks
      schemas/                response models
      responses/              JSON and CSV rendering
      errors/                 error to HTTP mapping
    queries/                  read queries, Core expressions built from the models
      players/  teams/  contracts/
    ingestor/                 everything that pulls data in        (excluded from the API wheel)
      pipeline/               shared steps: client, land raw, parse, rules, persist, record
        contracts/            contract parsing and persistence shared by CapSpace and CapWages
        tracking/             ingestion_runs bookkeeping
      sources/
        nhl/                  schedule, standings, rosters, stats
        nhl_edge/             added after the Edge spike
        moneypuck/
        capspace/             client, parse, rules, persist; command in capspace.py
        capwages/             client, parse, rules, persist
      derived/                built from stored data, not fetched
        roster_status/
        team_stints/
      run_all.py              full-ingestion entrypoint
    db/
      database.py             engine and connection factories (ships in the API wheel)
      models/                 SQLAlchemy models by domain (ships in the API wheel)
      migrations/             Alembic env and revisions        (excluded from the API wheel)
      tooling/                preflight, smoke, verify, catalog diff, stamp   (excluded)
    util/
      config.py  environment.py  calendar.py  cli.py  errors.py  cleanup.py  smoke.py
      observability/          logging, request ids, telemetry
      storage/                read/write/exists seam: base.py, local.py ship; blob.py excluded from the API wheel
```

API wheel rule: excludes `app/ingestor/**`, `app/db/migrations/**`,
`app/db/tooling/**`, `app/util/storage/blob.py` and every `*/tests/**`.
`scripts/verify-packages.sh` asserts that `app.db.database` and `app.db.models`
import and that the excluded modules do not.

Logging: one observability owner, as now. Logger names follow the folders
(`app.api`, `app.ingestor`, `app.db`) so logs can be filtered by component. No
new handlers.

## Validation: pydantic at every boundary

Pydantic (already pinned at 2.13.4) validates everything that crosses a trust
boundary. Internal value objects stay frozen dataclasses, checked statically by
`ty`. Pydantic checks data at runtime and `ty` checks types statically; each
does a different job.

| Boundary | Pydantic model |
|---|---|
| Environment and settings | `pydantic-settings` models in `util/config.py`, one per component (database, API, ingestion, storage, jobs, ML). `util/environment.py` builds them explicitly (no import-time construction) and is the only code that reads `os.environ`. Invalid configuration exits `2`. |
| Source payloads | `parse.py` of every source (NHL, MoneyPuck API and historical CSVs, CapSpace, CapWages, NHL Edge) returns validated pydantic rows. No raw `dict` leaves `parse`. |
| API | Path and query parameters through FastAPI `Path`/`Query`, as today; responses through `api/schemas`. |
| Blob documents | Raw-landing records, ML snapshot manifests and model metadata are pydantic models, written with `model_dump_json` and read with `model_validate_json`. |

Already done: API schemas, NHL/MoneyPuck/roster/contract payload schemas,
observability records, `ml/schemas.py`. Gaps closed by this plan: settings and
scattered `os.environ` reads (step 6a), the historical CSV rows returned by
`read_csv` as plain dicts (persist-conversion steps), and the new blob documents.

## Schema source: SQLAlchemy models and a new baseline

Today `backend/database/schema.sql` (19 tables, one enum, seed rows for
`data_sources` and `seasons`) is the schema. Revision `20260910_0001` runs it and
checks its SHA256, and `20260920_0002` adds the `capspace` source.

Decided:

- Models live in `app/db/models/`, one module per domain (`base`, `players`,
  `teams`, `contracts`, `stats`, `ingestion`, `ml`). There is one `Base` with a
  naming convention.
- Models give every existing constraint and index its current name, so deployed
  databases match without DDL. The naming convention applies only to objects
  created later.
- A new baseline revision replaces `20260910_0001` and `20260920_0002`. It
  creates the schema from `op.create_table` (generated from the models, then
  reviewed) and seeds `data_sources` (`nhl`, `moneypuck`, `capwages`,
  `capspace`, `ahl`) and `seasons`. `schema.sql` is deleted.
- The runtime `ahl` insert in `roster_status/repository.py` is removed.
  `migration_smoke` expects five source codes and at least 22 seasons.
- New seasons arrive through a small data revision each summer that carries the
  announced cap.
- `schema_snapshot.py` and `schema.snapshot.json` are deleted. An integration
  test asserts that `compare_metadata(migrated DB, Base.metadata)` is empty.
  Model diffs in the PR are the reviewed schema artifact.

Deployed databases (nonprod, then prod) move to the baseline by stamping only:

1. A `db/tooling` CLI builds a scratch database from the new baseline and diffs
   `pg_catalog` against the target: tables, columns, types, defaults, indexes,
   constraints including CHECK definitions, enum labels, plus the `data_sources`
   and `seasons` rows.
2. Any diff refuses the stamp and prints the diff.
3. No diff runs `alembic stamp <baseline>`.
4. The owner runs it with their own credentials. Nothing is added to CI secrets.

In the same session the owner runs a read-only count of
`skater_advanced_season_stats` by season and source, and the row counts per
`data_source`, to settle whether prod Postgres holds the 2008 to 2024 MoneyPuck
history.

`AGENTS.md` and `backend/database/README.md` (later `app/db/README.md`) are
updated: the rule against editing applied revisions stays, and the rebaseline is
recorded as the one owner-approved exception.

## Move map

| From | To |
|---|---|
| `backend/legacy_loaders/` (8 legacy `*.py.txt` files) | deleted |
| `src/app/shared/*` | `src/app/util/` |
| `src/app/config.py` | `src/app/util/config.py` |
| `.../FullDataScript/source_ingestion/{http,policy,domain,errors,schemas,util,repository}` | `src/app/ingestor/pipeline/` |
| `.../source_ingestion/nhl/`, `.../source_ingestion/schedule/` | `src/app/ingestor/sources/nhl/` (schedule as a subpackage) |
| `.../source_ingestion/moneypuck/` | `src/app/ingestor/sources/moneypuck/` |
| `.../contracts/` (shared parts) | `src/app/ingestor/pipeline/contracts/` |
| `.../contracts/` CapSpace parts, `.../capspace.py` | `src/app/ingestor/sources/capspace/` (`client.py`, `parse.py`, `rules.py`, `persist.py`; the command stays in `capspace.py`) |
| `.../contracts/` CapWages parts, `active_*` | `src/app/ingestor/sources/capwages/` (`client.py`, `parse.py`, `rules.py`, `persist.py`) |
| `.../tracking/`, `.../ingestion_tracking.py` | `src/app/ingestor/pipeline/tracking/` |
| `.../roster_status/`, `.../populate_roster_status.py` | `src/app/ingestor/derived/roster_status/` |
| `.../team_stints/` | `src/app/ingestor/derived/team_stints/` |
| `.../run_all.py`, `.../ingestion.py`, `.../fetch_data.py` | `src/app/ingestor/` |
| `src/app/api/routes.py` | `src/app/routes/{health,players,teams,contracts}.py` |
| `src/app/api/{schemas,errors,policy,util}.py` | `src/app/api/{schemas,errors,params,responses}/` |
| `src/app/api/{domain,service}.py` | stay in `src/app/api/` |
| `src/app/api/{queries,repository}.py` | `src/app/queries/{players,teams,contracts}/` |
| `src/app/database.py` | `src/app/db/database.py` |
| `backend/migrations/` | `src/app/db/migrations/` |
| `backend/database/` | `src/app/db/tooling/` |
| `backend/Dockerfile`, `ingestion.Dockerfile`, dockerignore | `backend/docker/` |
| `backend/requirements*.txt` | `backend/requirements/` |

Colocated `tests/` packages move with their parent package.

### What each move must also update

- `backend/pyproject.toml` wheel and sdist `exclude` (today
  `src/app/ScriptingFiles/**`), `backend/.dockerignore`.
- `scripts/verify-packages.sh`: the wheel-content patterns and the
  import/non-import assertions (`app.shared.observability.*`,
  `app.shared.migrations.policy`, `app.ScriptingFiles`).
- `backend/ingestion.Dockerfile` commands (`app.ScriptingFiles.FullDataScript.*`),
  `backend/Dockerfile` (`COPY database`).
- `backend/database/verify_python_rules.py` `find_source_paths` (requires
  `backend/database` and `backend/migrations`) and its test fixture in
  `tests/backend/test_python_rules.py`.
- Root `pyproject.toml`: `--cov=` targets and `[tool.coverage.run] source`.
- `backend/alembic.ini` `script_location`, and `migrations/env.py`, which imports
  `backend.database.migrations.services`.
- Path-depth lookups: `shared/tests/migrations.py` and
  `shared/tests/entrypoints.py` (`Path(__file__).parents[5]`),
  `verify_migrations.py` (`parents[1]/alembic.ini`).
- `ml/` imports of `app.config` and `app.database`.
- Docs: `README.md`, `backend/README.md`, `backend/database/README.md`,
  `infra/README.md`, the FullDataScript README.
- Proof that nothing else changed: `uv run python backend/export_openapi.py --check`.

## Renames and query conversions (after the moves)

- Each source family (`nhl`, `moneypuck`, `capspace` + `capwages`) is reshaped
  from `domain/errors/policy/services/repository` into
  `client/parse/rules/persist` in its own PR, as a pure rename.
- Then a separate PR per area converts `text()` SQL to Core expressions built
  from the models: API read queries, persist for each source family, and the
  derived and tracking repositories. API golden responses must stay
  byte-identical. The ML feature queries are converted in the next release (see
  ML).

## Data layers

| Layer | Holds | Lives in | Written by |
|---|---|---|---|
| Raw | Payloads and files exactly as received | Blob `ingestion-data/raw/<source>/<date>/<hash>`, plus hash and URI in `source_records` | `ingestor/pipeline` (land raw) |
| Clean | Typed, deduplicated, source-tagged facts | Postgres | `ingestor/pipeline` |
| Derived | Computed from clean data: `players.roster_status`, backfilled stints | Postgres, tagged | `ingestor/derived/*` |
| ML | Training snapshots, models, evaluation; predictions | Blob `ml-artifacts`; `model_versions`, `predictions` | `ml/` |

The API reads Clean and Derived only. ML reads Clean, never reads Derived rows it
did not build, and never writes back into Clean.

- `source_records` gains `raw_uri`, and `payload` becomes nullable. New rows
  write only the URI. A later revision drops `payload` once nothing reads it.
- `player_team_stints` gains `source_id` (FK to `data_sources`) and
  `is_derived`. Existing rows start with a null `source_id`. After deploy, the
  backfill and the NHL roster job are rerun (both tag what they write), the
  remaining null rows are deleted, and a follow-up revision makes `source_id`
  NOT NULL.
- Storage: Azure blob for raw files, snapshots, models and evaluation outputs;
  Postgres for clean data, derived rows, contracts and predictions. No Snowflake.
  If SQL over files is ever needed, use DuckDB on parquet. Revisit at hundreds of
  GB.

## ETL

**Pipeline (per source):**
`fetch -> land raw -> parse -> rules -> persist -> derive -> record`.
Each source supplies `fetch` and `parse`; everything else is shared.

Rules every source follows:

- Raw lands first with a content hash. An unchanged hash skips parse and
  persist and counts as skipped.
- A bad row is rejected with a reason. It never rejects the whole file.
- Each batch is its own transaction.
- Source IDs go in `player_external_ids`. Names are never a key.
- Every run writes one `ingestion_runs` row with read, created, updated and
  skipped counts.

**Storage seam:** `app/util/storage` exposes `read`, `write` and `exists`, with
a local-folder backend and a blob backend chosen by one setting. Ingestion and ML
share it. CI tests the blob backend against an Azurite service container.

**MoneyPuck season:** derived from the run date with `util/calendar`, with a
`--season` flag for backfills. It replaces the hardcoded `2025` in
`moneypuck/rules.py`.

**Scheduling (Azure Container Apps, not GitHub Actions):**

| Job | Schedule (UTC) | Runs |
|---|---|---|
| Nightly stats | `0 13 * * *` | NHL, MoneyPuck current season, NHL Edge once added, then derive steps, then the freshness check |
| Contracts | `0 14 * * *` | CapSpace and CapWages. In season the job exits 0 unless it is Monday; Jul 1 to Sep 30 it runs daily. The gate is tested Python. |
| Backfill and history | manual | Existing manual job: historical MoneyPuck, contract gap filling |

- The scheduled jobs are new `azurerm_container_app_job` resources beside the
  existing manual one in `infra/modules/environment/compute.tf`.
- A day with no games or with unchanged hashes exits 0. Only a real failure
  exits nonzero.
- Freshness: the nightly job ends by checking the latest ingested game against
  `games` and `ingestion_runs`. Stale data in season (more than 24h behind) exits
  nonzero, so the existing `ingestion_failed` alert fires. A second alert fires
  when no execution has succeeded in 26 hours.

**History:** the job loads the 2008 to 2024 history only when asked. The
season range of each blob is documented in `backend/data/README.md`.

**NHL Edge:** a spike first, which records the endpoints, sample payloads, rate
limits and change risk of the unofficial `api-web.nhle.com/v1/edge/*` API. Then
the source: a `data_sources` row (new revision), `sources/nhl_edge/`, clean
tables, and a place in the nightly job. Edge ML features are out of scope for
#255.

## ML

**Release-1.0.4 builds no ML pipelines and trains no models.** It only sets up
the ground so ML data engineering and model building can start in the next
release. Existing ML code is touched only for mechanical import fixes from the
moves and for routing its environment reads through settings (6a).

Today training reads Postgres through `pd.read_sql`, models are written with
`joblib` to `ml/models/`, and they reach blob only through
`scripts/upload-blob-data.sh`. Nothing records what data a model saw.

### In Release-1.0.4: foundation (one issue)

- Lineage columns: `model_versions` gains nullable `training_snapshot_uri` and
  `training_snapshot_sha256` (schema only; nothing writes them yet).
- Dependencies: `pyarrow` and `azure-storage-blob` in `ml/pyproject.toml` only.
- Pydantic contracts for the snapshot manifest and the extended model metadata,
  with round-trip tests and no writer or reader.
- `ml/README.md`: the data contract below, the blob layout and the test levels.
- Housekeeping: delete `ml/src/ml/training/train_skater_value.py.bak`.
- The shared storage layer (`app/util/storage`) is built for ingestion and is
  ready for ML to use.

### Next release: data engineering and model building (new ML parent issue)

The design below is agreed. The closed issues #284, #296, #297 and #298 hold
its scope for re-filing.

- Convert the ML feature queries to Core.
- `build_snapshot`: reads features from Postgres and writes
  `ml-artifacts/snapshots/<model_type>/<snapshot_date>/<content_hash>.parquet`
  and a manifest. `--dry-run` writes to a local folder. A snapshot publishes only
  after the level 5 data checks pass, and never overwrites an older one.
- `train`: reads only a snapshot, downloaded once and cached locally, and
  records the snapshot URI and hash on the model version.
- `artifacts.py` publishes models and evaluation outputs to blob. The ML lines
  of `upload-blob-data.sh` are removed.
- The owner runs ML from the CLI at first. A scheduled ML job comes later.
- Edge features enter only through a named feature set and produce a new model
  version.

Test levels: 1 unit (pure feature math), 2 snapshot contract (same input gives
the same bytes and hash), 3 storage seam (local and Azurite), 4 database
integration (seeded disposable Postgres), 5 data checks inside every real build
(never in CI), 6 model gate (golden snapshot fixture plus the previous metrics).
Levels 1 to 4 and 6 run in CI.

## Open

- NHL Edge endpoints and rate limits (spike issue).
- Whether prod Postgres holds the MoneyPuck history (owner query, stamp session).
- Level 5 tolerances (row-count drift, null rates): set them in the next
  release, after the first real snapshot.

## Issue sequence

A. Groundwork: untrack CSVs and add this plan; delete `legacy_loaders` and add
the README skeletons; SQLAlchemy models; baseline revision with the stamp
tooling; owner stamp session.
B. Moves: `util`; settings on `pydantic-settings` (6a); ingestor (3 PRs); `api`/`routes`/`queries`; `db`;
`docker`/`requirements` (blocked by #261).
C. Renames (3 PRs) and Core conversions (5 PRs; the ML queries wait for the
next release).
D. ETL: storage seam; raw landing; stint tags; stint rebuild; MoneyPuck season;
nightly job; contracts job; history on request; drop `source_records.payload`.
E. Edge spike; Edge source; ML foundation (no pipelines or training).

Next release, under a new ML parent: ML query conversion, snapshots,
snapshot-based training and lineage, artifact publishing, and the model gate.

The sub-issues of #255 carry the details and the blocked-by links.
