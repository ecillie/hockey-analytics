# ML pipeline

Commands and environment: see [AGENTS.md](../AGENTS.md). Database schema:
[backend/src/app/db/tooling/README.md](../backend/src/app/db/tooling/README.md).

- `uv run python -m ml.pipelines.run_pipeline` loads each source once and prints
  dataset diagnostics. Pass `players=` and `salary_caps=` frames to
  `run_pipeline` to skip the database; SQL loaders accept a borrowed SQLAlchemy
  `connection` and close only what they own.
- Inputs use the player-season grain with the required columns and finite
  numeric values. Missing performance observations stay nullable for the
  imputation policy, and the default model, percentile, training eligibility,
  target joins, chronological splits, and seed are preserved.
- Feature building, replacement level, `train_model`, `evaluate_predictions`,
  and `evaluate_training_split` are pure computations that return new frames and
  perform no console output or artifact writes. Persist training explicitly with
  `paths=ArtifactPaths(model=..., metadata=...)`. `evaluate_model(paths, data=...,
  output=...)` loads the saved artifacts and, only when `output` is given, writes
  the predictions as CSV. Console diagnostics are separate. Feature lists are immutable tuples in `ml.configuration`; `FeatureOptions` and
  `ModelOptions` own the defaults.
- `save_model` and `load_model` validate metadata. Metadata JSON keeps lists and
  sorted, indented keys with a final newline.
- Raw evaluation predictions stay unclipped; `prediction_frame` clips negatives
  to zero for the public shape.
- Output paths resolve at invocation, honoring `TRADEVALUE_MODEL_DIR` and
  `TRADEVALUE_EVALUATION_DIR`; defaults are `ml/models/` and
  `ml/evaluation/outputs/`. Wheel installs resolve against the working directory,
  so set the overrides there. Tests never retrain or replace a published model.

Validate with `uv run pytest --no-cov -q tests/ml` and
`uv run python -m ml.evaluation.gate`.
