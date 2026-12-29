# MOR-26 environment protection and trusted acceptance

## Scope and evidence boundaries

This procedure implements the owner's 15 December 2026 instruction to version
the MOR-26 environment policy, read its real configuration before privileged
acceptance and daily, and exercise the native gate with a nonsensitive marker.
It addresses [PR #297's administrative review](https://github.com/robertbartlomiejski/morskamary/pull/297#discussion_r4792937820).
PR #297 is already merged. The separate procedural change starts from
`430f3e68fd86a39703e40a6492df1f95b6b529ab`, on
`feat/mor26-environment-policy-20261215`.

The scientific authority remains `config/live_query_protocol.yml` version
1.2.0: MARINE/M, MARITIME/T, OCEANIC/O, HYDRONIZATION/H and declared H1-H3.
This procedure produces operational protection evidence. It does not acquire
scientific sources, change hypotheses or rewrite retained research archives.
The overlap review found no active implementation of these paths; other open
PRs share only the common changelog/source manifest.

Keep these results distinct:

| Result | Required evidence |
| --- | --- |
| Administrative protection | Dated native environment settings, protected controller branch, credential-scope inventory and an observed approval gate |
| Automated policy audit | A complete current API observation matching the versioned policy |
| Native gate canary | The actual environment's pending approval, approved reviewer receipt and subsequent nonsensitive marker execution |
| Shared PostgreSQL acceptance | Independent runners, shared durable ledger, contention/ceiling/refusal and TLS evidence for the exact candidate SHA |

A marker success does not imply a PostgreSQL connection or accepted
reservations. A PostgreSQL fixture success does not prove native protection.
No historical run gains a retrospective approval from these changes.

## Initial administrative setup

Apply settings to the existing `mor26-acceptance` object, ID `27991155705`.
That numeric ID was read directly from GitHub on 15 December 2026 and is pinned
in the policy. The controller must not learn or enroll a replacement
automatically: deleting and recreating an environment must be detected.
A missing expected ID blocks credential execution.

Use the agreed **owner approval** model:

- Required reviewer: GitHub user `robertbartlomiejski`, ID `222437107`.
- Prevent self-review: `false`; this is an explicit owner decision, not an
  independent second-person review.
- Allow administrators to bypass configured protection rules: disabled.
- Selected branches and tags: exactly type `branch`, name `main`. No tag rule
  and no `refs/pull/*/merge` rule.
- Acceptance credentials belong only to this environment. Verify the names
  `MOR26_ACCEPTANCE_AUTH_DSN` and `MOR26_ACCEPTANCE_RUNTIME_DSN`, known aliases
  and their scopes without reading or printing their values.

Protect `main` before trusting it as the controller source: require a PR and
the eight CI contexts named in the policy; enforce the rule for administrators;
disable force pushes and deletion. Keep the owner-operated model feasible:
do not require the sole author to approve their own PR. CODEOWNERS records
responsibility and routes review; its presence is not proof of enforcement.
Inventory existing collaborators and exceptions before changing their access.

The automated branch read verifies the protected flag and required check
contexts exposed by the branch endpoint. Detailed PR, administrator-bypass,
force-push and deletion rules require a separate dated administrative read.
Do not represent that limited API projection as a full ruleset audit.

Preserve the state before changing it and read it again afterwards. This
repository change alone does not establish that these server settings exist.
Keep privileged execution disabled until enrollment and native settings are
verified. Do not temporarily broaden refs to make a demonstration pass.

### Observed baseline, 15 December 2026

The live read at **15:30:29 UTC / 16:30:29 CET** returned overall `FAIL`.
The complete [sanitized baseline](evidence/mor26-environment-baseline-2026-12-15.json)
retains the policy/configuration digests and every check result.

| Observation | Result |
| --- | --- |
| Environment ID/name | Match the policy |
| Required reviewer rule | Absent |
| `can_admins_bypass` | Present, boolean `true` |
| Deployment branch policy | Explicitly unrestricted (`null`) |
| Main protection | `protected=false`, `protection.enabled=false` |
| Required CI contexts | Empty |
| Separate branch-policy list | HTTP 404; this read remains `UNKNOWN` |

The known deviations establish `FAIL` even though one read is unknown. This
baseline is not a claim about settings after a later administrator change.

## Policy states and observation limits

`config/mor26_environment_policy.json` is desired configuration, not proof.
`scripts/verify_mor26_environment_policy.py` performs only GitHub metadata GETs
and compares their typed values with that policy. It emits sanitized JSON even
when an endpoint denies access. It never repairs settings or approves a run.

| State | Meaning | Credential execution |
| --- | --- | --- |
| `PASS` | Every mandatory machine-readable observation is complete and matches | May proceed to the remaining checks and native approval |
| `FAIL` | A known value violates policy, such as an extra ref or removed reviewer | Blocked |
| `UNKNOWN` | Missing field, malformed response, unreadable page, denied API or pending enrollment | Blocked |

For mixed observations, a proven failure takes precedence over unknowns;
all checks remain visible. Exit codes are 0, 1 and 2 respectively. An empty,
missing or denied response never becomes an empty valid configuration.

`can_admins_bypass` must actually be present and boolean. Missing, null,
numeric zero and the string `"false"` are not evidence of boolean false.
If the API omits this field, retain dated UI evidence for the manual
administrative assessment. The automated result remains `UNKNOWN`, and real
acceptance stays blocked. A repository flag or candidate-provided attachment
cannot override it. This explicitly limits the automated monitoring claim.

The ordinary audit uses only Actions/Contents read permissions and no
environment or DSN. Those permissions do not prove the absence of repository
or organization copies of the acceptance secrets. Secret-name inventory is a
separate administrative control; even a complete inventory of known names
cannot exclude an unknown alias. No administrative PAT is added to the audit.

Controller reports call this limited machine verdict `automated_policy_check`.
They retain `administrative_protection=UNKNOWN` with an explicit requirement
for the separate full administrative receipt, even when the automated check
and native review receipt pass. Only the complete administrative evidence
package supports the owner's broader confirmation.

## Workflow sequence

1. Ordinary PR workflows run credential-free route/outage checks, unit tests
   and disposable PostgreSQL rehearsal. They do not request the shared
   acceptance environment.
2. Dispatch `mor26-runner-acceptance.yml` from `main`, giving the open PR number
   and its full 40-character candidate SHA. The run title and preflight evidence
   identify both. The preflight checks the live PR head, owner, repository,
   actor, triggering actor, dispatch identity and successful prerequisite
   workflows. It rejects missing/skipped/failed prerequisites and any
   prerequisite run with a rerun attempt; start a fresh PR workflow run instead.
   The route-audit workflow must contain both named route and outage jobs on
   the exact candidate SHA. The dispatch also repeats those checks from the
   trusted controller SHA; its artifacts explicitly identify that controller.
3. Check out the trusted controller at `github.workflow_sha`. Its policy and
   guard remain separate from the candidate directory. The preflight manifest
   binds the controller SHA, candidate SHA, PR, run ID/attempt, environment ID,
   configuration digest and policy digest.
4. Each protected job waits for native environment approval. Its trusted
   guard then re-reads current configuration, PR head, run and review history
   before candidate checkout, candidate installation or DSN use.
5. Execute only the reviewed candidate SHA. Credentials remain step-scoped.
   Preserve the independent A/B runners, two race jobs and provider-ceiling
   case. Do not transfer credentials through outputs, artifacts or caches.
6. Require every mandatory job to succeed before declaring shared acceptance.
   Preserve sanitized evidence with both identities; a green dispatch result
   belongs to `main` and is not automatically a required PR status.

Approval history is scoped by GitHub to the workflow run and environment.
The trusted manifest binds that approval to the candidate; the API does not
itself assert a candidate SHA. The documented receipt also lacks a review
timestamp and run-attempt field. Record `observed_at` and an explicitly absent
review time; never use the environment creation date as the review date.

Every privileged job and the aggregate reject `run_attempt > 1`. Use a fresh
dispatch and approval after a failed run or changed head. Partial reruns must
not reuse a preflight or approval. A new fixture run has a new test acquisition
identity; it does not refund any real acquisition quota or delete history.
Each guard also requires current `main` to equal the dispatched controller SHA.
Any later update of `main`, even an unrelated one, requires a fresh dispatch;
this prevents continued use of a superseded controller or policy.

The acceptance, canary and environment-audit workflows explicitly set
`cache-mode: none`. GitHub enforces this on the issued cache token; neither
cache restoration nor creation is permitted. Removing a cache action or
restricting `GITHUB_TOKEN` alone would not remove the cache-write capability
normally granted to a `workflow_dispatch` run. The workflow contract rejects
missing restrictions and job-level overrides that widen cache access, including
on newly added jobs. Dispatch-side route/outage checks execute only trusted
controller code; candidate route/outage checks run in the PR workflow and do
not require shared acceptance credentials.

## Daily read and marker-only gate proof

`mor26-environment-audit.yml` provides daily scheduled and manual metadata
reads on `main`, scheduled at **05:17 UTC** (06:17 CET / 07:17 CEST). The same
evaluator runs before each real acceptance. Its
artifact remains available even when the audit is nonzero. The schedule starts
only after this workflow is merged into the default branch. No person is
messaged and no corrective write is performed automatically.

`mor26-gate-canary.yml` exercises the actual native environment using a fixed,
nonsensitive marker. It contains no acceptance DSN reference, scientific
provider request or candidate checkout/install. It may preserve observations
while full administrative verification is pending. Its native-gate result is separate
from the administrative audit; it never waives a real acceptance requirement.

For the first canary, retain the waiting job before approval, the reviewer
receipt, job start and marker artifact. The owner should check the run
identity before approving. Record any missing approval time as a limitation.
Negative configuration mutations belong in fixtures, not the live environment.
Do not disable a real protection or widen refs just to manufacture evidence.

## Regression and completion criteria

Focused tests cover missing or mistyped bypass fields, removed/extra reviewers,
an extra policy on a later page, denied/incomplete API data, changed PR head,
wrong environment/reviewer, contradictory approval, reruns and non-successful
prerequisites. Dynamic workflow discovery also rejects a newly introduced
unguarded job, global credentials or missing preflight dependency.

Run the repository's full Python lint/type/test and generated-output/archive
validation contract, regenerate the source manifest, and inspect the diff.
These are software tests. Hosted canary and PostgreSQL evidence must be
reported separately, with actual run IDs and exact SHA identities.

Administrative closure requires native readback and the actual gate proof.
Continuous protection additionally requires this controller on protected
`main`, enrolled policy and operational audit. Do not resolve the historical
review thread merely because code or fixture tests pass. PostgreSQL DSN repair
and provenance-column migration have their own acceptance track.

Tool compatibility must be reported separately. As checked on 15 December 2026,
the latest actionlint release, v1.7.12, does not recognize the documented
`cache-mode` key: it reports one unsupported-key finding in each of the three
restricted workflows. The inspected CodeQL cache-poisoning model also derives
cache-write access from the trigger without reading this key. Keep these
diagnostics visible, verify the hosted result on the current PR head, and retain
the native restriction; do not describe the local lint run as fully passing or
silence the finding merely to produce a green badge.

## Primary references

- [Environment configuration](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
- [Native reviewers, refs and administrator bypass](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)
- [Environment metadata API](https://docs.github.com/en/rest/deployments/environments#get-an-environment)
- [Deployment branch policy pagination](https://docs.github.com/en/rest/deployments/branch-policies#list-deployment-branch-policies)
- [Workflow review history](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run)
- [Secret metadata permissions](https://docs.github.com/en/rest/actions/secrets#list-environment-secrets)
- [Cache token access modes](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#cache-mode)
- [Cache scope and trigger defaults](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#controlling-cache-access-with-cache-mode)
- [CodeQL cache-write trigger model inspected on 15 December 2026](https://github.com/github/codeql/blob/main/actions/ql/lib/codeql/actions/security/CachePoisoningQuery.qll)
- [Actionlint v1.7.12 release](https://github.com/rhysd/actionlint/releases/tag/v1.7.12)
