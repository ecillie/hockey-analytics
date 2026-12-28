# util

Small shared helpers with no dependency on routes, queries or ingestion.

Status: holds the modules moved from the former shared package and top-level config module: `config.py`,
`environment.py`, `calendar.py`, `cli.py`, `errors.py`, `cleanup.py`,
`smoke.py` and `observability/` (logging, request ids, telemetry).

`storage/` is the read/write/exists seam. `open_store(settings, container)` in
`__init__.py` yields an `ObjectStore` bound to one container. `base.py` holds that
contract and its errors; the key rules are documented on `ObjectStore`.
`local.py` keeps objects in files and `blob.py` in Azure Blob Storage. `write`
refuses an existing key unless `overwrite=True`.

The API wheel, sdist and image exclude `blob.py` and do not install
`azure-storage-blob`, so only the local backend works there. An ML install built
from wheels does not include `blob.py` either, because it gets `app` from the API
wheel.

`StorageSettings` (in `config.py`) reads:

| Variable | Meaning |
| --- | --- |
| `TRADEVALUE_STORAGE_BACKEND` | `local` (default) or `blob` |
| `TRADEVALUE_STORAGE_ROOT` | Local backend root, required for `local`. It must already exist; each container is a directory under it. |
| `TRADEVALUE_STORAGE_ACCOUNT_URL` | `https` account URL for `blob`, used with the Azure identity |
| `TRADEVALUE_STORAGE_CONNECTION_STRING` | Alternative to the account URL; `blob` needs exactly one of the two |
| `TRADEVALUE_STORAGE_INGESTION_CONTAINER` | Defaults to `ingestion-data` |
| `TRADEVALUE_STORAGE_ML_CONTAINER` | Defaults to `ml-artifacts` |

Blob containers must already exist.

Does not belong here: domain logic, queries, or anything that imports from
`routes`, `api`, `queries` or `ingestor`.

Data flow: used by every layer; depends on none of them.
