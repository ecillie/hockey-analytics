# db

Engine, connection factories, models and database tooling.

Status: target layout, not yet populated. Today the engine lives in
`app/database.py` and Alembic lives under `backend/database` and
`backend/migrations`.

Planned layout:

- `database.py`: engine and connection factories (ships in the API wheel).
- `models/`: SQLAlchemy models by domain (ships in the API wheel).
- `migrations/`: Alembic env and revisions (excluded from the API wheel).
- `tooling/`: preflight, smoke, verify, catalog diff, stamp (excluded).

Does not belong here: query logic for endpoints or ingestion steps.

Data flow: `queries` and `ingestor` open connections and use models from here
to reach PostgreSQL.
