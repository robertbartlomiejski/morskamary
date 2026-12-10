-- Apply after mor26_private_attempt_ledger.sql using a privileged migration role.
-- These groups cannot log in. Provision separate, non-owner, non-BYPASSRLS
-- runtime and authorizer logins outside this script, assigning exactly one of
-- the groups to each login. Never assign the authorizer group to a runtime login.
-- The authorizer may create an approval; the runtime may only consume it.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mor26_acceptance_runtime') THEN
        CREATE ROLE mor26_acceptance_runtime NOLOGIN NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mor26_acceptance_authorizer') THEN
        CREATE ROLE mor26_acceptance_authorizer NOLOGIN NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    IF EXISTS (
        SELECT FROM pg_roles
        WHERE rolname IN ('mor26_acceptance_runtime', 'mor26_acceptance_authorizer')
          AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'MOR-26: dedicated ledger groups have unsafe role attributes';
    END IF;
END
$$;

REVOKE ALL ON SCHEMA mor26_private
    FROM mor26_acceptance_runtime, mor26_acceptance_authorizer;
REVOKE ALL ON ALL TABLES IN SCHEMA mor26_private
    FROM mor26_acceptance_runtime, mor26_acceptance_authorizer;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA mor26_private
    FROM mor26_acceptance_runtime, mor26_acceptance_authorizer;
-- Table-level revocation does not remove pre-existing column-level grants.
REVOKE ALL (acquisition_id, budget_id, schema_version, budget_sha256,
    maximum_total_physical_attempts, provider_ceilings_json, created_at)
    ON mor26_private.authorizations
    FROM mor26_acceptance_runtime, mor26_acceptance_authorizer;
REVOKE ALL (acquisition_id, budget_id, seq, attempt_id, provider, purpose, status,
    outcome, http_status, reserved_at, completed_at, global_count_after, provider_count_after,
    workflow_run_id, run_attempt)
    ON mor26_private.attempts
    FROM mor26_acceptance_runtime, mor26_acceptance_authorizer;
REVOKE ALL (id, acquisition_id, budget_id, provider, purpose, reason, refused_at,
    global_count, provider_count, workflow_run_id, run_attempt) ON mor26_private.refusals
    FROM mor26_acceptance_runtime, mor26_acceptance_authorizer;
REVOKE ALL (acquisition_id, budget_id, contender, reached_at)
    ON mor26_private.rendezvous
    FROM mor26_acceptance_runtime, mor26_acceptance_authorizer;

GRANT USAGE ON SCHEMA mor26_private
    TO mor26_acceptance_runtime, mor26_acceptance_authorizer;
GRANT SELECT ON mor26_private.authorizations, mor26_private.attempts,
    mor26_private.refusals, mor26_private.rendezvous TO mor26_acceptance_runtime;
-- SELECT ... FOR UPDATE needs an UPDATE privilege and policy. The policy
-- allows locking but forbids producing an updated authorization row.
GRANT UPDATE (acquisition_id) ON mor26_private.authorizations TO mor26_acceptance_runtime;
GRANT INSERT ON mor26_private.attempts, mor26_private.refusals,
    mor26_private.rendezvous TO mor26_acceptance_runtime;
GRANT UPDATE (status, outcome, http_status, completed_at)
    ON mor26_private.attempts TO mor26_acceptance_runtime;
GRANT USAGE ON SEQUENCE mor26_private.refusals_id_seq TO mor26_acceptance_runtime;
GRANT INSERT (acquisition_id, budget_id, schema_version, budget_sha256,
    maximum_total_physical_attempts, provider_ceilings_json)
    ON mor26_private.authorizations TO mor26_acceptance_authorizer;
-- The seed's ON CONFLICT key lookup needs these two columns, not all approvals.
GRANT SELECT (acquisition_id, budget_id)
    ON mor26_private.authorizations TO mor26_acceptance_authorizer;

DROP POLICY IF EXISTS mor26_runtime_read_authorizations ON mor26_private.authorizations;
CREATE POLICY mor26_runtime_read_authorizations ON mor26_private.authorizations
    FOR SELECT TO mor26_acceptance_runtime USING (true);
DROP POLICY IF EXISTS mor26_runtime_lock_authorizations ON mor26_private.authorizations;
CREATE POLICY mor26_runtime_lock_authorizations ON mor26_private.authorizations
    FOR UPDATE TO mor26_acceptance_runtime USING (true) WITH CHECK (false);
DROP POLICY IF EXISTS mor26_authorizer_insert ON mor26_private.authorizations;
CREATE POLICY mor26_authorizer_insert ON mor26_private.authorizations
    FOR INSERT TO mor26_acceptance_authorizer WITH CHECK (true);
DROP POLICY IF EXISTS mor26_authorizer_read_keys ON mor26_private.authorizations;
CREATE POLICY mor26_authorizer_read_keys ON mor26_private.authorizations
    FOR SELECT TO mor26_acceptance_authorizer USING (true);

DROP POLICY IF EXISTS mor26_runtime_read_attempts ON mor26_private.attempts;
CREATE POLICY mor26_runtime_read_attempts ON mor26_private.attempts
    FOR SELECT TO mor26_acceptance_runtime USING (true);
DROP POLICY IF EXISTS mor26_runtime_reserve ON mor26_private.attempts;
CREATE POLICY mor26_runtime_reserve ON mor26_private.attempts
    FOR INSERT TO mor26_acceptance_runtime WITH CHECK (
        status = 'reserved' AND outcome IS NULL
        AND http_status IS NULL AND completed_at IS NULL
    );
DROP POLICY IF EXISTS mor26_runtime_complete ON mor26_private.attempts;
CREATE POLICY mor26_runtime_complete ON mor26_private.attempts
    FOR UPDATE TO mor26_acceptance_runtime USING (status = 'reserved')
    WITH CHECK (status = 'completed' AND outcome IS NOT NULL AND completed_at IS NOT NULL);

DROP POLICY IF EXISTS mor26_runtime_read_refusals ON mor26_private.refusals;
CREATE POLICY mor26_runtime_read_refusals ON mor26_private.refusals
    FOR SELECT TO mor26_acceptance_runtime USING (true);
DROP POLICY IF EXISTS mor26_runtime_record_refusal ON mor26_private.refusals;
CREATE POLICY mor26_runtime_record_refusal ON mor26_private.refusals
    FOR INSERT TO mor26_acceptance_runtime WITH CHECK (true);
DROP POLICY IF EXISTS mor26_runtime_read_rendezvous ON mor26_private.rendezvous;
CREATE POLICY mor26_runtime_read_rendezvous ON mor26_private.rendezvous
    FOR SELECT TO mor26_acceptance_runtime USING (true);
DROP POLICY IF EXISTS mor26_runtime_record_rendezvous ON mor26_private.rendezvous;
CREATE POLICY mor26_runtime_record_rendezvous ON mor26_private.rendezvous
    FOR INSERT TO mor26_acceptance_runtime WITH CHECK (true);
