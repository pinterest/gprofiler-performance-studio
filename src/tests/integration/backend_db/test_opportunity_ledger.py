"""
Integration tests for the Postgres opportunity ledger
(scripts/setup/postgres/migrations/add_efficiency_opportunities.sql,
gprofiler_dev/postgres/opportunity_ledger.py).

The fast tests in tests/spec/backend/opportunities run the stations on a ledger held in memory.
These run the same ledger contract, and one opportunity from its first run to its measured
outcome, on Postgres, so what the fast tests show holds for the ledger production uses.

Each test works in a private copy of the ledger tables, placed first on the search_path, so it
neither sees nor moves rows that are already in the database. Needs only Postgres with the schema
loaded (no backend):

    cd src && python -m pytest tests/integration/backend_db/test_opportunity_ledger.py -v
"""

import sys
import time
import uuid
from pathlib import Path

import pytest

_SRC_ROOT = Path(__file__).resolve().parents[3]
for _path in (
    _SRC_ROOT / "gprofiler",
    _SRC_ROOT / "gprofiler-dev",
    _SRC_ROOT / "tests" / "spec" / "backend" / "opportunities",
):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import opportunity_ledger_contract as contract  # noqa: E402
from backend.opportunities import ledger, views  # noqa: E402
from opportunity_support import (  # noqa: E402
    FakeTickets,
    accept,
    finding,
    frozen,
    lands,
    make_pipeline,
    resized,
    run_payload,
    verify_all,
)

TABLES = ("EfficiencyRuns", "EfficiencyOpportunities", "EfficiencyOpportunityEvents", "EfficiencyLeases")


@pytest.fixture
def pg_book(pytestconfig, postgres_connection):
    from gprofiler_dev import config
    from gprofiler_dev.postgres.opportunity_ledger import PostgresOpportunityLedger
    from gprofiler_dev.postgres.postgresdb import PostgresDB

    schema = f"opp_test_{uuid.uuid4().hex[:12]}"
    with postgres_connection.cursor() as cur:
        cur.execute(f"CREATE SCHEMA {schema}")
        for table in TABLES:
            cur.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
        cur.execute(
            f"ALTER TABLE {schema}.EfficiencyOpportunityEvents ADD FOREIGN KEY (opportunity_id) "
            f"REFERENCES {schema}.EfficiencyOpportunities (opportunity_id) ON DELETE CASCADE"
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "PG_HOST", pytestconfig.getoption("--postgres-host"))
        patch.setattr(config, "PG_PORT", pytestconfig.getoption("--postgres-port"))
        patch.setattr(config, "PG_USER", pytestconfig.getoption("--postgres-user"))
        patch.setattr(config, "PG_PASSWORD", pytestconfig.getoption("--postgres-password"))
        patch.setattr(config, "PG_DB_NAME", pytestconfig.getoption("--postgres-db"))
        db = PostgresDB()
    db.execute(f"SET search_path = {schema}, public", has_value=False)

    class LedgerInPrivateSchema(PostgresOpportunityLedger):
        @property
        def db(self):
            return db

    try:
        yield LedgerInPrivateSchema()
    finally:
        with db.get_locked_conn() as conn:
            conn.close()
        with postgres_connection.cursor() as cur:
            cur.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.mark.parametrize("case", contract.CASES, ids=lambda case: case.__name__)
def test_postgres_ledger(case, pg_book):
    case(pg_book, time.sleep)


def test_an_opportunity_from_its_first_run_to_its_measured_outcome(pg_book):
    jira = FakeTickets()
    pipeline = make_pipeline(pg_book, ticket_client=jira)

    # A run comes in. Code recomputes every finding; one that does not match the evidence is dropped.
    wrong = finding("g1-kv-cache")
    wrong["size"]["if_it_applies"]["usd_per_year"] = 700_000  # the evidence gives $576,000
    correct = [f for f in frozen("result.json")["opportunities"] if f["id"] != "g1-kv-cache"]
    pipeline.ingest_run(run_payload(correct + [wrong]), "analyzer")
    statuses = {row["opportunity_id"]: row["status"] for row in pg_book.list()}
    assert statuses.pop("g1-kv-cache") == ledger.CHECK_FAILED
    # Twelve apply and go on. Two wait for evidence and two were ruled out: those stay where they are.
    assert statuses == {f["id"]: lands(f["id"]) for f in correct}
    assert sorted(statuses.values()).count(ledger.CHECKED) == 12
    assert sorted(statuses.values()).count(ledger.DOES_NOT_APPLY) == 2

    # The verifier answers, and at L0 everything waits for an expert.
    verify_all(pipeline)
    review = views.program_review(pg_book)
    assert review["totals"]["draft"]["usd_per_year"] == 900_000 + 240_000 + 1_312_000 + 208_000
    assert review["totals"]["vetted"]["usd_per_year"] == 0
    assert jira.issues == {}

    # An expert accepts one. It gets one ticket in its owner's project.
    accept(pipeline, "g1-ranker")
    pipeline.advance()
    row = pg_book.get("g1-ranker")
    assert (row["status"], row["ticket_key"]) == (ledger.TICKETED, "RANK-1")
    assert list(jira.issues) == ["RANK-1"]
    assert views.program_review(pg_book)["totals"]["vetted"]["usd_per_year"] == 900_000

    # The owner fixes it and closes the ticket. The next run no longer reports it.
    jira.close("RANK-1")
    pipeline.sync_tickets()
    assert pg_book.get("g1-ranker")["status"] == ledger.TICKETED
    time.sleep(1.1)  # ledger times are kept to the second; the next run has to be after the close
    after_fix = resized(
        frozen("bundle.json"), "ranker", usd_per_year=660_000, hosts=110, cpu_avg_pct=41, cpu_p95_pct=68
    )
    pipeline.ingest_run(run_payload([f for f in correct if f["id"] != "g1-ranker"], after_fix), "analyzer")

    row = pg_book.get("g1-ranker")
    assert row["status"] == ledger.MEASURED
    assert row["fix"]["result"] == "resolved"
    assert (row["outcome"]["predicted_usd_per_year"], row["outcome"]["realized_usd_per_year"]) == (900_000, 840_000)
    history = [event["event"] for event in pg_book.events("g1-ranker")]
    assert history == [
        ledger.EV_PROPOSED,
        ledger.EV_CHECKED,
        "verdict_supported",
        ledger.EV_GATED,
        ledger.EV_EXPERT_ACCEPTED,
        ledger.EV_TICKET_FILED,
        ledger.EV_TICKET_CLOSED,
        ledger.EV_FIX_RESOLVED,
        ledger.EV_OUTCOME,
    ]
    # The rule behind it has its record: one expert verdict, one ticket, one fix, savings measured.
    record = next(line for line in views.rules(pg_book, pipeline.load_policy()) if line["rule"] == "G1.1")
    assert (record["accepted"], record["tickets"], record["resolved"], record["realized_usd_per_year"]) == (
        1,
        1,
        1,
        840_000,
    )
