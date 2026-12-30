-- Additive migration: apply to target only. Safe to run again on v0.1 volumes.
BEGIN;
CREATE SCHEMA IF NOT EXISTS ops;
CREATE TABLE IF NOT EXISTS ops.investigation_requests (
    request_key text PRIMARY KEY CHECK (request_key ~ '^[0-9a-f]{64}$'),
    transaction_id uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('PAYMENT_FAILED', 'RECONCILIATION_MISMATCH')),
    evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
    first_run_id bigint NOT NULL REFERENCES ingest.reconciliation_runs(run_id),
    state text NOT NULL DEFAULT 'PENDING' CHECK (state = 'PENDING'),
    queued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (evidence->>'transaction_id' IS NOT NULL AND evidence->>'transaction_id' = transaction_id::text),
    CHECK (evidence->>'kind' IS NOT NULL AND evidence->>'kind' = kind)
);
CREATE INDEX IF NOT EXISTS investigation_pending_idx
    ON ops.investigation_requests (state, queued_at, request_key);
COMMIT;
