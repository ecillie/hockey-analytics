# CI and Release Promotion

Code moves `feature branch -> Dev -> Release-x.y.z -> Prod`. Dev and Release
merge automatically once their required check passes. Prod is always merged by
a person.

| Workflow | Does | Required check |
| --- | --- | --- |
| `route-pr.yml` | Retargets every feature-branch PR to `Dev`, whatever its title or initial base. Only `Dev` and `Release-x.y.z` / `Hotfix-x.y.z` heads count as promotion branches. | none |
| `dev.yml` | Validates feature PRs and `Dev`. A push to `Dev` opens or updates a promotion PR into the highest `Release-x.y.z` or `Hotfix-x.y.z`. | `Dev required` |
| `release.yml` | Validates PRs into release and hotfix branches, checks the PR title matches the branch type and that the base is the latest of that type, then enables auto-merge. A push with commits ahead of `Prod` opens or updates a PR into `Prod`. | `Release required` |
| `prod.yml` | Validates promotion PRs into `Prod`. Never enables auto-merge. | `Prod required` |

All three validating workflows call `_reusable-ci.yml`.

## Branch rules

- Every feature branch starts from `origin/Dev` and opens its PR with
  `gh pr create --base Dev`. A `Hotfix` title does not change this, and the
  rule also covers documentation, cleanup and remediation branches.
- Create the next release as `Release-x.y.z` from `Prod` (plus any intended
  work still only on `Dev`). Versions sort numerically, so `Release-1.10.0`
  follows `Release-1.9.0`. Dev promotes to the highest one, so create a higher
  branch only when it should become the active destination.

## Dev promotion type

`Dev` promotes to `release` by default. Choose `hotfix` with the repository
variable or a one-time manual run:

```bash
gh variable set DEV_PROMOTION_TYPE --body hotfix   # persistent; set back to release afterwards
gh workflow run dev.yml --ref Dev -f release_type=hotfix   # this run only
```

- The run fails if no branch of the chosen type exists.
- Promotion titles are `Promote Dev to Release-x.y.z` and
  `Hotfix: Promote Dev to Hotfix-x.y.z`.
- An open Dev promotion PR is reused and retargeted, with auto-merge disabled
  until the new destination's checks pass. Several open ones fail the run. No PR
  is created when the destination already contains `Dev`.
- A retargeted promotion PR also gets its title and body updated.
- A hotfix promotion carries all pending `Dev` changes, not one commit. Confirm
  they all belong in the patch before choosing hotfix.

## Dedicated hotfix branches

For an urgent fix to production, branch `Hotfix-x.y.z` (next patch of the
production line) from `Prod`. Its push opens a `Hotfix-x.y.z -> Prod` PR for
manual merge. The fix must also land on `Dev` through a normal feature PR so
the next release keeps it.

## What CI runs

- Dev and release PRs pick jobs by changed path: `frontend/**`, `backend/**`,
  `ml/**`. Shared config, the OpenAPI contract and workflow changes run every
  affected job. A `backend/**` change also turns on the ML gate. Prod PRs and
  all branch pushes select every area. Pushes to `Dev` never reuse (the Dev
  workflow never acts on reuse), so their test jobs always run. Reuse applies
  only to Release, Hotfix and Prod runs (see below).
- The full suite runs on the push to `Dev`, which is the gate of record. Feature
  PRs into `Dev` run only impacted tests (`vitest --changed`, `pytest-testmon`
  with the baseline recorded after each Dev push) and skip the backend coverage
  gate. The ML gate still runs in full on those PRs, with its 70.00 coverage
  minimum, because the `ml-gate` job has no selective condition.
  The selection step in `_reusable-ci.yml` falls back to the full suite for
  workflow, `scripts/`, tooling and lock-file changes, conftest files, fixtures
  and migrations, non-Python, non-markdown files under `backend/`, `ml/` and
  `tests/`, and frontend files outside `frontend/src/` or in
  `frontend/src/test/`. Markdown-only changes under `backend/`, `ml/` and
  `tests/`, and non-test files under `frontend/src/`, stay on the selective
  run.
- The ML gate is the only gating job that runs `tests/ml`; it enforces a 70.00
  coverage minimum on the `ml` code. The post-merge `test-impact-baseline` job
  on a push to `Dev` also collects `tests/ml` (it runs
  `pytest --no-cov -q --testmon` with no path, and `pyproject.toml` `testpaths`
  lists `tests/backend` and `tests/ml`) but is not a gate (`continue-on-error`).
  The backend job measures backend and
  shared code only, against 58.80. In the backend job the unit tests run first
  with coverage, and the remaining tests (`-m "not unit"`) append to it.
