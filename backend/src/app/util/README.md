# util

Small shared helpers with no dependency on routes, queries or ingestion.

Status: holds the modules moved from the former shared package and top-level config module: `config.py`,
`environment.py`, `calendar.py`, `cli.py`, `errors.py`, `cleanup.py`,
`smoke.py` and `observability/` (logging, request ids, telemetry).

`storage/` (read/write/exists seam: `base.py` and `local.py` ship in the API
wheel; `blob.py` is excluded) is still to come.

Does not belong here: domain logic, queries, or anything that imports from
`routes`, `api`, `queries` or `ingestor`.

Data flow: used by every layer; depends on none of them.
