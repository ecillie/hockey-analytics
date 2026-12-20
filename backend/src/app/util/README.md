# util

Small shared helpers with no dependency on routes, queries or ingestion.

Status: target layout, not yet populated.

Planned modules: `config.py`, `environment.py`, `calendar.py`, `cli.py`,
`errors.py`, `cleanup.py`, `smoke.py`, plus `observability/` (logging, request
ids, telemetry) and `storage/` (read/write/exists seam: `base.py` and `local.py`
ship in the API wheel; `blob.py` is excluded).

Does not belong here: domain logic, queries, or anything that imports from
`routes`, `api`, `queries` or `ingestor`.

Data flow: used by every layer; depends on none of them.
