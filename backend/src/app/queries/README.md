# queries

Read queries: SQLAlchemy Core expressions built from the models in `app/db`.

Status: target layout, not yet populated. Planned subfolders: `players/`,
`teams/`, `contracts/`.

Belongs here: functions that take a connection and validated parameters and
return rows or value objects.

Does not belong here: HTTP concerns, response rendering, or writes from
ingestion.

Data flow: `routes` -> `queries` -> `db` models and connection -> PostgreSQL.
