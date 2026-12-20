# api

What the routes use: the pieces that shape a request and a response.

Today this folder holds the current API modules (`routes.py`, `schemas.py`,
`queries.py` and others). The target layout splits it into `params/` (query and
path parameter checks), `schemas/` (response models), `responses/` (JSON and CSV
rendering) and `errors/` (error to HTTP mapping); not yet populated.

Does not belong here: path operations (`routes`), database reads (`queries`),
or anything that pulls data in (`ingestor`).

Data flow: `routes` -> `api` -> `queries`; `api` shapes what goes in and out.
