# TradeValue database

PostgreSQL schema managed by Alembic. History is one baseline revision,
`20261220_0001` (`backend/migrations/versions/20261220_0001_baseline.py`),
generated from the SQLAlchemy models, which are the source of the schema. Changes
go in new revisions under `backend/migrations/versions`. The old `schema.sql`,
`schema.snapshot.json` and the `schema_snapshot` command were removed with the
rebaseline; the old schema SQL survives only as a test fixture in
`tests/backend/fixtures/legacy_schema/`. Player identity, statistics, and contracts stay
independent: join them by player and season, and never require a contract row
for statistics ingestion.

Setup, commands, and environment: see [AGENTS.md](../../AGENTS.md). Backend
behavior: [backend/README.md](../README.md). Deployment: [infra/README.md](../../infra/README.md).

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
uv run python backend/database/verify_migrations.py
uv run python -m alembic -c backend/alembic.ini upgrade head
uv run python -m alembic -c backend/alembic.ini downgrade -1
uv run python -m alembic -c backend/alembic.ini upgrade head
```

CI checks that an empty database upgrades to head, a second upgrade is a no-op,
history round-trips, and the migrated schema matches the models.

## Catalog diff and baseline stamp

`catalog_diff` builds a scratch database from the baseline revision and compares
it with a target: tables, columns, types, defaults, indexes, constraints (CHECK
definitions included), enum labels, and the `data_sources` and `seasons` rows.
It only reads the target.

```bash
uv run python backend/database/catalog_diff.py --target-url "$TARGET_URL" --scratch-url "$SCRATCH_URL"
```

`--scratch-url` is required and must be a separate disposable database whose
name starts with `tradevalue_test`; `--target-url` defaults to the standard
database settings. Exit `0` means no differences, `1` a difference (each is
printed), `2` invalid arguments.

`stamp_baseline` takes the same flags plus `--dry-run`. It runs the catalog diff
and, only when there is no difference, stamps the target to `20261220_0001`.
`--dry-run` diffs and reports what it would stamp without stamping. Exit `0`
means stamped (or a clean dry run), `1` a difference or refusal (including a
database that already has an `alembic_version` row), `2` invalid arguments.

## Owner runbook: stamping nonprod and prod

Run once per hosted database, after a backup, from the repository root (#268).
A database created from the old revisions has no matching revision row to
migrate from; it is stamped, not migrated.

```bash
uv run python backend/database/catalog_diff.py --target-url "$TARGET_URL" --scratch-url "$SCRATCH_URL"
uv run python backend/database/stamp_baseline.py --target-url "$TARGET_URL" --scratch-url "$SCRATCH_URL"
DATABASE_URL="$TARGET_URL" uv run python -m alembic -c backend/alembic.ini current
```

1. Diff. Do not continue while it reports a difference; reconcile the drift first.
2. Stamp (`--dry-run` first if you want to see the result).
3. `alembic current` must show `20261220_0001 (head)`.

The release workflow preflight refuses to migrate application tables that have no
Alembic revision.

## Roster status

`players.roster_status` is `ACTIVE`, `MINORS`, `LTIR`, or `UNKNOWN`. NHL matching
is by NHL player ID only; AHL matching uses a stored AHL ID, then a unique
normalized name plus exact DOB. LTIR is a manual `ltir_overrides` row and always
wins (null `end_date` is open-ended; close or delete it when it no longer applies).
Absence from a roster never makes a player `MINORS`. Incomplete feeds preserve
existing statuses that depend on the missing evidence and exit with code `2`.

From `backend/`:

```bash
uv run python -m app.ScriptingFiles.FullDataScript.populate_roster_status
```

`AHL_SEASON_ID` overrides the AHL feed's automatic season selection.
