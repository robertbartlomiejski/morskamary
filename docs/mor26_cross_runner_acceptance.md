# MOR-26 — shared PostgreSQL ledger and acceptance evidence

This implementation deliberately separates **approved authorization creation**
from **runtime reservation**. A runner cannot create or enlarge a quota:
PostgresAttemptLedger.initialize() only verifies a pre-provisioned record.

## Required infrastructure

- Independent PostgreSQL server accessible to both GitHub-hosted runners; TLS,
  least-privileged runtime account and tightly restricted network ingress.
- Apply `sql/mor26_private_attempt_ledger.sql`, then
  `sql/mor26_private_attempt_roles.sql`, as a **private schema** using the
  privileged migration role. The first script enables RLS on all four tables;
  the second creates the two NOLOGIN permission groups, eleven policies and
  the minimal table/column grants. Both scripts support repeated application.
- Separately provision the exact acquisition_id, budget_id, stable plan SHA,
  immutable budget SHA, maximum and provider_ceilings_json in
  mor26_private.authorizations with an **authorizer** role, not the runner role.
- Install psycopg 3 only in the dedicated environment that uses this backend.
- Do not place the DSN in YAML, JSON artifacts, logs, comments or repository.
- Configure the authorized secret ATTEMPT_LEDGER_DSN privately; opt in via
  ATTEMPT_LEDGER_BACKEND=postgres. An unset/missing DSN fails closed.
- Acceptance uses simulated provider transport. Production acquisition remains
  a separate operation through the protected `live-research` environment and
  its exact approved commit, plan and budget. A passing acceptance run does not
  grant a general live-provider authorization.

### Reproduce the private permission profile

The permission script creates no login, password, membership or authorization
row. A repository-external administrator must separately provision dedicated
runtime and authorizer logins, with no table ownership, superuser or BYPASSRLS
privileges, and assign only the corresponding group:

```sql
GRANT mor26_acceptance_runtime TO mor26_runtime_login;
GRANT mor26_acceptance_authorizer TO mor26_auth_login;
```

The runtime group can read the ledger, insert reservations/refusals/rendezvous,
complete a reserved attempt and lock the authorization row. The column grant
needed by `SELECT ... FOR UPDATE` does not permit changing the approved quota;
RLS and immutable triggers preserve that boundary. The authorizer can insert
approved authorization fields and read only the conflict keys required by
idempotent seeding. Neither group can delete attempts or enlarge a budget.
Keep `mor26_private` outside all public REST-exposed schemas.

The hosted database already had this permission profile before the December 4
repository fix; its existing policies were inspected read-only. The new SQL
documents reproducible fresh provisioning and does not represent a migration
applied to that hosted database. The isolated PostgreSQL rehearsal applies
both scripts twice to a fresh disposable database and tests allowed operations
and privilege denials under non-owner roles. Each pilot invocation gets a new
test database, so repeating the same approved SHA does not reuse consumed test
quota. Production ledger reservations remain append-only.

### Review before environment secrets are released

The four jobs using `mor26-acceptance` require a same-repository PR by the
maintainer and check both `github.actor` and `github.triggering_actor` against
the maintainer account. The credential-free route audit also runs separately
for every Python source in the inventory's root, `src/` and `scripts/` scan
scope, including a change to a previously dispositioned blob.

