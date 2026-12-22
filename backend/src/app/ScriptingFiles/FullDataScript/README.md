# FullDataScript ingestion

The schema-native ingestion pipeline replaces the former ORM-based `save_*`
scripts, which depended on the removed `app.models` module. They were deleted
and survive only in git history. `run_all` does not call them.

## Running

Run from the repository root after `uv sync --locked --all-groups`, with
Alembic at head. Use `--help` on any module for its options.

```bash
uv run python -m app.ScriptingFiles.FullDataScript.run_all
uv run python -m app.ScriptingFiles.FullDataScript.populate_roster_status
uv run python -m app.ingestor.sources.capspace.capspace --help
```

`run_all` performs the full idempotent load and then refreshes roster status.
Its order is current CapSpace contracts, historical CapSpace gap filling, then
downstream schedule loading. `populate_roster_status` is the standalone roster
refresh.

For databases populated before season-ending team assignments were persisted,
preview and then apply the idempotent repair:

```bash
DATABASE_URL=postgresql://localhost/hockey_analytics_dev \
  uv run python backend/database/backfill_team_stints.py
DATABASE_URL=postgresql://localhost/hockey_analytics_dev \
  uv run python backend/database/backfill_team_stints.py --apply
```

## Layout

`app/ingestor/ingestion.py` is the composition entrypoint. The shared pipeline
and the NHL and MoneyPuck sources live in `app/ingestor/`:

| Concern | Location |
| --- | --- |
| Frozen values, validation, quality policy, normalization | `app/ingestor/pipeline/` (`domain.py`, `schemas.py`, `policy.py`, `errors.py`, `util.py`) |
| Shared PostgreSQL helpers, retry sessions | `app/ingestor/pipeline/repository/` and `app/ingestor/pipeline/http.py` |
| Test fakes and fixtures | `app/ingestor/pipeline/tests/` (shared), `app/ingestor/pipeline/contracts/tests/` (shared contracts), `app/ingestor/sources/{nhl,moneypuck}/tests/` and `app/ingestor/sources/capspace/tests/` (per source), `app/ingestor/sources/tests/` (cross-source), `app/ingestor/tests/` (composition root) |
| NHL metadata, traditional statistics, roster identity linking | `app/ingestor/sources/nhl/` |
| Schedule pagination and game upserts | `app/ingestor/sources/nhl/schedule/` |
| MoneyPuck fetching, quality gates, advanced-stat persistence | `app/ingestor/sources/moneypuck/` |
| Shared contract modules, repository, services and HTTP fetchers (CapSpace and CapWages parts stay together until #278) | `app/ingestor/pipeline/contracts/` |
| CapSpace command and loader | `app/ingestor/sources/capspace/capspace.py` |
| CapWages active snapshot | `app/ingestor/sources/capwages/` |

Contract composition is in `app/ingestor/ingestion.py` and
`app/ingestor/sources/capspace/capspace.py`, backed by the
`app/ingestor/pipeline/contracts/` package and, for the active CapWages snapshot,
`app/ingestor/sources/capwages/`. Roster synchronization is in `roster_status/`. Run
records and advisory locks are in `app/ingestor/pipeline/tracking/`, which
holds `domain.py`, `errors.py`, `repository.py`, `services.py`, `util.py` and
`ingestion_tracking.py`. Other areas use
the same pattern where the files exist: frozen values in `domain.py`,
validation in `schemas.py` (a package in `pipeline/contracts/`), policy in `policy.py`,
orchestration in `services.py` (a package in `pipeline/contracts/`; absent from
`app/ingestor/pipeline/`), and persistence in a transaction-injected repository
(`repository.py` in `roster_status/`, a `repository/` package in `pipeline/contracts/`).
Test fakes and fixtures live in each package's `tests/`, with executable tests
under root `tests/backend/`; no live upstream calls are needed.

Rules the pipeline keeps:

- Services finish all quality checks before handing immutable snapshots to
  persistence. Each repository owns one stage transaction, and a failed batch
  rolls back that stage.
- Upserts keep records absent from a later snapshot; absence is never deletion.
  Existing external-ID links and season-ending team assignments are preserved.
- Importing or constructing an adapter reads no environment and makes no
  requests. The command boundary reads `AHL_FEED_KEY`, `AHL_SEASON_ID` and
  `TRADEVALUE_DATA_DIR`.
- Roster precedence is LTIR, NHL, then AHL. The roster command needs both feeds
  complete; any feed failure rolls back the status/mapping transaction and marks
  the separately committed ingestion run failed.
- Known AHL IDs take precedence over names; new mappings need an unambiguous
  normalized name and birth date.

## Current contracts

`ingest_current_contracts` in `app/ingestor/sources/capspace/capspace.py` refreshes contracts for every player
with a roster stint in the current season, for that season and the following
eight. Players come from the roster, not from stats, and every run re-requests
each rostered player so signings and extensions are picked up. It reuses the
historical reconciliation path, so a re-run matches existing contracts instead
of duplicating them, and a different cap hit for an existing season is recorded
as a reconciliation conflict instead of overwriting it.

The stage fails when more than 2% of requested CapSpace profiles fail. `run_all`
then keeps the stored current contracts if any exist, and fails otherwise.

capwages.com returns 403 to the ingestion client, so CapWages is no longer a
contract source. `ProfileHttpOptions.capwages_fallback` re-enables it as a
historical fallback; it is off by default.

## Historical contract gap filling

`app/ingestor/sources/capspace/capspace.py` selects NHL regular-season player-seasons with no
`contract_seasons` coverage, resolves the player's NHL external ID and queries
CapSpace by it. With the CapWages fallback enabled, a bounded CapWages profile
is tried when CapSpace has no covering contract; newer profiles must carry the
same NHL ID, legacy profiles must match the canonical name and slug. Each source
keeps its own provenance.

Run locally after applying migrations:

```bash
ENV=dev DATABASE_URL=postgresql://... \
  uv run python -m app.ingestor.sources.capspace.capspace --dry-run
ENV=dev DATABASE_URL=postgresql://... \
  uv run python -m app.ingestor.sources.capspace.capspace --apply --nhl-id 8467514 --force
```

The loader is advisory-lock protected, idempotent, and commits bounded batches
(`--batch-size`, 100 players by default). A failed later batch keeps earlier
committed batches and marks the run `failed`; `metadata.committed_summary` and
`metadata.failure_stage` (fetching, persistence or coverage) describe it.
Retrying selects the remaining gaps. A profile source ID already owned by
another player is a reconciliation conflict. Preview mode writes nothing,
including run tracking.

Source failures keep the last-good database state. Use `coverage_report()` or
the command's metrics to measure remaining gaps, which can come from missing NHL
IDs, profiles absent from both sources, absent source seasons, or a
reconciliation conflict. Neither source claims complete historical coverage.
