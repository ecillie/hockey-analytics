# CI and Release Promotion

TradeValue uses four workflows:

- `Route pull request` sends every feature-branch PR to `Dev`, regardless of
  its title or initially selected base. Only `Dev` and versioned
  `Release-x.y.z` / `Hotfix-x.y.z` heads are treated as promotion branches.
  A feature PR titled `Hotfix: Fix cap calculation` still targets `Dev`.
  Existing release/hotfix promotion PRs into `Prod` retain that destination.
- `Dev` validates feature PRs and the integration branch. A successful push
  to `Dev`, including a merged feature PR, promotes to the highest branch of
  the configured type: `Release-x.y.z` or `Hotfix-x.y.z`. A manual workflow run
  can explicitly choose either type after the same CI checks pass.
- `Release` validates and auto-merges pull requests into `Release-x.y.z` and
  `Hotfix-x.y.z` branches. Its required check also verifies that the PR title
  matches the branch type and that the base is the latest branch of that type.
  After a successful push with commits ahead of `Prod`, it opens or updates a
  promotion PR into `Prod`.
- `Prod` validates promotion PRs. A person reviews and merges them manually
  after `Prod required` and any other branch requirements pass.

## Release and patch branches

Every PR from a feature branch must target `Dev`. Start feature branches from
current `origin/Dev` and create their PRs with `gh pr create --base Dev`.
Feature branches do not target release, hotfix, or production branches directly.
This rule also applies to documentation, cleanup, remediation, and urgent-fix
feature branches; titles never override it.

Create the next ordinary release branch as `Release-x.y.z`, such as
`Release-1.1.0`. Use the latest deployed release or `Prod` as its starting
point, and include any intended work still present only on `Dev`. The highest
versioned release branch receives promotion PRs from `Dev`, so create a higher
branch only when it should become the active promotion destination. Numeric
sorting means
`Release-1.10.0` follows `Release-1.9.0`.
Dev pushes target the highest branch of the configured type. An older Dev
promotion PR cannot pass the release check once a newer branch of that type
becomes active.

## Selecting normal or hotfix promotions

Automatic promotions after a successful Dev push use the repository Actions
variable `DEV_PROMOTION_TYPE`. Set it to `release` or `hotfix`; an unset variable
defaults to `release`. Configure it before merging a feature PR into `Dev`:

```bash
gh variable set DEV_PROMOTION_TYPE --body hotfix
```

For a one-time choice, open **Actions → Dev → Run workflow**, select branch
`Dev`, and choose `release` or `hotfix` from the `release_type` dropdown. The
equivalent CLI command is:

```bash
gh workflow run dev.yml --ref Dev -f release_type=hotfix
```

The workflow runs CI before promotion. Manual runs on another branch fail
promotion. The dropdown overrides the repository setting for that run only;
later automatic Dev pushes use `DEV_PROMOTION_TYPE` again. Restore normal
automatic releases after the hotfix cycle with:

```bash
gh variable set DEV_PROMOTION_TYPE --body release
```

The automation selects the highest existing numeric version of the chosen
branch type and fails if none exists. Normal titles are
`Promote Dev to Release-x.y.z`; hotfix titles are
`Hotfix: Promote Dev to Hotfix-x.y.z`. The router and release validation use
these matching titles for Dev promotions, while feature PRs always target Dev.

If one Dev promotion PR is already open, the workflow reuses it. Changing type
or selecting a newer version retargets that PR and updates its title and body.
Any enabled auto-merge is disabled before that change; the existing Release
workflow can enable it again only after the new destination's checks pass.
Multiple open Dev promotion PRs cause a failure requiring manual resolution.
No new PR is created when the chosen destination already contains Dev.

A hotfix promotion includes **all pending changes on Dev**, just like a normal
release promotion. It does not isolate the commits of a hotfix feature PR.
Confirm that all pending Dev changes belong in the patch before choosing hotfix.
The automation creates no release branches and never manually merges into Prod.

## Dedicated hotfix branches

For an urgent fix to the version already in production, branch from `Prod` as
`Hotfix-x.y.z`, where `x.y.z` is the next patch version of the production line.
For example, while `1.1.0` is the active release and `1.0.0` is in production,
name the dedicated patch branch `Hotfix-1.0.1`. Dedicated hotfix branches are
release-management branches; a feature branch for an urgent fix still opens
its PR into `Dev`. A `Hotfix` title does not route a feature PR to a hotfix
branch. The dedicated hotfix branch's push opens a
`Hotfix-1.0.1 → Prod` promotion PR for manual merge. Any feature work carrying
the fix forward must also target `Dev` so the normal release promotion retains it.

Create the hotfix branch from `Prod` only after this workflow has reached
`Prod`; otherwise a branch made from an older `Prod` commit will not contain
the `Release` workflow and cannot run its PR checks. The initial hotfix branch
push has no commits ahead of `Prod`, so it creates no promotion PR.