The actor checks are additional restrictions; the repository administrator
must configure required reviewers on the `mor26-acceptance` environment so a
new head is reviewed before any job receives environment secrets. Review the
exact workflow and source SHA. Environment protection is configured outside
this repository: a PR can change its own workflow, so an in-file guard cannot
establish that external protection. If administrator actions must follow the
same approval requirement, disable administrator bypass as well. See
[GitHub's environment configuration](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
and [deployment review](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/review-deployments).

The December 4 review confirmed the earlier actor-only gap in this workflow.
It did **not** independently confirm the environment's current reviewer or
bypass settings: the available managed GitHub connection does not expose
environment administration. The corresponding review item remains open
until an administrator verifies and, if necessary, applies these settings.

## Runtime TLS in the hosted acceptance fixture

The acceptance workflow supplies `MOR26_ACCEPTANCE_SSLROOTCERT` pointing to
`config/ssl/supabase-prod-ca-2021.crt`, a public CA certificate. Its pinned
SHA256 is `700723581420dd1ac98fd7e9ac529f0ef210eadcaf87fc868a3ad7d114c2f3b7`.
The certificate comes from the [official Supabase dashboard configuration](https://github.com/supabase/supabase/blob/b0254cf15d2bf2d61a63822ab1f0ff6ddc1e1319/apps/studio/hooks/custom-content/custom-content.json)
and its [public certificate URL](https://supabase-downloads.s3-ap-southeast-1.amazonaws.com/prod/ssl/prod-ca-2021.crt).

Before opening a runtime connection, the fixture verifies the certificate hash
and constructs its effective DSN in memory with `sslmode=verify-full` and the
pinned `sslrootcert`. All other parsed connection parameters must remain
identical. The original secret, effective DSN, host and user are not written to
logs, artifacts or environment-export files. There is no weaker TLS fallback.
This follows the [Supabase SSL configuration guidance](https://supabase.com/docs/guides/database/connecting-to-postgres#ssl).

Runner A first uses the production ledger's `_open()` for a separate, bounded
read-only transaction, before creating any fixture authorization. That probe
uses only fixed reads and always rolls back and closes. It does not call
`verify()` or `snapshot()`, whose authorization-row locks are inappropriate for
a read-only probe. The successful probe is a prerequisite for the normal
acceptance fixture, not evidence that reservations or contention passed.

Each runner A/B, both race contenders and the provider-ceiling job records its
own read-only probe before its normal operations, using the same verified TLS
configuration. The verifier correlates these observed checks and the CA hash.
A missing or
changed CA and any failed verification stop the workflow. These settings are
specific to the hosted acceptance fixture; the protected scientific pilot
retains its own separately approved source revision and configuration.

## Semantics

Each production ledger connection retains the startup timeout options and
sets `statement_timeout = '10s'` and `lock_timeout = '5s'` with `SET LOCAL`
inside the transaction that will perform the ledger operation. Startup options
alone did not establish the required statement timeout in the hosted
[diagnostic run 47221195813](https://github.com/robertbartlomiejski/morskamary/actions/runs/47221195813)
on `ec143f4ebb2841c687277d4b14256723fb8a1468`. That observed mismatch does not
identify which component changed or ignored the startup setting.

Timeout initialization performs no data queries or writes and does not commit, so the
caller can still select `READ ONLY` or `REPEATABLE READ` before its first query.
The limits remain active for the same transaction and expire at its end, as
specified by [PostgreSQL SET LOCAL](https://www.postgresql.org/docs/17/sql-set.html).
A failure to initialize either limit closes the connection and prevents ledger
access and provider dispatch. The acceptance probe still checks the exact
timeout values; no threshold or fail-closed condition is relaxed.

Both runners lock mor26_private.authorizations using SELECT ... FOR UPDATE
inside one PostgreSQL transaction. Count validation, reservation-or-refusal
insertion and COMMIT happen under that lock; only then may the fake or real
transport be called. Workflow run ID and attempt are excluded from stable
budget sha256. A timeout, abort or 429 never refunds a counted attempt.

### Response outcomes and retained partial evidence

`governed_urlopen()` reserves and dispatches immediately, then returns a response
proxy without prefetching the body. Receiving headers alone does not finalize
success. A full read, observed end of stream, or normal close/context exit
finalizes success; normal status-only health checks therefore remain supported.
A body-read or context failure before finalization records its classified
outcome, including timeout or abort, without refunding the reservation. Each
attempt has at most one immutable completion. A later consumer exception after
a completed transport does not rewrite that outcome. Decoding, schema checks
and scientific interpretation remain separate from the transport outcome.

If a later query exhausts the budget, the exporter retains every earlier
completed query as well as completed providers from the current query under
`partial_acquisition_failed/`. Records, provenance, raw payloads and indexes
keep their original query, provider and run identities. `PUBLICATION_BLOCKED`
marks this evidence as partial; the exporter still fails and does not create
normal publication outputs or dispatch an additional request.

## Verified historical acceptance

[Run 46712030980](https://github.com/robertbartlomiejski/morskamary/actions/runs/46712030980)
passed all nine jobs on `78ad2124614950828db906124ca63f46d789c29d`.
It used real PostgreSQL and simulated provider transport. Runner A reserved
K=3 out of N=7, runner B used the remaining four and was refused attempt eight.
The provider ceiling and unavailable-store controls passed. Runtime checks
confirmed active RLS on four tables and SQLSTATE `42501` for forbidden writes.

That revision's race fixture proved rendezvous and final quota preservation;
it did not record that both reservation calls were simultaneously in flight.
The successful historical run is not evidence for a later source revision or
the stronger contention requirement described below.

## Required contention evidence on the current revision

The race fixture subclasses the production ledger only to pause inside the
normal authorization-row lock. It does not replace the reservation algorithm
or change production database permissions.

1. Both independent hosted runners rendezvous before attempting reservation.
2. Contender `one` takes the real `FOR UPDATE` lock in `reserve()`.
3. Contender `two` enters its own `reserve()` on the same authorization.
4. The holder must observe the waiter's `wait_event_type=Lock` and its own PID
   in `pg_blocking_pids(waiter_pid)` before proceeding and releasing the lock.
5. Evidence from the database clock must establish
   `holder_locked_at <= request_started_at < observed_at < request_finished_at`.
   Backend PIDs must be distinct and agree across both documents, and the
   acquisition identity must match the current run.

The workflow executes `validate_race_overlap` against the collected artifacts.
Missing, sequential or mismatched evidence fails even when all final counts
look correct. Regression tests execute the actual workflow verifier and
confirm rejection of the previously accepted rendezvous-only fixture.
Only a fresh hosted run on the new exact SHA establishes the revised claim.

The holder must also own the only grant; the waiter must own the refusal.
Contender one reserves OpenAlex and contender two requests Crossref with unused
provider quota, so the refusal proves the shared **global** limit. The A/B
fixture similarly makes seven OpenAlex reservations followed by a Crossref
request with unused provider quota; its recorded reason must be
`global_ceiling_exhausted`. The separate provider fixture must report
`provider_ceiling_exhausted` while global capacity remains.

The outage fixture exercises `governed_urlopen()` with an unreachable local
PostgreSQL endpoint and an instrumented fake transport. It first confirms a
successful reservation, dispatch and completion against disposable SQLite,
then requires a ledger error and zero transport calls for the unavailable
store. The positive control prevents an inert fake transport from appearing
to prove fail-closed behavior. No scientific-provider HTTP is sent.

Use a new workflow run ID after integration. The acquisition identity includes
`github.run_id`, not `github.run_attempt`; rerunning a consumed acceptance run
does not reset its append-only quota and must not be used to manufacture a
fresh acceptance. Do not delete reservations or enlarge budgets to rerun it.

## Audit and offline-ledger controls

Audit timestamps must be valid UTC ISO 8601 values with `Z` or `+00:00`.
Each refusal's provider count must match the reservation-history prefix at
its recorded global count. SQLite protection triggers are checked against
their full canonical definitions, including predicates and protected columns.
These controls have negative regressions; fixture passes establish software
behaviour and are not evidence of live scientific acquisition.

The original 20-case source `test_physical_attempt_budget_v2.py` was recovered
from the maintainer's supplied project attachment on 2026-12-03. Its 8116 bytes
match SHA256
`e94774bc07c0eda1403ea966dd0ff47de0c3cc0e11e17210af644d3429d1f3cf`.
It remains a historical artifact: its inputs omit the now-required
`plan_sha256`. The current regression suite is separately identified; neither
the recovered source nor newly authored tests are presented as a passing
execution of that unchanged historical suite.
