# TradeValue backend API

A read-only FastAPI service backed by PostgreSQL. It serves players, teams,
statistics, Hockey Value, contracts, cap estimates, search, and comparisons.
Endpoints and response shapes are in [API contract](#api-contract) below.

## Local development

Run from the repository root:

```bash
uv sync --locked --all-groups
cp backend/.env.example backend/.env
```

Edit `backend/.env` with your local database credentials, then run:

```bash
uv run python -m alembic -c backend/alembic.ini upgrade head
uv run uvicorn app.main:create_runtime_app --factory --reload
```

- API: `http://localhost:8000`
- Interactive docs: `http://localhost:8000/docs`
- Health: `curl http://localhost:8000/api/health`

Health checks database connectivity; an unavailable database returns HTTP 503
with `DATABASE_UNAVAILABLE`. The API never creates or migrates tables on startup.

## Configuration

Use `ENV=dev`, `nonprod`, or `prod`. Dev accepts local `DB_*` components or a
connection URL. Deployed environments use `DATABASE_URL` or the matching scoped
URL (`NONPROD_DATABASE_URL` or `PROD_DATABASE_URL`); scoped URLs take precedence.
See [database setup](src/app/db/README.md#environment).

Exported variables override dotenv values. Source installations default to
`backend/.env`; `TRADEVALUE_ENV_FILE` selects another file. Deployed applications
use exported settings and do not bundle dotenv files. Configuration loading does
not mutate the process environment or include database URLs in error messages.

Application logging is disabled in nonprod and prod. In Dev, `LOG_LEVEL`
defaults to `INFO` and `LOG_FORMAT` to `json`; use `DEBUG` for more detail (it never changes
environment, database, calculation, transaction or artifact selection) or
`text` for terminal output. Restart after changing Python settings. See
[Logging](#logging).

When `APPLICATIONINSIGHTS_CONNECTION_STRING` is set, the API also exports its
logs, request traces and exceptions to Application Insights, in every
environment. On Azure the Container App reads it from the environment's Key
Vault. Leave it unset locally and in tests; nothing is exported and startup is
unchanged.

## Frontend connection

Create `frontend/.env.local`:

```dotenv
VITE_API_BASE_URL=http://localhost:8000
VITE_USE_MOCK_API=false
```

Set backend `CORS_ORIGINS` to the exact browser origins, separated by commas.
Use a narrowly scoped `CORS_ORIGIN_REGEX` for preview URLs. Restart the frontend
dev server or rebuild a hosted frontend after changing its environment.

## API behavior

- A season becomes available on July 1 of its start year. The same cutoff
  controls the default season, `/api/seasons`, and season validation.
- Hockey Value uses canonical all-situations advanced stats and the
  position/season replacement level. Next-season projections stay `null`
  unless the stored prediction explicitly supplies `predicted_hockey_value`.
- Missing values stay `null` (zero means a measured zero). Money is integer
  cents; percentages are ratios.
- Each request owns and closes its session. The lifespan hook creates database
  resources and configures logging, then disposes the engine on shutdown.
- `create_app()` supports schema inspection and injected test resources without
  reading configuration or opening a database. Runtime serving uses
  `create_runtime_app()`.

## API contract

FastAPI's schema is authoritative. `backend/export_openapi.py` writes
`docs/openapi.json` (CI-generated; do not edit it), `openapi-typescript`
generates `frontend/src/api/generated.ts`, and the aliases in
`frontend/src/api/types.ts` derive from that. CI fails if either artifact is
stale or a frontend endpoint no longer matches FastAPI. Check locally with
`uv run python backend/export_openapi.py --check`.

Conventions:

- JSON fields are camelCase. Seasons are start years (`2025` is 2025-26), dates
  are ISO 8601, durations are seconds, ratios are `0.10 = 10%`, money is integer
  cents. Never serialize currency-formatted strings.
- Errors use `{"error": {"code": "PLAYER_NOT_FOUND", "message": "...",
  "details": {"field": ["reason"]}}}`; `details` is optional. Use 400 for invalid
  input, 404 for missing entities, and the envelope for every failure.
- `RosterStatus` is `ACTIVE | MINORS | LTIR | UNKNOWN`; `Position` is
  `C | LW | RW | D | G | F`.
- Pagination is `{page, pageSize, totalItems, totalPages}`, one-based, with
  `pageSize` capped at 100. Collection and ranking endpoints are bounded.
- Regular season means `game_type = 2`. Prefer `stat_scope = TOTAL` rows so
  traded players are not double-counted.
- Hockey Value is next-season `game_score_per_60_above_replacement x TOI hours`,
  calculated server-side with the model version returned. Team cap aggregation
  (buried-contract relief, accrued space, LTIR pools) is also server-side.
- Every response, including validation, missing-route, method, preflight and
  error responses, carries a generated `X-Request-ID` exposed through CORS.
  Caller-supplied IDs are ignored. CORS must allow the deployed frontend origin;
  there is no authentication. The ID correlates diagnostics and is never added
  to the response body; existing body and status contracts stay unchanged.
- Season validation applies the July 1 cutoff everywhere, including to seasons
  already in the database; a future season returns `400 INVALID_SEASON`.
- Filtering, whitelisted sorting, stable secondary ordering by player ID, and
  pagination happen in SQL/service code. Table-critical values (team, stats,
  value, cap hit, status) are joined inside `/api/players` and roster responses.
- Validate enums, IDs, page bounds, seasons, sort fields, comparison size
  (two to four players) and search length (minimum two characters).

Endpoints (all `GET`; P0 first):

| Path | Returns |
| --- | --- |
| `/api/health` | `{status: "ok"}`; 503 `DATABASE_UNAVAILABLE` without a database |
| `/api/seasons` | `currentSeason`, `availableSeasons[]` with nullable `salaryCapCents` |
| `/api/players` | paginated `PlayerSummary`; filters `season`, `team`, `position`, `rosterStatus`, `search`; `sort` (`name`, `team`, `gamesPlayed`, `goals`, `assists`, `points`, `gameScore`, `gameScorePer60`, `hockeyValue`, `capHitCents`), `order`, `page`, `pageSize` |
| `/api/players/{id}` | `PlayerIdentity`; 404 `PLAYER_NOT_FOUND` |
| `/api/players/{id}/stats?season=` | `traditional`, `advanced`, `goalie` groups, each nullable (a skater has no goalie group) |
| `/api/players/{id}/seasons` | career `SeasonHistoryRow[]` |
| `/api/teams`, `/api/teams/{id}` | `TeamSummary[]`; `Team` with `rosterCounts`; 404 `TEAM_NOT_FOUND` |
| `/api/teams/{id}/roster?season=&status=` | `TeamRosterResponse` |
| `/api/players/{id}/value?season=` | `HockeyValue` with `modelVersion` |
| `/api/players/{id}/value/history` | `HockeyValueHistoryPoint[]` |
| `/api/rankings/hockey-value` | `PlayerSummary[]` by value; `season`, `position`, `team`, `limit` (cap 100) |
| `/api/players/{id}/contract` | `Contract` or `null` (unknown player is 404) |
| `/api/teams/{id}/contracts?season=` | `TeamContractsResponse` |
| `/api/teams/{id}/cap?season=` | `TeamCap` with `calculationStatus: ESTIMATE or AUTHORITATIVE` |
| `/api/search?q=&types=&limit=` | `players[]` and `teams[]`; `limit` cap 20 |
| `/api/overview?season=` | league counts, average value, top-five lists |
| `/api/players/compare?ids=&season=` | `CompareResponse` rows of player, stats, value, contract |

## Logging

Python diagnostics go to stderr; requested CLI reports and offline migration SQL
keep their stdout contracts. Application log delivery is disabled for `nonprod`
and `prod`; Dev uses `LOG_LEVEL` and `LOG_FORMAT` (text uses the same escaped
fields with a terminal prefix). Commands configure logging only from `main()`;
the API lifespan hook configures hosted ASGI entrypoints. Imports and OpenAPI app
construction install no handlers, and the shared handler does not replace root
handlers.

Safe output: only allowlisted identifiers, aggregate numbers, route templates and
safe exception types/frames are serialized. Messages, arguments, exception
values, URLs, query strings, headers, bodies, absolute paths, locals, SQL
parameters and payloads are omitted. Records default to 8 KiB with bounded
strings, frames and exception chains. Formatting or delivery failures use a safe
fallback without raw error dumps.

Event owners (each event is emitted once, by its owner):

| Area | Events and owner | Severity |
| --- | --- | --- |
| API | `request.started/finished/failed/cancelled`: ASGI middleware, translating handler, host boundary | DEBUG; finished INFO (health probes and cancellation DEBUG); failed ERROR |
| API | `service.ready/stopped`, `service.startup_failed/shutdown_failed`: lifespan wrapper | INFO; CRITICAL / ERROR |
| Commands | `command.started/finished`: shared command boundary; `command.failed`: exception-to-exit translation, once; `command.cancelled`; `command.verification_failed` | INFO; ERROR; DEBUG; ERROR |
| Ingestion | `ingestion.started/finished/validated/roster_completed`: run tracker and orchestration | INFO |
| Ingestion | `ingestion.rows_read`, `page_read`, `profiles_fetched`, `feed_received`, `worker_*`, `request_started`, `retry_scheduled`, `fallback_started/finished`, `batch_started`: source, worker and HTTP boundaries | DEBUG |
| Ingestion | `ingestion.row_skipped` (NHL: a stats row whose own totals disagree; the run fails if every row, or over 1% with at least one allowed, in a season and game type is skipped. MoneyPuck: a rejected CSV row, see [MoneyPuck rows](#moneypuck-rows)), `ingestion.rows_skipped` (MoneyPuck: a file's total once it skips more than 20 rows), `request_recovered`, `fallback_summary`, `snapshot_retained`, `source_unavailable`, `fetch_failed` (NHL stats, rosters and schedule, and the CapWages index: only when fetching or reading a response fails and storing what was received then fails too; the first failure alone is reported by the command as usual) | WARNING |
| Ingestion | `ingestion.batch_committed`, `batch_previewed`: historical service | INFO |
| Transactions | `transaction.started`; `committed`/`rolled_back` (INFO, cancellation DEBUG); `rollback_failed` (WARNING): DB-API owner | DEBUG (started) |
| ML | `ml.dataset_ready`, `dataset_validated`, `training_*`, `split_evaluated`, `evaluation_finished`, `metadata_validated`, `metric_gate_passed`, `artifact_*`: orchestration and artifact adapter | INFO; `ml.split_ready` DEBUG |
| Migrations | `migration.mode_selected`, `step_rendered`, `step_pending`: Alembic orchestration and callback | DEBUG |

Logger names: the API uses a per-request generated `request_id`; commands use
their basename (`ml.` prefix for ML commands, `ingestion`, `roster_status`,
`historical_contracts`, `openapi`, `alembic`). Commands create an `invocation_id`
before acquiring external resources; ingestion adds source, stage and the durable
`run_id` through an immutable context, with no global request/job registry. Pure
ML transformations without an injected context stay silent. Alembic keeps SQL
stdout and exit behavior (255 for framework errors, 1 with `--raiseerr`).

Request summaries keep final status/outcome and monotonic duration, including
failure after streaming headers. Access summaries and exception diagnostics are
separate records; Uvicorn's extra access stream is disabled.

Application Insights: when `APPLICATIONINSIGHTS_CONNECTION_STRING` is set, the
API lifespan hook (and `run_all`, as service `tradevalue-ingestion`, flushing
before exit) exports the same allowlisted fields through the Azure Monitor
exporter. Application records become traces; records with exceptions become
exception items with safe frames only; each HTTP request becomes a request item
named by method and route template. Requests below `LOG_LEVEL` are not exported,
dependency records only at WARNING or above. There is no auto-instrumentation and
no offline retry storage.

Browser logging lives in the frontend: one bootstrap-owned logger, `VITE_LOG_LEVEL`
(default INFO), JSON console output, a 20-records-per-severity-per-60-seconds
rate limit, and the same allowlist. Builds with `VITE_APPINSIGHTS_CONNECTION_STRING`
also send records and route-pattern page views to Application Insights.

## Tests

Run from the repository root:

```bash
uv run pytest -q tests/backend tests/ml
```

Use only a disposable database named `tradevalue_test...`: integration fixtures
truncate tables. [AGENTS.md](../AGENTS.md) covers setup, unit-only runs, and
coverage.

CI verifies migration upgrade/no-op/downgrade cycles, schema catalogs, API smoke
checks, packages, and the 100% API/calendar coverage gate. Ingestion tests use
saved fixtures rather than live upstream services.

## Data collection

Run loaders separately from the API, after migrations. The
[ingestion guide](src/app/ingestor/README.md) documents the
full pipeline, roster refresh, historical contract recovery, and team-stint repair.
Command options and exit codes are in each script's `--help` and
[AGENTS.md](../AGENTS.md).

Stages track their state in `ingestion_runs` and use advisory locks to prevent
concurrent copies. Validation precedes writes; upserts retain rows absent from
later snapshots (the one exception is
[stale MoneyPuck rows](#stale-moneypuck-rows)). An incomplete roster feed rolls back its update. Historical
contract batches retain earlier commits if a later batch fails.

The default source checks expect MoneyPuck seasons 2008 through the target
season (the current one, or `run_all --season`), at least 30 NHL
teams, 500 active NHL players, 100 regular-season schedule games, and a 98%
CapSpace profile success rate for current contracts. Tests lower volume requirements for small fixtures.
Review local contract coverage and dry-run results before a production load.

### MoneyPuck rows

Each row of the CSV files (for skaters and for goalies, the historical file and
one live file per season after 2024) is validated on its own, before duplicates
are removed. A rejected row, including one with more values than the header, is
skipped and the rest of the file is written:

- `ingestion.row_skipped` names the file (such as `skater.current`), the line and
  the rejected fields, never the values. Each file logs its first 20; a file with
  more also logs `ingestion.rows_skipped` with its total.
- The run fails, writing nothing, when more than 1 percent of any one file's rows
  are skipped. Season coverage, minimum rows and the duplicate ratio are judged
  on the good rows.
- A succeeded run counts skipped rows with duplicates in `records_skipped`, and
  its metadata holds the first 20 reasons in `skip_reasons`.

A problem with a whole file still fails the run: no rows, a missing or duplicate
column, malformed quoting, or a name or value that spans lines.

### Stale MoneyPuck rows

When a run supplies a team row for a player, season and situation, stored
MoneyPuck regular-season rows for the same three that the run does not supply (a
former team, or a total) are deleted in the same transaction. Rows from other
sources are never removed. Nothing is removed for a player with a skipped row of
that kind (skater or goalie) in the run. If a skipped row has no readable player
id, including any row of the wrong width, nothing of that kind is removed. The
run metadata records the number deleted as `stale_rows_removed`.

`skip_reasons` and `stale_rows_removed` appear only when there is something to
report.

Historical CSVs live in `backend/data/`; `TRADEVALUE_DATA_DIR` overrides that
location. Protect hosted data with real PostgreSQL
backups and a tested restore: a backup counts only after it is restored into a
disposable database and validated.

If data from the retired ORM schema is translated into the current schema, run
the set-based repair afterward so comma-separated team values become normalized
season-ending assignments:

```bash
DATABASE_URL=postgresql://... \
  uv run python backend/src/app/db/tooling/backfill_team_stints.py --apply
```

In a season without a tagged stint, the repair tags a matching old
`player_team_stints` row. It never changes a tagged one.

## Container and deployment

From the repository root:

```bash
docker build -t tradevalue-api --file backend/docker/Dockerfile backend
docker run --rm -p 8000:8000 --env-file backend/.env tradevalue-api
```

The image runs as a non-root user and excludes ingestion code and local source
data. Its database must be reachable from inside the container. CI smoke-tests
health, seasons, and teams against a disposable PostgreSQL service.

Ingestion has its own image, `backend/docker/ingestion.Dockerfile`, with the ingestion
code and dependencies but no data. On Azure it downloads the season CSVs from
the blob container in `TRADEVALUE_DATA_BLOB_URL` before running `run_all`
(see the [infrastructure guide](../infra/README.md#ingestion-job)). Running
ingestion locally against `backend/data` is unchanged.

Keep every database URL out of the frontend.

Follow the [infrastructure guide](../infra/README.md) and
[release workflow](../docs/ci-promotion.md) for environment variables, migration
approval, and manual production promotion.