The Dev, Release, and Prod workflows call `_reusable-ci.yml`, so backend tests,
ML tests, frontend lint, frontend tests, and the frontend production build use
the same implementation.
On Dev and release pull requests, CI selects jobs by changed paths:
`frontend/**` runs the frontend job, `backend/**` runs the backend job, and
`ml/**` runs the ML job. Shared configuration, OpenAPI contract, and workflow
changes run every affected job. Prod pull requests and pushes to Dev, release,
hotfix, and Prod branches run all three jobs.

Feature pull requests into Dev run only the tests their changes affect inside
each selected job. The frontend job runs `vitest run --changed` against Dev.
The backend job uses `pytest-testmon` with a baseline that the
`Test-impact baseline` job records after every push to Dev. That job never
blocks promotion, and a missing baseline runs every test. Coverage thresholds
need the whole suite, so these runs skip the frontend coverage gate and the
backend service-layer coverage gate. Lint, type checks, migrations, container
smoke tests, the ML gate, and the frontend build still run in full.

A feature PR runs the full suite instead when it changes anything dependency
tracking cannot see: workflows, `scripts/`, Python or Node tooling and lock
files, Alembic migrations, `conftest.py` or `fixtures/` files, non-Python files
under `backend/`, `ml/`, or `tests/`, or frontend files outside `frontend/src/`
or inside `frontend/src/test/`. Promotion PRs and every push run the full suite
with all coverage gates, so nothing reaches a release branch or Prod unchecked.
Frontend promotion requires 100% statement, branch, function, and line coverage
for production runtime modules. CI publishes the HTML, JSON, LCOV, and Cobertura
reports in the `frontend-coverage` artifact for release review and auditability.
The backend job also verifies a linear Alembic history, upgrades an empty local
PostgreSQL service, compares its catalog with the committed schema snapshot,
tests a downgrade/re-upgrade cycle, runs API smoke checks, and uploads offline
SQL plus catalog diagnostics.
The Release workflow enables auto-merge only after its required check succeeds.
GitHub then waits on every other check required by the release branch. The Dev and Release push jobs create
promotion PRs; the Prod workflow never enables auto-merge.

## Frontend release gate

The frontend coverage thresholds live in `frontend/vite.config.ts` and must stay
at 100% for statements, branches, functions, and lines. The measured scope
includes application routing, API selection and transport, shared components,
hooks, context, page behavior, formatting, error handling, and user
interactions.

The coverage denominator excludes only files that do not represent shipped
runtime behavior: TypeScript-only declarations, the DOM bootstrap, test setup,
and mock fixtures/services. The mock API remains directly covered by contract
tests even though it is excluded from the production-runtime percentage.

For every promotion candidate, confirm that:

1. `Frontend tests and build` passes without lowering a threshold or adding a
   production module to the exclusion list.
2. The `frontend-coverage` artifact contains `index.html`,
   `coverage-final.json`, `lcov.info`, and `cobertura-coverage.xml`.
3. `npm run build` succeeds after the coverage gate, proving the tested source
   also compiles into the production artifact.
4. Any intentional behavior change includes interaction coverage for its
   success, loading, empty, failure, and retry states where applicable.

## Repository settings

### Pull request settings

Open **Settings → General → Pull Requests**:

1. Enable **Allow merge commits**.
2. Enable **Allow auto-merge**.

