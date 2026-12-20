# TradeValue database

PostgreSQL schema managed by Alembic. `schema.sql` is the frozen input to the
initial migration and must not be edited; changes go in new files under
`backend/migrations/versions`. Player identity, statistics, and contracts stay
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
- Review the `schema.snapshot.json` diff before committing. It is generated from
  PostgreSQL catalogs and replaces Alembic autogenerate drift checks.
- Owner-approved exception, 2026-11-01: revision `20260910_0001` may receive the
  reviewed Python-only fixes for import-pure path metadata, typed checksum
  validation and primary-preserving cursor cleanup. Its frozen schema SQL,
  checksum and revision identifiers must not change, and the permission covers no
  other applied revision.

Workflow from the repository root:

```bash
uv run python -m alembic -c backend/alembic.ini revision -m "describe the change"
uv run python backend/database/verify_migrations.py
uv run python -m alembic -c backend/alembic.ini upgrade head
uv run python backend/database/schema_snapshot.py --update
uv run python -m alembic -c backend/alembic.ini downgrade -1
uv run python -m alembic -c backend/alembic.ini upgrade head
uv run python backend/database/schema_snapshot.py
```

CI checks that an empty database upgrades to head, a second upgrade is a no-op,
history round-trips, and the catalog matches the snapshot.

## Adopting an existing database

A database created from the original `schema.sql` has no `alembic_version` row.
Back it up, confirm its catalog matches the baseline, then stamp:

```bash
DATABASE_URL="$AZURE_DATABASE_URL" uv run python backend/database/schema_snapshot.py
DATABASE_URL="$AZURE_DATABASE_URL" uv run python -m alembic -c backend/alembic.ini stamp 20260910_0001
DATABASE_URL="$AZURE_DATABASE_URL" uv run python -m alembic -c backend/alembic.ini current --check-heads
```

Do not stamp when the snapshot comparison fails; reconcile the drift first. The
release workflow preflight refuses to migrate application tables that have no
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
