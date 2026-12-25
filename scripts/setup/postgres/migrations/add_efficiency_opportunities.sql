--
-- Migration: efficiency opportunity ledger
-- Purpose: one row per efficiency opportunity, with its history and the analysis runs behind it.
--
-- The ledger is the only thing the opportunity stations share. Analyzers propose rows, code checks
-- and a verifier agent test them, a gate routes them, people vet them, and a ticket workflow hands
-- them to the owning project (see docs/EFFICIENCY_OPPORTUNITIES.md). Each station reads rows in one
-- status and writes its result back, so the tables hold plain state and no station logic.
--
-- Safe to re-run: every statement is IF NOT EXISTS, and the list of statuses is dropped and added again.
--

-- One analysis run: the evidence file every analyzer read, and the findings they reported from it.
CREATE TABLE IF NOT EXISTS EfficiencyRuns (
    ID bigserial PRIMARY KEY,
    run_id uuid NOT NULL UNIQUE,
    scope text NOT NULL DEFAULT 'all',
    -- the analyzer family and its version, e.g. {"family": "serving-headroom", "version": "0.1.0"}
    analyzers jsonb NOT NULL DEFAULT '{}'::jsonb,
    -- the evidence file (time windows, clusters, calls); large raw data stays outside, by path
    bundle jsonb NOT NULL,
    -- the well-formed findings as reported, by opportunity id; the fix check reads later runs from here
    findings jsonb NOT NULL DEFAULT '{}'::jsonb,
    -- notes, coverage, reported and recomputed totals, malformed findings, clusters covered
    result_meta jsonb NOT NULL DEFAULT '{}'::jsonb,
    submitted_by text NOT NULL,
    created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_efficiencyruns_created_at ON EfficiencyRuns (created_at DESC);

-- One row per opportunity. opportunity_id is stable across runs (for example g1-<cluster>), so a
-- finding that comes back next week updates its row instead of adding one.
CREATE TABLE IF NOT EXISTS EfficiencyOpportunities (
    ID bigserial PRIMARY KEY,
    opportunity_id text NOT NULL UNIQUE,
    analyzer text NOT NULL,
    analyzer_version text NULL,
    group_name text NOT NULL,
    rules text[] NOT NULL,
    rule_status text NOT NULL DEFAULT 'draft' CHECK (rule_status IN ('draft', 'vetted')),
    owner text NOT NULL,
    clusters text[] NOT NULL,
    -- the analyzer's finding as submitted: finding, ask, when, size, confidence label, evidence
    finding jsonb NOT NULL,
    size_kind text NOT NULL,
    usd_per_year bigint NULL,
    status text NOT NULL,      -- one of the statuses listed under the table
    first_run_id uuid NOT NULL,
    last_run_id uuid NOT NULL,
    first_seen_at timestamp NOT NULL,
    last_seen_at timestamp NOT NULL,
    check_result jsonb NULL,   -- station 3: recompute check
    verification jsonb NULL,   -- station 4: verifier verdict and confidence
    gate jsonb NULL,           -- station 5: level, route and reasons
    priority text NULL CHECK (priority IN ('pursue', 'later')),
    priority_detail jsonb NULL,
    expert jsonb NULL,         -- expert verdict, reason, who and when
    ticket jsonb NULL,         -- station 6: ticket key, status and the size it was filed at
    ticket_key text NULL,
    owner_response jsonb NULL,
    fix jsonb NULL,            -- station 7: resolved, partly resolved or still open
    outcome jsonb NULL,        -- station 8: realized size against the prediction
    created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- The statuses a row can be in. A statement of its own, so a database made before a status was
-- added gets the new list when this file runs again.
ALTER TABLE EfficiencyOpportunities DROP CONSTRAINT IF EXISTS efficiencyopportunities_status_check;
ALTER TABLE EfficiencyOpportunities ADD CONSTRAINT efficiencyopportunities_status_check CHECK (status IN (
    'proposed', 'check_failed', 'checked', 'not_concluded', 'does_not_apply', 'verified', 'refuted',
    'gated', 'accepted', 'rejected', 'ticketed', 'declined', 'fixed', 'measured', 'withdrawn'));

CREATE INDEX IF NOT EXISTS idx_efficiencyopportunities_status ON EfficiencyOpportunities (status);
CREATE INDEX IF NOT EXISTS idx_efficiencyopportunities_owner ON EfficiencyOpportunities (owner);
-- One ticket per opportunity, and one opportunity per ticket.
CREATE UNIQUE INDEX IF NOT EXISTS idx_efficiencyopportunities_ticket_key
    ON EfficiencyOpportunities (ticket_key) WHERE ticket_key IS NOT NULL;

-- Append-only history: which station or person moved a row, and why.
CREATE TABLE IF NOT EXISTS EfficiencyOpportunityEvents (
    ID bigserial PRIMARY KEY,
    opportunity_id text NOT NULL
        CONSTRAINT fk_efficiency_event_opportunity REFERENCES EfficiencyOpportunities (opportunity_id) ON DELETE CASCADE,
    event text NOT NULL,
    actor text NOT NULL,
    run_id uuid NULL,
    detail jsonb NULL,
    created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_efficiencyopportunityevents_opportunity
    ON EfficiencyOpportunityEvents (opportunity_id, ID);
CREATE INDEX IF NOT EXISTS idx_efficiencyopportunityevents_event
    ON EfficiencyOpportunityEvents (event, ID);

-- Short leases, so two backend workers do not file tickets for one owner at the same time.
-- A lease that is not released (a crash) ends on its own at expires_at.
CREATE TABLE IF NOT EXISTS EfficiencyLeases (
    name text PRIMARY KEY,
    token text NOT NULL,
    expires_at timestamp NOT NULL
);