Auto-merge applies to Dev and release branches only. Prod PRs require a manual
merge after all requirements pass.
See [GitHub's auto-merge documentation](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-auto-merge-for-pull-requests-in-your-repository).

### GitHub App credentials

Open **Settings → Secrets and variables → Actions**:

1. Confirm that the repository variable `HOCKEY_ANALYTICS_APP_CLIENT_ID` and
   the repository secret `HOCKEY_ANALYTICS_APP_PRIVATE_KEY` exist.
2. Confirm that the installed GitHub App has **Contents: Read and write** and
   **Pull requests: Read and write** permissions. Also grant **Workflows: Read
   and write** if automated promotions must merge pull requests that modify
   files under `.github/workflows/`.

The router and promotion jobs mint a short-lived installation token with
`actions/create-github-app-token` rather than using `GITHUB_TOKEN`
so their PR edits and creations trigger the next GitHub Actions workflow. The
router uses the `pull_request` trigger and never checks out or executes PR code.
GitHub blocks `pull_request_target` on public repositories by default. Same-repo
branches get the app secret under `pull_request`; PRs from forks don't, so
the router can't retarget them. Keep the default workflow permission at **Read repository
contents and packages**.

### Branch rulesets

Open **Settings → Rules → Rulesets** and create three separate active branch
rulesets. A single ruleset cannot be used because each destination branch has a
different required check. The Release ruleset targets both versioned release
branches and `Hotfix-` branches.

Configure each ruleset as follows:

- Enforcement status: **Active**
- Bypass list: empty
- Target: use the pattern in the table below
- Enable **Restrict deletions**
- Enable **Require a pull request before merging**
- Required approvals: `0`
- Enable **Require status checks to pass before merging**
- Disable **Require branches to be up to date before merging**
- Keep force pushes blocked
- Do not enable **Restrict updates**
- Do not require deployments at this stage

Add only the check matching the target branch:

| Ruleset target | Required check |
| --- | --- |
| `Dev` | `Dev required` |
| `Release-*.*.*` and `Hotfix-*.*.*` | `Release required` |
| `Prod` | `Prod required` |

GitHub ruleset patterns are globs, not strict version validators. The Release
workflow also checks the exact branch format before its required check passes.

Strict up-to-date mode is intentionally disabled. A downstream merge adds a
merge commit absent from the upstream branch. The workflows run the destination
checks on each PR; Prod still requires a manual merge.

GitHub explains these options in its
[ruleset documentation](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/creating-rulesets-for-a-repository)
and [required-status-check documentation](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#require-status-checks-to-pass-before-merging).

## Safe rollout

1. Temporarily turn off repository auto-merge before updating `Prod`; its old
   workflow still enables auto-merge until the replacement reaches that branch.
   Merge these workflow changes into `Dev`, promote them to the current
   `Release-x.y.z` branch, and configure its ruleset. Manually merge the
   workflow update into the default branch (`Prod`) after `Prod required`
   passes, then turn repository auto-merge back on for release PRs. Disable
   auto-merge on any already open Prod PRs and retire the old `NonProd` ruleset
   after its open PRs are handled. The router starts working once it is on
   `Prod`.
2. Open a feature PR into `Dev`. Confirm the router keeps `Dev` even if the
   title contains `Hotfix` or the PR initially targets a release branch.
   Confirm `Dev required` succeeds before automatic merge into `Dev`.
3. With `release` selected, confirm `Dev` opens a promotion PR into the highest
   `Release-x.y.z` branch and `Release required` succeeds. Then confirm the release branch opens a
   PR into `Prod`, `Prod required` succeeds, and a person merges it manually.
4. Create a dedicated hotfix branch from `Prod` and choose `hotfix` for a Dev
   promotion. Confirm `Dev` targets the highest hotfix branch with a `Hotfix:`
   title. Confirm its later promotion PR into `Prod` retains that base and waits
   for manual merge. Every feature
   branch used for related work must still target `Dev`.

If a required job fails or is cancelled, the destination pull request remains
open. Rerun the failed jobs or push a corrective commit. Prod promotion remains
manual even after its checks pass.

Validate the automation locally with:

```bash
bash scripts/test-pr-routing.sh
bash scripts/test-dev-promotion.sh
```

These checks also run in reusable CI. They use a fake GitHub CLI and do not
change real PRs. They cover feature targets and titles, both promotion types,
numeric version selection, missing branches, existing PR reuse and retargeting,
auto-merge reset, ambiguous promotions, and release validation. The router runs
from the PR's merge commit through `pull_request`, so a router change applies
to PRs opened from branches that already contain it.
The updated manual-run input must also reach the default branch before it is
available in GitHub's Run workflow interface.

## Database migration release gate

Database changes are deliberately separate from application deployment and
the automatic branch cascade. Create GitHub Environments named `nonprod` and
`prod`, add that environment's Azure Postgres connection as the `DATABASE_URL`
secret in each, and configure required reviewers on `prod`. Copy the value from
the `database-url` secret in the environment's Key Vault; it already sets
`sslmode=require`:

```sh
az keyvault secret show --vault-name hockey-analytics-np-kv --name database-url \
  --query value -o tsv | gh secret set DATABASE_URL --env nonprod
az keyvault secret show --vault-name hockey-analytics-prd-kv --name database-url \
  --query value -o tsv | gh secret set DATABASE_URL --env prod
```

GitHub-hosted runners reach the server through its `0.0.0.0` "allow Azure
services" firewall rule, because they run on Azure IP addresses. The workflow
checks that the port is reachable before it migrates. The server needs no
per-run firewall rule, so the deploy identities need no access to the shared
resource group.

Before releasing schema-dependent code, manually dispatch the `Database
migration` workflow against `nonprod` on the current `Release-x.y.z` branch (or
the `Hotfix-x.y.z` branch for a patch),
validate the application, and then
dispatch it against `prod`. Per-environment concurrency prevents overlapping
migration runs. The workflow records the starting and ending revision, applies
`upgrade head`, verifies the exact schema contract, and smoke-tests health,
seasons, and teams. The workflow refuses a `DATABASE_URL` that does not point at
`*.postgres.database.azure.com` with `sslmode=require`.
