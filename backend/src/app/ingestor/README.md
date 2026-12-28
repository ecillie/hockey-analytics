# ingestor

Everything that pulls data in. Excluded from the API wheel.

Status: `pipeline/` (shared modules, repository package, test support,
`contracts/` and `tracking/`), `sources/nhl` (`stats/`, `rosters/` and
`schedule/` subpackages, each with `client.py`, `parse.py`, `rules.py` and
`persist.py`), `sources/moneypuck` (`client.py`, `parse.py`, `rules.py` and
`persist.py`), `sources/capspace`, `sources/capwages`, `derived/`
(`roster_status`, `team_stints`), `ingestion.py` (the composition root),
`run_all.py` and `fetch_data.py` are here.

The two contract sources use the same file names. Contract code that both need
stays in `pipeline/contracts`.

- `sources/capspace`: `client.py` (run, preview, track and load), `rules.py`
  (current-season selection, profile failure ratio and constants) and
  `capspace.py` (the command entry point). `parse.py` and `persist.py` hold only
  a docstring, because that code is shared.
- `sources/capwages`: `client.py` (the service and the repository protocol),
  `parse.py` and `persist.py`. `rules.py` holds only a docstring, because the
  rules are shared.

The schema-native ingestion pipeline replaces the former ORM-based `save_*`
scripts, which depended on the removed `app.models` module. They were deleted
and survive only in git history. `run_all` does not call them.

## Running

Run from the repository root after `uv sync --locked --all-groups`, with
Alembic at head. Use `--help` on any module for its options.

```bash
uv run python -m app.ingestor.run_all
uv run python -m app.ingestor.derived.roster_status.populate_roster_status
uv run python -m app.ingestor.sources.capspace.capspace --help
```

`run_all` performs the full idempotent load and then refreshes roster status.
Its order is current CapSpace contracts, historical CapSpace gap filling, then
downstream schedule loading. `populate_roster_status` is the standalone roster
refresh. `app.ingestor.fetch_data` downloads the historical season CSVs from blob
storage for hosted ingestion (`--destination`).

MoneyPuck loads through the current season, which starts on July 1. To backfill,
pass the latest season to load as its start year:

```bash
uv run python -m app.ingestor.run_all --season 2025
```

`--season` accepts 2025 through the current season; any other value exits `2`.
It limits MoneyPuck only, and the other sources run as usual. A player with a
stored MoneyPuck row from a later season than the one loaded keeps the stored
name and position. Newer NHL data alone does not protect them.

For databases populated before season-ending team assignments were persisted,
preview and then apply the idempotent repair:

```bash
DATABASE_URL=postgresql://localhost/hockey_analytics_dev \
  uv run python backend/src/app/db/tooling/backfill_team_stints.py
DATABASE_URL=postgresql://localhost/hockey_analytics_dev \
  uv run python backend/src/app/db/tooling/backfill_team_stints.py --apply
```

Test support follows the same layers. `pipeline/tests` holds the generic fakes
and scenarios, `pipeline/contracts/tests` holds the contract fakes, fixtures and
strategies, `sources/capspace/tests` holds the CapSpace transport helper,
`sources/nhl/tests` and `sources/moneypuck/tests` hold the
per-source fakes, `sources/tests` holds the scenarios, identities and fixtures
that name a source, and `tests/` holds the `migrated_database` fixture for the
composition root.

Planned layout:

- `pipeline/`: shared steps (client, land raw, parse, rules, persist, record),
  including `contracts/` and `tracking/` (ingestion_runs bookkeeping).
- `sources/`: `nhl`, `nhl_edge`, `moneypuck`, `capspace`, `capwages`.
- `derived/`: data built from stored data, not fetched (`roster_status`,
  `team_stints`).
- `run_all.py`: the full-ingestion entrypoint.

Does not belong here: HTTP routes or read queries for the API.

Data flow: source -> `pipeline` (land raw, parse, rules, persist, record) ->
`db` -> PostgreSQL; `derived` reads stored data and writes back.

Rules the pipeline keeps:

- Services finish all quality checks before handing immutable snapshots to
  persistence. Each repository owns one stage transaction, and a failed batch
  rolls back that stage.
- Upserts keep records absent from a later snapshot; absence is not deletion,
  with one exception. Where a MoneyPuck run supplies a team row for a player,
  season and situation, stored MoneyPuck rows for that key that the run does not
  supply (another team, or a total) are removed, except for players with a
  skipped row; the count is recorded as `stale_rows_removed`.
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

`ingest_current_contracts` in `app/ingestor/sources/capspace/client.py`
refreshes contracts for every player with a roster stint in the current season,
for that season and the following eight. Players come from the roster, not from
stats, and every run re-requests each rostered player so signings and extensions
are picked up. It reuses the historical reconciliation path, so a re-run matches
existing contracts instead of duplicating them, and a different cap hit for an
existing season is recorded as a reconciliation conflict instead of overwriting
it.

The stage fails when more than 2% of requested CapSpace profiles fail. `run_all`
then keeps the stored current contracts if any exist, and fails otherwise.

capwages.com returns 403 to the ingestion client, so CapWages is no longer a
contract source. `ProfileHttpOptions.capwages_fallback` re-enables it as a
historical fallback; it is off by default.

## Historical contract gap filling

`run_historical_contracts` in `app/ingestor/sources/capspace/client.py` selects
NHL regular-season player-seasons with no `contract_seasons` coverage, resolves
the player's NHL external ID and queries CapSpace by it. With the CapWages
fallback enabled, a bounded CapWages profile is tried when CapSpace has no
covering contract; newer profiles must carry the same NHL ID, legacy profiles
must match the canonical name and slug. Each source keeps its own provenance.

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

Source failures keep the last-good database state. Use `load_coverage_report()`
(in `app/ingestor/pipeline/contracts/repository/__init__.py`) or the command's
metrics to measure remaining gaps, which can come from missing NHL IDs, profiles
absent from both sources, absent source seasons, or a reconciliation conflict.
Neither source claims complete historical coverage.
