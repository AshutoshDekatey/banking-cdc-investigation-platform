-- Target-only additive M3 migration. Preserve all M2 request keys and evidence.
BEGIN;
ALTER TABLE ops.investigation_requests
    ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS lease_token uuid,
    ADD COLUMN IF NOT EXISTS lease_until timestamptz,
    ADD COLUMN IF NOT EXISTS last_error text;
ALTER TABLE ops.investigation_requests
    DROP CONSTRAINT IF EXISTS investigation_requests_state_check,
    DROP CONSTRAINT IF EXISTS investigation_request_lease_check,
    DROP CONSTRAINT IF EXISTS investigation_request_attempts_check;
ALTER TABLE ops.investigation_requests
    ADD CONSTRAINT investigation_requests_state_check
        CHECK (state IN ('PENDING','PROCESSING','REVIEW_REQUIRED','ERROR')),
    ADD CONSTRAINT investigation_request_lease_check
        CHECK ((state = 'PROCESSING' AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
               OR (state <> 'PROCESSING' AND lease_token IS NULL AND lease_until IS NULL)),
    ADD CONSTRAINT investigation_request_attempts_check CHECK (attempts >= 0);
CREATE TABLE IF NOT EXISTS ops.investigation_cases (
    request_key text PRIMARY KEY REFERENCES ops.investigation_requests(request_key),
    case_id uuid NOT NULL UNIQUE,
    report jsonb NOT NULL CHECK (jsonb_typeof(report) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (report->>'request_key' IS NOT NULL AND report->>'request_key' = request_key),
    CHECK (report->>'case_id' IS NOT NULL AND report->>'case_id' = case_id::text),
    CHECK (report->>'human_review' IS NOT NULL AND report->>'human_review' = 'true')
);
COMMIT;
