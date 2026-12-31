# TradeValue database

PostgreSQL schema managed by Alembic. History is one baseline revision,
`20261220_0001` (`backend/src/app/db/migrations/versions/20261220_0001_baseline.py`),
generated from the SQLAlchemy models, which are the source of the schema. Changes
go in new revisions under `backend/src/app/db/migrations/versions`. The old `schema.sql`,
`schema.snapshot.json` and the `schema_snapshot` command were removed with the
rebaseline; the old schema SQL survives only as a test fixture in
`tests/backend/fixtures/legacy_schema/`. Player identity, statistics, and contracts stay
independent: join them by player and season, and never require a contract row
for statistics ingestion.

Setup, commands, and environment: see [AGENTS.md](../../../../AGENTS.md). Backend
behavior: [backend/README.md](../../../README.md). Deployment: [infra/README.md](../../../../infra/README.md).

## Layout

- `database.py`: engine and connection factories (ships in the API wheel).
- `models/`: SQLAlchemy models by domain; `app.db.models` exports `Base` and
  every model, and Alembic uses `Base.metadata` as `target_metadata` (ships in
  the API wheel).
- `migrations/`: Alembic env and revisions (excluded from the API wheel).
- `tooling/`: preflight, smoke, verify, catalog diff and repair scripts
  (excluded from the API wheel).

Endpoint and ingestion query logic does not belong here.

## Conventions

- Seasons use their starting year (`2025` means 2025-26).
- Money is integer cents; percentages are ratios (`0.10` is 10%).
- Game types: `1` preseason, `2` regular season, `3` playoffs.
- Source IDs go in `player_external_ids`; names are never an ingestion key.
- Raw payloads and hashes go in `source_records`.
- `created_at` and `updated_at` are UTC-aware; the application or migration
  updates `updated_at`.

## Environment

`ENV` is required (`dev`, `nonprod`, `prod`). Dev uses the local `DB_*` settings
or a URL. Nonprod and prod take `DATABASE_URL`, or the scoped
`NONPROD_DATABASE_URL` / `PROD_DATABASE_URL`, which win over the shared variable.
Copy `backend/.env.example` to `backend/.env`, then edit `backend/.env` with the
PostgreSQL credentials for the database you intend to populate. The application never creates or
migrates tables at startup.

## Migration rules

- History stays linear. Implement both directions and validate on a disposable
  PostgreSQL database.
- Never edit an applied revision; correct it with a new forward revision.
- Keep migrations backward-compatible with the deployed API (expand/contract for
  renames and removals).
- The rebaseline (#267) replaced the original revisions with the baseline and is
  the one owner-approved exception to the rule above. It does not permit editing
  any later applied revision. New seasons arrive through a yearly data revision.

Workflow from the repository root:

```bash
uv run python -m alembic -c backend/alembic.ini revision -m "describe the change"
uv run python backend/src/app/db/tooling/verify_migrations.py
uv run python -m alembic -c backend/alembic.ini upgrade head
uv run python -m alembic -c backend/alembic.ini downgrade -1
uv run python -m alembic -c backend/alembic.ini upgrade head
```

CI checks that an empty database upgrades to head, a second upgrade is a no-op,
history round-trips, and the migrated schema matches the models.

The release workflow preflight refuses to migrate application tables that have no
Alembic revision.

## Catalog diff

`catalog_diff` builds a scratch database at the latest revision (`head`) and
compares it with a target. It only reads the target; it drops and rebuilds the
`public` schema of the scratch database.

Compared, in the `public` schema (the `alembic_version` table is skipped):

- tables, columns (type, nullability, default, identity, generated)
- indexes, and constraints with their definitions (CHECK included)
- enum labels, views, functions, triggers
- sequences (type, start, increment, owning column)
- table and column comments
- the rows of `data_sources` (id, code, display name, base URL) and `seasons`
  (years, label, regular season dates, salary cap), not their timestamps

Not compared: extensions, grants and ownership, schemas other than `public`,
column order, sequence min/max/cache, row-level security policies, comments on
constraints and indexes, and `created_at` / `updated_at` of the seed rows. The
owner checks grants and extensions by hand.

```bash
uv run python backend/src/app/db/tooling/catalog_diff.py --target-url "$TARGET_URL" --scratch-url "$SCRATCH_URL"
```

Flags:

- `--target-url`: database to compare. Default: `DATABASE_URL`, or
  `TEST_DATABASE_URL` when that is unset.
- `--scratch-url` (required): database rebuilt at the latest revision. Its
  `public` schema is dropped, so its name must start with `tradevalue_test`.
- `--scratch-ok-to-drop`: allow a scratch database whose name does not start
  with `tradevalue_test`. Dangerous: the `public` schema of whatever database
  the scratch URL names is dropped. Never use it with a database you want to keep.

Exit codes:

- `0`: no difference.
- `1`: a difference (each is printed) or an unexpected failure.
- `2`: invalid arguments or configuration, including a scratch database that is,
  or cannot be proven not to be, the target.

## Roster status

`players.roster_status` is `ACTIVE`, `MINORS`, `LTIR`, or `UNKNOWN`. NHL matching
is by NHL player ID only; AHL matching uses a stored AHL ID, then a unique
normalized name plus exact DOB. LTIR is a manual `ltir_overrides` row and always
wins (null `end_date` is open-ended; close or delete it when it no longer applies).
Absence from a roster never makes a player `MINORS`. Incomplete feeds preserve
existing statuses that depend on the missing evidence and exit with code `2`.

From `backend/`:

```bash
uv run python -m app.ingestor.derived.roster_status.populate_roster_status
```

`AHL_SEASON_ID` overrides the AHL feed's automatic season selection.
