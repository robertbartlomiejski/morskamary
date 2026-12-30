# Copilot cloud agent and scientific automation setup

This document separates code-generation authority from live-research authority. Copilot may edit and validate code in an ephemeral environment. Live provider acquisition remains a controlled GitHub Actions operation with separate secrets and human approval.

## Repository settings

Open **Settings -> Copilot -> Cloud agent** and use:

| Setting | Value | Rationale |
|---|---|---|
| Enable firewall | On | Limits code/data exfiltration paths |
| Recommended allowlist | On | Allows supported package registries and browser dependencies |
| Custom allowlist | Empty initially | Add only a host demonstrated by a failed, reviewed task |
| Require approval for workflow runs | On | Agent code cannot use Actions/secrets before maintainer review |
| Allow automations | On | Permits scheduled maintenance after rules are established |
| Only users with write access may trigger automations | On | Reduces prompt-injection exposure |
| CodeQL validation | On | Security validation |
| Copilot code review | On | Second-pass code-quality review |
| Secret scanning | On | Detects committed credentials |
| Dependency vulnerability checks | On | Checks newly introduced dependencies |

Do not disable the firewall merely to make a provider request succeed. Provider APIs belong in controlled Actions jobs, not the agent development sandbox.

## MCP configuration

Keep the GitHub Copilot cloud agent repository-level JSON minimal:

```json
{
  "mcpServers": {}
}
```

This is GitHub Copilot's repository MCP schema. Do not copy the VS Code workspace `.vscode/mcp.json` shape (`inputs` + `servers`) into this setting. GitHub and Playwright MCP servers are already enabled by default. MCP tools execute autonomously, so add a custom server only for a documented use case, with an explicit read-only `tools` allowlist. Never use `"*"` for an authenticated scientific database server.

Do not configure Scopus, Web of Science, SciVal, Microsoft Graph, Google Drive or OpenAI credentials as Copilot Agents secrets merely to run the live pipeline. If a future read-only MCP server is approved, use a dedicated least-privilege credential prefixed `COPILOT_MCP_`, never the production Actions credential.

## Secrets and variables

Keep live-provider credentials in the reviewer-protected `live-research`
Actions environment, not repository-level Actions secrets or **Agents**:

- `CROSSREF_MAILTO`
- `ELSEVIER_API_KEY` / `SCOPUS_API_KEY` as required by the adapter
- `WOS_API_KEY`
- `OPENALEX_API_KEY`
- `SCIVAL_API_KEY`
- `MICROSOFT_TENANT_ID`
- `MICROSOFT_CLIENT_ID`
- `MICROSOFT_CLIENT_SECRET`
- `LIVE_ATTEMPT_LEDGER_RUNTIME_DSN` (database credential)

Never paste secret values into issues, PRs, prompts, logs, screenshots, committed files or Playwright storage state.

Do not enable automated publication or bot commits without a separately
reviewed implementation and explicit maintainer approval.

## Actions and branch protection

1. Keep **Actions -> General -> Workflow permissions** at read-only by default.
2. Keep `.github/workflows/copilot-setup-steps.yml` at `contents: read` only. The `contents: write` exception applies exclusively to a separately controlled output-publishing job.
3. Keep a `live-research` environment with required reviewer approval. An environment protects a job only after that job declares `environment: live-research`; the current canonical live workflows already do so and must continue to.
4. Protect `main`: require PRs, conversation resolution, a current branch, and the stable CI/governance checks observed on a successful PR.
5. Do not require a scheduled/manual live workflow as a PR check.
6. Use exactly one CodeQL setup. If an advanced `.github/workflows/codeql*.yml` exists, do not also enable default CodeQL setup.
7. Keep output auto-commit disabled until a bot branch + PR publication flow replaces direct pushes to `main`.

## Current workflow state to preserve

- `.github/workflows/full-live-analysis.yml`
  - is manual-dispatch only and defaults to `hardening_dry_run`
  - declares `live-research` for the pilot and full-live jobs
  - unconditionally blocks general full-live modes at the MOR-25 G2
    shared-ledger freeze, before provider health checks or acquisition
  - treats the separately authorized OpenAlex pilot as distinct from a
    general full-live run
  - captures one `ANALYSIS_TIMESTAMP_UTC` for downstream Layer 4/5 and passes
    the current-run raw acquisition index into the release package if the
    blocking gate is eventually changed through review
- `.github/workflows/export-research-records.yml` runs under `live-research`
- `.github/workflows/research-api-smoke.yml` runs under `live-research`
- `.github/workflows/codeql.yml` is the repo-managed CodeQL workflow with stable checks `Analyze (actions)` and `Analyze (python)`
- `.github/workflows/copilot-setup-steps.yml` keeps `contents: read`

## Operator checklist and historical closure record

Earlier checklist items and the issue #198 closure record are historical, not
evidence of current readiness or authorization. Section 7 records the current
repository freeze. Reconfirm all external settings.

