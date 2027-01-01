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

Every source stores its raw responses before saving from them, so set up raw
storage first. `run_all` and `capspace --apply` need it. `capspace --dry-run` and
`--coverage` do not.

1. Create a folder for the raw files. It must already exist when a run starts.

   ```bash
   mkdir -p "$HOME/tradevalue-storage"
   ```

2. Set `TRADEVALUE_STORAGE_ROOT` to the folder. Export it, or add it to
   `backend/.env` with the absolute path written out.

   ```bash
   export TRADEVALUE_STORAGE_ROOT="$HOME/tradevalue-storage"
   ```

The local backend is the default. The other storage variables are listed in
[`util/README.md`](../util/README.md).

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

Three writers tag `player_team_stints` rows with `source_id` and `is_derived`:

| Writer | `source_id` | `is_derived` |
| --- | --- | --- |
| NHL roster save | `nhl` | false |
| NHL stats save | `nhl` | false |
| Backfill | the source of the team: `nhl` statistics first, else `moneypuck` | true |

All three fill an empty tag on a matching stint. An NHL roster or stats save
also takes over a matching derived stint and stores it as `nhl`, not derived.
The backfill never changes a tagged stint. In a season without a tagged stint,
it tags a matching untagged stint, and adds its pick beside an untagged stint of
another team.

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

## Raw payloads and reloads

A run stores each response or file under `raw/<source>/<date>/<sha256>` in the
`ingestion-data` container, which is a folder under the storage root locally. It
records each one in `source_records`. CapSpace pages have their session token
blanked. NHL standings have the value of `standingsDateTimeUtc` blanked, because
it changes on each request. Everything else is stored as received.

A run still requests every page. It skips parsing and saving when the stored
pages repeat those of the same job's last successful run. MoneyPuck, NHL stats,
rosters and schedule compare the whole set. CapSpace compares one batch at a
time. It also processes the batch again when the last attempt of a CapSpace
request got no response, or when a player's latest recorded outcome differs from
the new one.

Some database changes also cause a reload:

| Pages | Reloaded after a change to |
| --- | --- |
| CapSpace (including CapWages fallback pages) | salary caps, team stints, teams |
| CapWages active pages (`ingest_capwages`, which no command runs) | salary caps, teams |

No database change reloads MoneyPuck, NHL stats, roster or schedule pages.

Force a reload when a skipped run would leave the database wrong:

```bash
uv run python -m app.ingestor.run_all --force
uv run python -m app.ingestor.sources.capspace.capspace --apply --force
```

- **A stored contract was edited by hand.** A forced CapSpace reload inserts
  missing rows and fills blank values. It does not overwrite a stored value.
- **A parser was fixed.** The pages are unchanged, so only a forced run parses
  them again.
- **A covered past season has a blank cap percentage.** Set the season's salary
  cap, then use the `capspace --apply --force` command. `run_all --force` does
  not select covered seasons.
- **A roster player's active flag or team assignment was changed elsewhere.** A
  skipped roster run does not re-apply them. A forced run sets the player active
  and adds a missing assignment. It does not remove an extra one.
- **A game was edited or deleted elsewhere.** A skipped schedule run does not
  restore it. A forced run restores a deleted game, and the state and scores of
  an edited one. It does not restore other edited fields, such as the date.

Correcting a salary cap does not replace a cap percentage that CapSpace already
stored, even with `--force`. The CapSpace stages and the CapWages fallback only
fill a blank one. The CapWages active job (`ingest_capwages`, which no command
runs) differs: it replaces the stored percentage on the seasons of the CapWages
contracts it saves, and keeps it only when the season has no salary cap. It does
not update contracts that CapSpace created.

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

New CapSpace profile records in `source_records` hold a status and the key of
the stored page instead of the payload. A record has no key when there was no
page to point to. Older rows keep their payloads.

The `source_outcomes` part of the coverage report counts each player once per
source, under the latest record. Its totals are lower than in earlier reports.

- A player who recovers after a failed run is reported as succeeded.
- A run records a player found through the CapWages fallback, which is off by
  default, only under CapWages. The player counts under both sources only when
  another run recorded a CapSpace outcome for them.
- A direct Python call, outside the commands, is not tracked and can leave an
  older outcome as the latest.

Source failures keep the last-good database state. Use `load_coverage_report()`
(in `app/ingestor/pipeline/contracts/repository/__init__.py`) or the command's
metrics to measure remaining gaps, which can come from missing NHL IDs, profiles
absent from both sources, absent source seasons, or a reconciliation conflict.
Neither source claims complete historical coverage.
