# db

Engine, connection factories, models and database tooling.

Status: `models/` is populated; the rest is target layout. Today the engine lives in
`app/database.py` and Alembic lives under `backend/database` and
`backend/migrations`.

Planned layout:

- `database.py`: engine and connection factories (ships in the API wheel).
- `models/`: SQLAlchemy models by domain: `base.py`, `teams.py`, `players.py`, `ingestion.py`, `contracts.py`, `ml.py`, `stats.py` (ships in the API wheel). `app.db.models` exports `Base` and every model; Alembic uses `Base.metadata` as `target_metadata`.
- `migrations/`: Alembic env and revisions (excluded from the API wheel).
- `tooling/`: preflight, smoke, verify, catalog diff, stamp (excluded).

Does not belong here: query logic for endpoints or ingestion steps.

Data flow: `queries` and `ingestor` open connections and use models from here
to reach PostgreSQL.