### 1. Historical PR #208 checklist

- [ ] Update PR #208 body or comment to acknowledge that this PR adds governance-documentation changes (operator runbook and CHANGELOG entry); there is no production-code delta required because current `main` already contains the timestamp and Gate A alias fixes.
- [ ] Record that the remaining work is operator-side GitHub configuration and controlled live validation, not a repository code patch.
- [ ] If PR #208 is audit-only and the documentation additions are not needed, revert the file changes and close the PR after posting the final audit summary.

### 2. Reconfirm sections A-E in repository settings

- [ ] Copilot cloud agent firewall is On.
- [ ] Recommended allowlist is On.
- [ ] Custom allowlist is empty.
- [ ] Workflow-run approval is On.
- [ ] Automations are allowed.
- [ ] Only users with write access may trigger automations.
- [ ] Validation tools are On: CodeQL, Copilot code review, secret scanning, dependency vulnerability checks.
- [ ] Repository MCP JSON is still `{"mcpServers": {}}`.
- [ ] Automated publication and bot commits remain disabled unless separately
  reviewed and explicitly approved.

### 3. Reconfirm protected environment `live-research`

- [ ] Environment `live-research` exists.
- [ ] Required reviewer is the repository owner or maintainer.
- [ ] Self-review prevention is configured without creating an impossible gate for a sole maintainer.
- [ ] Deployment branches are restricted to `main` only. (The `claude/pr-190-build-live-cumulative-database` branch was only needed during the PR #191 controlled validation period and has since been merged and deleted.)
- [ ] Provider credentials exist only in the `live-research` environment, not as repository-level Actions secrets.
- [ ] No provider credentials exist in Copilot Agent secrets, MCP config, PR text, logs, or artifacts.

### 4. Reconfirm workflows that must stay environment-gated

- [ ] `Full Live-Enriched Analysis` uses `environment: live-research`.
- [ ] `Export Live Research Records` uses `environment: live-research`.
- [ ] `Research API Smoke` uses `environment: live-research`.
- [ ] `Copilot Setup Steps` remains read-only and does not receive production provider credentials.

### 5. Reconfirm CodeQL single-setup policy

- [ ] GitHub Default CodeQL setup is disabled for the repository.
- [ ] No organization policy is forcing default setup back on.
- [ ] Only the repo-managed workflow is active.
- [ ] Stable CodeQL required-check names are:
  - [ ] `Analyze (actions)`
  - [ ] `Analyze (python)`

### 6. Finalize the `main` ruleset

- [ ] Require pull request.
- [ ] Require at least one approval.
- [ ] Require conversation resolution.
- [ ] Require branch to be up to date before merge.
- [ ] Block force pushes.
- [ ] Block branch deletion.
- [ ] Do not require scheduled or manual live workflows as normal PR checks.
- [ ] Add the stable ordinary required checks from CI:
  - [ ] `conflict-marker-check`
  - [ ] `governance-and-repro`
  - [ ] `quick-mode-gate`
  - [ ] `static-quality`
  - [ ] all `test-suite` matrix checks that appear on reviewed PRs
- [ ] Add required CodeQL checks:
  - [ ] `Analyze (actions)`
  - [ ] `Analyze (python)`

### 7. Controlled live validation gate

**Do not dispatch a general live run:** the MOR-25 G2 freeze in
`.github/workflows/full-live-analysis.yml` fails unconditionally before
provider health checks. A successful offline test, a historical run, or the
separate OpenAlex pilot does not lift it.

Before any future human-approved general live run:

- [ ] A maintainer reconciles open work on the live workflow and MOR-26
  acceptance, then reviews any proposed gate change as a separate PR. Do not
  bypass the freeze to obtain a passing run.
- [ ] A GitHub administrator verifies and records dated evidence that required
  reviewers, administrator-bypass restrictions, deployment refs and rulesets
  meet the protections required for `live-research`. For `mor26-acceptance`,
  require a current `PASS` against `config/mor26_environment_policy.json` plus
  the separate administrative and native-gate evidence described in
  `docs/mor26_environment_protection.md`; `FAIL` or `UNKNOWN` blocks progress.
  Workflow declarations do not prove these settings.
- [ ] An administrator verifies credential scopes and locations without
  exposing values, including that production credentials are not available
  to the coding agent or an unprotected workflow.
- [ ] Require passing CI and fresh passing hosted MOR-26 acceptance evidence
  for the exact `github.sha` that the full-live workflow will dispatch. The
  hosted evidence must cover the same durable transactional ledger, atomic
  reservation contention and recorded denials; evidence for an older or
  different SHA is not evidence for the dispatched revision. The current
  acceptance guard validates an open PR head (`candidate_sha`), while
  `live-analysis` runs from `main`. Until a separately reviewed acceptance
  path validates and records evidence for the actual dispatched `github.sha`,
  keep the G2 freeze in place and do not authorize live dispatch. Fixture-only
  transport is not live-provider validation.
- [ ] For each authorized run, an authorized reviewer independently reviews
  that run's `live-preflight` artifact and request before approving the
  dependent `live-analysis` job. Approval of `live-preflight` does not replace
  this review.
- [ ] The data custodian verifies the restricted failure-evidence certificate
  and recovery process described in `docs/MOR26_REVIEW_2026-12-10.md`.
- [ ] Review the exact protocol, provider plan, budget, source licensing,
  artifact retention and recovery plan; record a separate human authorization.

After a reviewed gate change and separate authorization permit dispatch,
independently review the run-specific preflight artifact and its request before
approving `live-analysis`, as described in
`docs/LIVE_REPLICATION_INFRASTRUCTURE.md`.

Changing the G2 gate alone does not support a recurrence comparison. The
workflow has no input for a prior archive or a fixed analysis timestamp; each
dispatch captures a new timestamp and uses the archive in its checkout. Its
strict novelty Gate B fails when both new DOI and semantic new signal counts
are zero, stopping the normal run before immutable archival. A separately
reviewed handoff and comparison path is required before attempting that
comparison. Do not bypass publication gates; distinguish a zero-novelty
observation from publication readiness.

### 8. Publication-path gate

Keep the Actions variable `ALLOW_PUBLICATION_RELEASES` unset or `false`.
Setting it to `true` only passes the separate `publication_candidate` gate;
it does not lift the unconditional MOR-25 G2 freeze or authorize live
dispatch.

The current full-live workflow is not scheduled and does not provide the old
`commit_outputs` input. Its curated artifact is not an automatic publication
release. The `publication_candidate` mode also requires the Actions variable
`ALLOW_PUBLICATION_RELEASES` to equal `true`; keep it unset or `false`. This
variable does not lift the unconditional MOR-25 G2 freeze. Any future publishing
mechanism needs separate review and explicit maintainer approval; do not infer
authorization from a successful analysis.

### 9. Issue #198 closure — audit record

Issue #198 was closed as completed on 2026-07-23. All sections A–G were confirmed:

- [x] **A** — Copilot cloud agent settings (firewall, allowlists, approval, automations, MCP).
- [x] **B** — Actions variables disabled (`ALLOW_BOT_COMMITS=false`, `LIVE_OUTPUTS_AUTOCOMMIT=false`).
- [x] **C** — Protected `live-research` environment with required reviewer, restricted deployment branches, and provider credentials in environment only.
- [x] **D** — CodeQL single-setup: default setup disabled, repo-managed `Analyze (actions)` and `Analyze (python)` pass.
- [x] **E** — Actions permissions: default read-only, bot-PR publication path defined, workflow-run approval enabled.
- [x] **F** — `main` ruleset: PR required, approval, conversation resolution, branch current, stable CI and CodeQL checks, force-push blocked.
- [x] **G** — Controlled two-run live validation (Run 1 and Run 2 on `claude/pr-190-build-live-cumulative-database`, `commit_outputs=false`): provider health, Layer 0–5 artifacts, archive integrity, recurrence and novelty, duplicate separation, no static-baseline contamination, no secret leakage.

If future changes require re-opening any of the above items, track them in a new issue rather than reopening #198.

### 10. Historical operator action

- [ ] Post a maintainer comment on PR #208 confirming that issue #198 is closed and this runbook records the completed audit state.

## Agent task contract

Every delegated implementation must specify:

- canonical branch and base SHA;
- objective and paths in scope;
- authoritative protocol/configuration;
- theoretical/axis and unit-of-analysis contract;
- acceptance criteria and negative controls;
- commands to validate;
- prohibition on fixtures as evidence of live-provider success;
- exact blocker reporting for credentials, firewall or network access.

Use one canonical branch and one PR per coherent objective. Before editing any path, reconcile the current base SHA, open PRs and overlapping paths. Do not start a parallel Layer 0-5 implementation while another is active.

## Windows local workstation

```powershell
winget install --id Git.Git -e
winget install --id GitHub.cli -e
winget install --id Python.Python.3.11 -e

gh auth login --web --git-protocol https
git clone https://github.com/robertbartlomiejski/morskamary.git
Set-Location morskamary
gh repo set-default robertbartlomiejski/morskamary

py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m pytest tests/ -q
git remote -v
```

Use Git Credential Manager or `gh auth login`; do not put a personal access token in a remote URL. For normal work, branch from updated `main`, push one branch, and open a draft PR.

## Playwright authentication state

The supplied `playwright_setup.py` captures cookies and local storage. Do not use it for GitHub, Scopus, Web of Science, SciVal, Microsoft or Google accounts in this repository. Browser storage state is a bearer credential and must never enter `outputs/`, Actions artifacts or Git history. Prefer OAuth/API credentials stored in the appropriate secret store.