- Frontend coverage must stay at 100% for statements, branches, functions and
  lines (thresholds in `frontend/vite.config.ts`). Reports are uploaded as the
  `frontend-coverage` artifact.
- The steps of each job are in `.github/workflows/_reusable-ci.yml`.

### Reusing a Dev result

Runs for `Release-x.y.z`, `Hotfix-x.y.z` and `Prod` (PRs and pushes) skip the
ML gate, backend and frontend jobs when a passing Dev run already covers the
same code.

- The key is the git tree hash, not the commit SHA, because promotion merges
  are merge commits with new SHAs but an identical tree.
- The `reuse` job (`scripts/find-reusable-ci.sh`) walks the `Dev` history for
  commits with the same tree, then reads the Actions runs of the `Dev` workflow
  (event `push`, branch `Dev`, completed, success) for each. Reuse applies only
  when a successful full Dev push run exists for that tree.
- Any doubt runs the full suite: no matching tree, a failed or missing run, or
  a lookup error. The job has a 10 minute timeout, is `continue-on-error` and
  defaults to no reuse. The Dev workflow never acts on reuse.
- On reuse the routing checks, the lookup and the required check
  (`Release required` or `Prod required`) still run.
- Known follow-up: no ruleset covers `Release-*.*.*` or `Hotfix-*.*.*`
  branches, so `Release required` is advisory there. Active rulesets exist for
  `Dev` (`Dev required`), for a branch named `NonProd` (`NonProd required`)
  and for the default branch `Prod` (`Prod required`).
- Not yet proven live: that the `reuse` job's `continue-on-error` lets
  dependent jobs run, that `github.workflow` in the reusable workflow is the
  caller's name, and that skipped heavy jobs leave the reusable result
  successful. The first runs are being watched.

## Baseline timings

Measured on 2026-12-19 and 2026-12-20 from `gh api
repos/{owner}/{repo}/actions/runs/<id>/jobs` (`completed_at` minus
`started_at`, in seconds). Skipped jobs are left out because their timestamps
are unreliable; a dash means the job was skipped in that run. Each run belongs
to the pull request named in the first column.

