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
  affected job. Prod PRs and all branch pushes run everything.
- Feature PRs into `Dev` run only impacted tests (`vitest --changed`,
  `pytest-testmon` with the baseline recorded after each Dev push) and skip the
  coverage gates. The selection step in `_reusable-ci.yml` falls back to the
  full suite for workflow, `scripts/`, tooling and lock-file changes,
  conftest files, fixtures and migrations, non-`.py` files under `backend/`,
  `ml/` and `tests/`, and frontend files outside `frontend/src/` or in
  `frontend/src/test/`. Non-test files under `frontend/src/` stay on the
  selective run. Promotion PRs and pushes always run the full suite and every
  gate.
- Frontend coverage must stay at 100% for statements, branches, functions and
  lines (thresholds in `frontend/vite.config.ts`). Reports are uploaded as the
  `frontend-coverage` artifact.
- The steps of each job are in `.github/workflows/_reusable-ci.yml`.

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
