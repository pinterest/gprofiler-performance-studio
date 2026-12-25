#
# Copyright (C) 2023 Intel Corporation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""How an opportunity moves through the stations, and what keeps it from moving.

Every test drives the pipeline the way its callers do (a run comes in, the verifier answers, a
person decides) and reads the result off the ledger.
"""

import pytest
from backend.opportunities import ledger, views
from backend.opportunities.pipeline import Conflict, Forbidden, Invalid, NotFound
from backend.opportunities.policy import PolicyError
from opportunity_support import (
    accept,
    answered,
    applying,
    events_of,
    finding,
    following,
    frozen,
    make_pipeline,
    policy_data,
    resized,
    run_payload,
    verify_all,
)

RANKER_RULES = {"G1.1": {"status": "vetted", "vetted_by": "expert-a", "level": "L1"}}
G1_AT_L1 = {
    "serving-headroom": {
        rule: {"status": "vetted", "vetted_by": "expert-a", "level": "L1"}
        for rule in ("G1.1", "G1.4", "G1.6")  # what a cluster off the path rests on: its class and its factors
    }
}


def cold_clusters(names, owner="team-x", usd=100_000):
    """Evidence and findings for clusters that are off the path and run cold: $60,000 a year each at $100,000."""
    bundle = {"windows": {"traces": "2026-12-14/2026-12-20"}, "surfaces": ["home"], "clusters": {}, "calls": []}
    findings = []
    for name in names:
        bundle["clusters"][name] = {
            "owner": owner,
            "traced": "server_spans",
            "path_share_pct": {"home": 2},
            "outside_wait_pct": 0,
            "profile": {"status": "ok", "type": "cpu", "env": "prod"},
            "utilization": {
                "cpu_avg_pct": 18,
                "cpu_p95_pct": 30,
                "mem_p95_pct": 55,
                "disk_p95_pct": 12,
                "disk_busy_p95_pct": 6,
                "holds_shard": False,
                "hosts": 10,
                "usd_per_year": usd,
            },
        }
        findings.append(
            finding(
                "g1-ranker",
                id=f"g1-{name}",
                owner=owner,
                clusters=[name],
                size={"kind": "counted", "usd_per_year": int(usd * 0.6), "basis": "60% of hosts"},
            )
        )
    return bundle, findings


def build_record(pipeline, accepted, rejected=0):
    """Give rules G1.1, G1.4 and G1.6 a history of expert verdicts, the way they would earn it."""
    names = [f"past-{i}" for i in range(accepted + rejected)]
    bundle, findings = cold_clusters(names, owner="team-past")
    pipeline.ingest_run(run_payload(findings, bundle, scope="history"), "analyzer")
    verify_all(pipeline)
    for i, name in enumerate(names):
        row = pipeline.book.get(f"g1-{name}")
        verdict = ledger.ACCEPTED if i < accepted else ledger.REJECTED
        pipeline.record_verdict(row["opportunity_id"], row["last_run_id"], verdict, "does not hold", "expert-a")


# ---------------------------------------------------------------- L0: everything waits for an expert


def test_at_l0_a_supported_finding_waits_for_an_expert_and_gets_a_ticket_only_after_one_accepts(book, clock, jira):
    pipeline = make_pipeline(book, clock, ticket_client=jira)
    pipeline.ingest_run(run_payload(), "analyzer")

    verify_all(pipeline, "supported", 0.99)

    assert {row["opportunity_id"] for row in book.list([ledger.GATED])} == set(applying())
    assert jira.issues == {}

    accept(pipeline, "g1-ranker")

    row = book.get("g1-ranker")
    assert (row["status"], row["ticket_key"]) == (ledger.TICKETED, "RANK-1")
    assert row["expert"]["by"] == "expert-a"
    assert list(jira.issues) == ["RANK-1"]


def test_a_finding_waits_for_the_verifier_before_it_can_reach_an_expert(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")

    with pytest.raises(Conflict, match="not waiting for an expert"):
        accept(pipeline, "g1-ranker")

    assert book.get("g1-ranker")["status"] == ledger.CHECKED


def test_a_refuted_finding_never_becomes_a_ticket(book, clock, jira):
    pipeline = make_pipeline(book, clock, ticket_client=jira)
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")

    verify_all(pipeline, "refuted", 0.95)

    assert book.get("g1-ranker")["status"] == ledger.REFUTED
    with pytest.raises(Conflict):
        accept(pipeline, "g1-ranker")
    pipeline.advance()
    assert jira.issues == {}


def test_a_rejection_needs_a_reason(book, clock):
    pipeline = make_pipeline(book, clock)
    run_id = pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")["run_id"]
    verify_all(pipeline)

    with pytest.raises(Invalid, match="reason"):
        pipeline.record_verdict("g1-ranker", run_id, ledger.REJECTED, "  ", "expert-a")
    assert book.get("g1-ranker")["status"] == ledger.GATED

    pipeline.record_verdict("g1-ranker", run_id, ledger.REJECTED, "the floor is set by a launch next month", "expert-a")
    assert book.get("g1-ranker")["status"] == ledger.REJECTED


def test_the_verifier_answers_for_the_evidence_it_read_and_once(book, clock):
    pipeline = make_pipeline(book, clock)
    first = pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")["run_id"]
    second = pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")["run_id"]

    with pytest.raises(Conflict, match="newer evidence"):
        pipeline.record_verification("g1-ranker", first, "supported", 0.9, "ok", None, "verifier")
    pipeline.record_verification("g1-ranker", second, "supported", 0.9, "ok", None, "verifier")
    with pytest.raises(Conflict, match="not waiting for the verifier"):
        pipeline.record_verification("g1-ranker", second, "refuted", 0.9, "changed my mind", None, "verifier")

    assert book.get("g1-ranker")["verification"]["verdict"] == "supported"


@pytest.mark.parametrize(
    "verdict, confidence, conflicts_with, message",
    [
        ("probably", 0.9, None, "verdict"),
        ("supported", 1.5, None, "confidence"),
        ("conflicting", 0.9, None, "names the findings"),
        ("conflicting", 0.9, ["g9-nothing"], "not on the ledger"),
    ],
)
def test_a_verdict_the_gate_cannot_read_is_refused(verdict, confidence, conflicts_with, message, book, clock):
    pipeline = make_pipeline(book, clock)
    run_id = pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")["run_id"]

    with pytest.raises(Invalid, match=message):
        pipeline.record_verification("g1-ranker", run_id, verdict, confidence, "note", conflicts_with, "verifier")

    assert book.get("g1-ranker")["status"] == ledger.CHECKED


def test_an_expert_cannot_vet_evidence_that_was_replaced_while_they_were_reading(book, clock):
    pipeline = make_pipeline(book, clock)
    seen = pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")["run_id"]
    verify_all(pipeline)
    # A new run lands and the finding is verified again, so it is back in the queue with new evidence.
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")
    verify_all(pipeline)
    assert book.get("g1-ranker")["status"] == ledger.GATED

    with pytest.raises(Conflict, match="newer evidence"):
        pipeline.record_verdict("g1-ranker", seen, ledger.ACCEPTED, None, "expert-a")

    assert book.get("g1-ranker")["status"] == ledger.GATED


def test_only_the_people_the_policy_file_names_may_vet_or_prioritize(book, clock):
    pipeline = make_pipeline(book, clock, policy=policy_data(experts=["expert-a"], leaders=["leader-a"]))
    run_id = pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")["run_id"]
    verify_all(pipeline)

    with pytest.raises(Forbidden):
        pipeline.record_verdict("g1-ranker", run_id, ledger.ACCEPTED, None, "someone-else")
    with pytest.raises(Forbidden):
        pipeline.set_priority("g1-ranker", "pursue", None, "expert-a")

    assert book.get("g1-ranker")["status"] == ledger.GATED
    assert pipeline.set_priority("g1-ranker", "pursue", "Q1 goal", "leader-a")["priority"] == "pursue"
    assert pipeline.record_verdict("g1-ranker", run_id, ledger.ACCEPTED, None, "expert-a")["status"] == ledger.ACCEPTED


def test_an_unknown_opportunity_is_not_found(book, clock):
    pipeline = make_pipeline(book, clock)
    with pytest.raises(NotFound):
        pipeline.decline("g1-nothing", "no", "owner")


def test_nothing_moves_while_the_policy_file_cannot_be_read(book, clock):
    def broken():
        raise PolicyError("the policy file is not valid JSON")

    pipeline = make_pipeline(book, clock)
    pipeline.load_policy = broken

    with pytest.raises(PolicyError):
        pipeline.ingest_run(run_payload(), "analyzer")

    assert book.list() == [] and book.list_runs() == []


# ---------------------------------------------------------------- what the factors of a rule add up to


@pytest.mark.parametrize(
    "finding_id, status",
    [
        ("g1-kv-cache", ledger.NOT_CONCLUDED),  # nothing says how many of its hosts are spare replicas
        ("g2-feed-api-compression", ledger.NOT_CONCLUDED),  # nothing says what its data costs to move
        ("g1-upload-spool", ledger.DOES_NOT_APPLY),  # its disks could not take the load of fewer hosts
        ("g1-ranker-compression", ledger.NOT_CONCLUDED),  # the same, for CPU that would save cost only
        ("g2-search-root-compression", ledger.DOES_NOT_APPLY),  # the data would cost more to move than the CPU
    ],
)
def test_a_finding_whose_rule_is_open_or_does_not_apply_reaches_no_verifier_no_expert_and_no_ticket(
    finding_id, status, book, clock, jira
):
    pipeline = make_pipeline(book, clock, ticket_client=jira)
    pipeline.ticket_settings = pipeline.ticket_settings._replace(default_project="EFF")
    run_id = pipeline.ingest_run(run_payload([finding(finding_id, blocked_by=[], unlocks=[])]), "analyzer")["run_id"]

    assert book.get(finding_id)["status"] == status
    assert views.pending_verification(book, pipeline.load_policy(), limit=10)["pending"] == []
    with pytest.raises(Conflict, match="not waiting for the verifier"):
        pipeline.record_verification(finding_id, run_id, "supported", 0.99, "looks right", None, "verifier")
    with pytest.raises(Conflict, match="not waiting for an expert"):
        accept(pipeline, finding_id)
    pipeline.advance()

    row = book.get(finding_id)
    assert (row["status"], row["usd_per_year"], row["ticket_key"]) == (status, None, None)
    assert jira.issues == {}
    assert views.vetting(book)["queue"] == []
    assert views.my_services(book, None)["rows"] == []


def test_evidence_that_answers_the_open_factor_concludes_the_finding_one_way_or_the_other(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload([finding("g1-kv-cache")]), "analyzer")
    assert book.get("g1-kv-cache")["status"] == ledger.NOT_CONCLUDED

    # The deep dive brings back that a quarter of the hosts are replicas the data does not need. CPU alone
    # would free 72% of a cluster that costs $800,000 a year; the replicas allow a quarter of it.
    spare = resized(frozen("bundle.json"), "kv-cache", spare_replica_pct=25)
    applies = answered(finding("g1-kv-cache"), shard="clear")
    applies.update(when="now", size={"kind": "upper_bound", "usd_per_year": 200_000, "basis": "25% are spare replicas"})
    pipeline.ingest_run(run_payload([applies], spare), "analyzer")

    row = book.get("g1-kv-cache")
    assert (row["status"], row["size_kind"], row["usd_per_year"]) == (ledger.CHECKED, "upper_bound", 200_000)

    # Later the data needs every replica again.
    none_spare = resized(frozen("bundle.json"), "kv-cache", spare_replica_pct=0)
    pipeline.ingest_run(run_payload([following(finding("g1-kv-cache"), shard="blocks")], none_spare), "analyzer")

    row = book.get("g1-kv-cache")
    assert (row["status"], row["size_kind"], row["usd_per_year"]) == (ledger.DOES_NOT_APPLY, "not_sized", None)


def test_a_finding_cannot_clear_a_factor_the_evidence_leaves_open_or_size_past_what_the_evidence_allows(book, clock):
    pipeline = make_pipeline(book, clock)
    waved_through = answered(finding("g1-kv-cache"), shard="clear")
    waved_through.update(when="now", size={"kind": "upper_bound", "usd_per_year": 576_000, "basis": "72% by CPU"})

    pipeline.ingest_run(run_payload([waved_through]), "analyzer")

    row = book.get("g1-kv-cache")
    assert row["status"] == ledger.CHECK_FAILED
    assert "factors.shard: says clear, the evidence gives not_checked" in " ".join(row["check_result"]["problems"])

    # With a quarter of the hosts spare, the factor is clear, and the size is held to that quarter.
    spare = resized(frozen("bundle.json"), "kv-cache", spare_replica_pct=25)
    pipeline.ingest_run(run_payload([waved_through], spare), "analyzer")

    row = book.get("g1-kv-cache")
    assert row["status"] == ledger.CHECK_FAILED
    assert "the evidence gives $200,000" in " ".join(row["check_result"]["problems"])


def test_an_experts_no_stands_when_later_evidence_says_the_rule_does_not_apply(book, clock):
    pipeline = make_pipeline(book, clock)
    run_id = pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")["run_id"]
    verify_all(pipeline)
    pipeline.record_verdict("g1-ranker", run_id, ledger.REJECTED, "held for a launch", "expert-a")
    # ranker's disks are now busy 40% of the time: 100% with the 60% of hosts its CPU could spare gone.
    busy = resized(frozen("bundle.json"), "ranker", disk_busy_p95_pct=40)

    pipeline.ingest_run(run_payload([following(finding("g1-ranker"), disk_io="blocks")], busy), "analyzer")

    row = book.get("g1-ranker")
    assert (row["status"], row["usd_per_year"]) == (ledger.REJECTED, 900_000)
    assert row["expert"]["reason"] == "held for a launch"
    assert ledger.EV_RERAISED not in events_of(book, "g1-ranker")


def test_an_accepted_finding_gets_no_ticket_once_later_evidence_says_the_rule_does_not_apply(book, clock, jira):
    pipeline = make_pipeline(book, clock, ticket_client=jira)
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")
    verify_all(pipeline)
    jira.down = True  # so it is accepted and still waits for its ticket
    accept(pipeline, "g1-ranker")
    assert (book.get("g1-ranker")["status"], jira.issues) == (ledger.ACCEPTED, {})
    busy = resized(frozen("bundle.json"), "ranker", disk_busy_p95_pct=40)

    pipeline.ingest_run(run_payload([following(finding("g1-ranker"), disk_io="blocks")], busy), "analyzer")
    jira.down = False
    clock.advance(minutes=10)
    pipeline.advance()

    assert book.get("g1-ranker")["status"] == ledger.DOES_NOT_APPLY
    assert jira.issues == {}


# ---------------------------------------------------------------- L1: a rule earns the right to skip the expert

L1_POLICY = policy_data(rules=G1_AT_L1)


def _new_cold_cluster(pipeline, confidence=0.9, verdict="supported", conflicts_with=None):
    bundle, findings = cold_clusters(["fresh"])
    run_id = pipeline.ingest_run(run_payload(findings, bundle, scope="fresh"), "analyzer")["run_id"]
    pipeline.record_verification("g1-fresh", run_id, verdict, confidence, "checked", conflicts_with, "verifier")
    return pipeline.book.get("g1-fresh")


def test_a_vetted_rule_with_a_record_gets_its_findings_ticketed_without_waiting(book, clock, jira):
    pipeline = make_pipeline(book, clock, policy=L1_POLICY, ticket_client=jira)
    build_record(pipeline, accepted=10)
    tickets_before = len(jira.issues)

    row = _new_cold_cluster(pipeline)

    assert row["gate"]["level"] == "L1"
    assert row["expert"] is None
    assert row["status"] == ledger.ACCEPTED  # no project is configured for team-x, so it waits for one
    assert len(jira.issues) == tickets_before


def test_l1_in_the_policy_file_is_not_enough_without_the_record(book, clock):
    pipeline = make_pipeline(book, clock, policy=L1_POLICY)
    build_record(pipeline, accepted=9)

    row = _new_cold_cluster(pipeline)

    assert row["status"] == ledger.GATED
    assert any("9 expert verdicts" in reason for reason in row["gate"]["reasons"])


def test_a_rule_whose_findings_experts_keep_rejecting_falls_back_to_expert_review(book, clock):
    pipeline = make_pipeline(book, clock, policy=L1_POLICY)
    build_record(pipeline, accepted=10, rejected=2)  # 83% accepted, under the 90% bar

    assert _new_cold_cluster(pipeline)["status"] == ledger.GATED


@pytest.mark.parametrize(
    "confidence, verdict, conflicts_with, reason",
    [
        (0.79, "supported", None, "confidence 79%"),
        (0.95, "conflicting", ["g1-past-0"], "another analyzer"),
    ],
)
def test_at_l1_a_doubt_from_the_verifier_still_sends_the_finding_to_an_expert(
    confidence, verdict, conflicts_with, reason, book, clock
):
    pipeline = make_pipeline(book, clock, policy=L1_POLICY)
    build_record(pipeline, accepted=10)

    row = _new_cold_cluster(pipeline, confidence, verdict, conflicts_with)

    assert row["status"] == ledger.GATED
    assert any(reason in r for r in row["gate"]["reasons"])


def test_at_l1_a_finding_stays_with_the_expert_if_any_rule_behind_it_is_not_there_or_the_profile_stands_in(book, clock):
    policy = policy_data(
        rules={
            "serving-headroom": {
                **G1_AT_L1["serving-headroom"],
                "G1.2": {"status": "vetted", "vetted_by": "expert-a", "level": "L1"},
            }
        }
    )
    pipeline = make_pipeline(book, clock, policy=policy)
    build_record(pipeline, accepted=10)  # G1.1, G1.4 and G1.6 have a record; G1.2 has none
    run_id = pipeline.ingest_run(run_payload([finding("g1-notif-worker")]), "analyzer")["run_id"]

    pipeline.record_verification("g1-notif-worker", run_id, "supported", 0.95, "checked", None, "verifier")

    row = book.get("g1-notif-worker")
    assert row["status"] == ledger.GATED
    reasons = " | ".join(row["gate"]["reasons"])
    assert "G1.2 has 0 expert verdicts" in reasons
    assert "stands in for prod" in reasons


def test_an_expert_who_rejects_a_sampled_l1_finding_takes_it_back_and_tells_the_ticket(book, clock, jira):
    policy = policy_data(rules=G1_AT_L1, l1={"min_verdicts": 10, "min_accept_rate": 0.9, "expert_sample_pct": 100})
    pipeline = make_pipeline(book, clock, policy=policy, ticket_client=jira)
    pipeline.ticket_settings = pipeline.ticket_settings._replace(default_project="EFF")
    build_record(pipeline, accepted=10)
    row = _new_cold_cluster(pipeline)
    assert row["status"] == ledger.TICKETED and row["gate"]["sample"] is True
    assert [r["id"] for r in views.vetting(book)["sample"]] == ["g1-fresh"]

    pipeline.record_verdict("g1-fresh", row["last_run_id"], ledger.REJECTED, "the tier is being retired", "expert-b")

    assert book.get("g1-fresh")["status"] == ledger.REJECTED
    assert "the tier is being retired" in jira.issues[row["ticket_key"]]["comments"][-1]
    assert views.vetting(book)["sample"] == []


# ---------------------------------------------------------------- the next run


def test_a_new_run_replaces_what_nobody_decided_on_and_restarts_its_checks(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")
    verify_all(pipeline)
    pipeline.set_priority("g1-ranker", "pursue", None, "leader-a")
    bigger = resized(frozen("bundle.json"), "ranker", usd_per_year=2_000_000)
    size = {"kind": "counted", "usd_per_year": 1_200_000, "basis": "60% of hosts"}

    second = pipeline.ingest_run(run_payload([finding("g1-ranker", size=size)], bigger), "analyzer")["run_id"]

    row = book.get("g1-ranker")
    assert (row["status"], row["last_run_id"], row["usd_per_year"]) == (ledger.CHECKED, second, 1_200_000)
    assert row["verification"] is None and row["gate"] is None
    assert row["priority"] == "pursue"  # what a leader chose stays


@pytest.mark.parametrize(
    "new_cost, new_size, raised_again",
    [
        (1_700_000, 1_020_000, False),  # 13% larger: not raised again
        (2_000_000, 1_200_000, True),  # 33% larger
        (1_000_000, 600_000, True),  # 33% smaller
    ],
)
def test_a_rejected_opportunity_is_raised_again_only_when_its_size_changes_by_a_quarter(
    new_cost, new_size, raised_again, book, clock
):
    pipeline = make_pipeline(book, clock)
    run_id = pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")["run_id"]
    verify_all(pipeline)
    pipeline.record_verdict("g1-ranker", run_id, ledger.REJECTED, "not worth the risk at this size", "expert-a")
    bundle = resized(frozen("bundle.json"), "ranker", usd_per_year=new_cost)
    size = {"kind": "counted", "usd_per_year": new_size, "basis": "60% of hosts"}

    pipeline.ingest_run(run_payload([finding("g1-ranker", size=size)], bundle), "analyzer")

    row = book.get("g1-ranker")
    if raised_again:
        assert (row["status"], row["usd_per_year"], row["expert"]) == (ledger.CHECKED, new_size, None)
        assert ledger.EV_RERAISED in events_of(book, "g1-ranker")
    else:
        assert (row["status"], row["usd_per_year"]) == (ledger.REJECTED, 900_000)
        assert row["expert"]["reason"] == "not worth the risk at this size"


def test_a_verdict_stays_on_the_rules_record_after_the_finding_is_raised_again(book, clock):
    pipeline = make_pipeline(book, clock)
    run_id = pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")["run_id"]
    verify_all(pipeline)
    pipeline.record_verdict("g1-ranker", run_id, ledger.REJECTED, "not at this size", "expert-a")
    bundle = resized(frozen("bundle.json"), "ranker", usd_per_year=2_000_000)
    size = {"kind": "counted", "usd_per_year": 1_200_000, "basis": "60% of hosts"}
    pipeline.ingest_run(run_payload([finding("g1-ranker", size=size)], bundle), "analyzer")
    verify_all(pipeline)
    accept(pipeline, "g1-ranker")

    record = next(line for line in views.rules(book, pipeline.load_policy()) if line["rule"] == "G1.1")

    assert (record["accepted"], record["rejected"], record["accept_rate"]) == (1, 1, 0.5)


def test_a_finding_the_next_run_no_longer_reports_is_withdrawn(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload([finding("g1-ranker"), finding("g2-search-root")]), "analyzer")
    verify_all(pipeline)

    # Another scope's run says nothing about this one's findings.
    pipeline.ingest_run(run_payload([finding("g2-search-root")], scope="search only"), "analyzer")
    assert book.get("g1-ranker")["status"] == ledger.GATED

    # The same scope looks at ranker again and finds nothing to report.
    summary = pipeline.ingest_run(run_payload([finding("g2-search-root")]), "analyzer")

    assert summary["withdrawn"] == ["g1-ranker"]
    assert book.get("g1-ranker")["status"] == ledger.WITHDRAWN
    with pytest.raises(Conflict):
        accept(pipeline, "g1-ranker")


def test_a_run_that_did_not_look_at_a_cluster_withdraws_nothing_about_it(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")
    without_ranker = frozen("bundle.json")
    del without_ranker["clusters"]["ranker"]

    pipeline.ingest_run(run_payload([], without_ranker), "analyzer")

    assert book.get("g1-ranker")["status"] == ledger.CHECKED