| Stage (run id, PR) | Select CI areas | ML gate | Backend tests | Test-impact baseline | Frontend |
| --- | --- | --- | --- | --- | --- |
| Dev PR, full (workflow files changed) (50551239523, #256) | 5 | 19 | 401 | - | 48 |
| Dev push, full (50553090972, #256 merge) | 5 | 18 | 404 | 254 | 26 |
| Release PR (50569982151, #260) | 6 | 15 | 431 | - | 48 |
| Release push (50570682245, #260 merge) | 6 | 21 | 501 | - | 50 |
| Prod PR (50539375828, #251) | 5 | 22 | 427 | - | 48 |
| Prod push (50540237703, #251 merge) | 6 | 22 | 514 | - | 31 |

The backend job dominates every run at 400 to 514 seconds, and before reuse the same full
backend suite ran again at Release and Prod. The #256 Dev PR run took 401
seconds because it changed workflow files, which forces a full run. Genuinely
selective Dev PRs are much faster: 98 and 107 seconds (Dev PRs #249 and #235)
against about 404 seconds for the full run.

The 20 slowest unit tests, from `pytest --no-cov -m unit -q --durations=20`
(1617 passed, 52 deselected, 249.86 seconds in total on a local machine). All
20 durations are setup time:

| Seconds | Test |
| --- | --- |
| 2.96 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_invalid_settings_fail_before_the_work_boundary[invalid-level-ml-training]` |
| 2.86 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_invalid_settings_fail_before_the_work_boundary[invalid-format-ml-training]` |
| 2.79 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[DEBUG-ml-evaluation-json]` |
| 2.69 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[CRITICAL-ml-evaluation-json]` |
| 2.69 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[DEBUG-ml-evaluation-text]` |
| 2.68 | `tests/backend/test_cli_contracts.py::TestCommandBoundaries::test_executable_guard_supports_help_without_configuration[training]` |
| 2.68 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[CRITICAL-ml-evaluation-text]` |
| 2.64 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[CRITICAL-ml-training-text]` |
| 2.63 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_invalid_settings_fail_before_the_work_boundary[invalid-format-ml-evaluation]` |
| 2.61 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[DEBUG-ml-training-json]` |
| 2.53 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[CRITICAL-ml-training-json]` |
| 2.51 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[DEBUG-ml-training-text]` |
| 2.48 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[INFO-ml-training-json]` |
| 2.46 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[INFO-ml-evaluation-json]` |
| 2.45 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[INFO-ml-training-text]` |
| 2.41 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_invalid_settings_fail_before_the_work_boundary[invalid-level-ml-evaluation]` |
| 2.40 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[INFO-ml-evaluation-text]` |
| 2.32 | `tests/backend/test_cli_contracts.py::TestCommandBoundaries::test_executable_guard_supports_help_without_configuration[evaluation]` |
| 1.22 | `tests/backend/test_runtime_resources.py::TestImportIsolation::test_imports_and_schema_generation_have_no_environment_or_database_side_effects` |
| 1.13 | `tests/backend/test_command_logging.py::TestOperationalFailureLogging::test_boundary_owns_one_safe_error_with_stable_exit[CRITICAL-ml-caps-json]` |

Eighteen of the twenty come from `test_command_logging.py` and
`test_cli_contracts.py`, and most of those parametrize over the ML training
and evaluation commands, which suggests the cost is a subprocess or heavy
import per case.

Confirmed speed target: a promotion to Release or Prod that reuses a passing
Dev result finishes its CI jobs in under 60 seconds (the full Release and Prod
backend runs of 427 to 514 seconds are skipped), and the Dev push full run
brings the backend job from about 404 seconds to 300 seconds or less.

## Repository settings

- **Settings -> General -> Pull Requests:** enable **Allow merge commits** and
  **Allow auto-merge**. Auto-merge applies to Dev and release branches only.
- **GitHub App:** the router and promotion jobs mint a short-lived token with
  `actions/create-github-app-token` instead of `GITHUB_TOKEN`, so the PRs they
  create or edit trigger the next workflow. It needs the repository variable
  `HOCKEY_ANALYTICS_APP_CLIENT_ID` and secret `HOCKEY_ANALYTICS_APP_PRIVATE_KEY`,
  with **Contents** and **Pull requests** read/write (plus **Workflows**
  read/write if promotions must merge changes under `.github/workflows/`). The
  router uses `pull_request`, never executes PR code, and cannot retarget fork
  PRs because forks do not receive the secret. Keep the default workflow
  permission at read-only.
- **Rulesets** (Settings -> Rules -> Rulesets): one active ruleset per
  destination, because each has a different required check. Common settings:
  empty bypass list, restrict deletions, require a PR with 0 approvals, require
  status checks, do not require up-to-date branches, block force pushes, do not
  restrict updates.

| Ruleset target | Required check |
| --- | --- |
| `Dev` | `Dev required` |
| `Release-*.*.*` and `Hotfix-*.*.*` | `Release required` |
| `Prod` | `Prod required` |

Rulesets use globs, so `release.yml` also checks the exact branch format. Up-to-date
mode stays off because a downstream merge adds a merge commit the upstream
branch lacks.

`release.yml` enables auto-merge once `Release required` passes; the PR then
waits on every other check the release branch requires.

If a required job fails, the PR stays open: rerun the job or push a fix.

Test the automation locally (fake GitHub CLI, no real PRs touched; also run in
reusable CI):

```bash
bash scripts/test-pr-routing.sh
bash scripts/test-dev-promotion.sh
```

## Database migrations

Migrations are separate from deploys and the branch cascade. They run through
the manually dispatched `Database migration` workflow, which uses the GitHub
Environments `nonprod` and `prod` (required reviewers on `prod`), each holding
a `DATABASE_URL` secret copied from that environment's Key Vault
(`database-url`, which already sets `sslmode=require`).

Set the nonprod secret from its vault (the prod command is in
[infra/README.md](../infra/README.md)):

```bash
az keyvault secret show --vault-name hockey-analytics-np-kv --name database-url --query value -o tsv | gh secret set DATABASE_URL --env nonprod
```

Before releasing schema-dependent code, run the workflow against `nonprod` on
the current `Release-x.y.z` (or `Hotfix-x.y.z`) branch, validate the app, then
run it against `prod`. The steps it runs are in
`.github/workflows/database-migrate.yml`. Environment and firewall setup are in
[infra/README.md](../infra/README.md).
