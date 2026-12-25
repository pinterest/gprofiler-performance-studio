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
"""The recompute check against the frozen test set (station 3).

A change to the rule index or to an analyzer's checks is released only if this file passes: every
correct frozen finding passes the check with the group, the dollars and the conclusion worked out by
hand, and every seeded wrong finding is dropped before a person could see it.

    cd src && python -m pytest tests/spec/backend/opportunities -q
"""

import copy

import pytest
from backend.opportunities import ledger, views
from backend.opportunities.pipeline import Conflict, Invalid
from opportunity_support import (
    COST_ONLY,
    DOES_NOT_APPLY,
    NOT_CONCLUDED,
    answered,
    applying,
    finding,
    following,
    frozen,
    lands,
    make_pipeline,
    resized,
    run_payload,
)

# Worked out by hand from bundle.json: cost x (1 - max(cpu_avg / 60, cpu_p95 / 75)).
BY_HAND = {
    "g1-ranker": ("G1", 900_000),  # 1,500,000 x (1 - 30/75)
    "g1-notif-worker": ("G1", 240_000),  # 600,000 x (1 - 45/75); on the path, but 91% of it waits outside
    # 800,000 x (1 - 21/75). Hosts hold a shard, so it is what the size would be, and nothing adds it up.
    "g1-kv-cache": ("G1", 576_000),
    "g2-feed-api": ("G2", 1_312_000),  # 2,400,000 x (1 - 34/75); 38% of the home request
    "g2-search-root": ("G2", 208_000),  # 1,200,000 x (1 - 62/75)
}

# A cost category's dollars, worked out by hand too: the cluster's cost x the category's share of its CPU.
# Where the rule does not apply there are no dollars to recompute, only the share.
CATEGORIES_BY_HAND = {
    "g2-feed-api-serde": (21, 504_000),  # 21% of 2,400,000
    "g2-feed-api-rpc_framework": (6, 144_000),
    "g2-feed-api-gc": (4, 96_000),
    "g2-feed-api-compression": (3, 72_000),  # what it would be: not concluded
    "g2-search-root-compression": (5, None),  # 5% of 1,200,000 is $60,000 of CPU; the data costs more to move
    # The response does not wait on these clusters, so the same arithmetic gives a cost saving only.
    "g1-ranker-serde": (3, 45_000),  # 3% of 1,500,000
    "g1-ranker-compression": (8, 120_000),  # what it would be: not concluded
    "g1-notif-worker-logging_metrics": (5, 30_000),  # 5% of 600,000, read off a canary profile
}


def test_correct_findings_pass_with_the_group_and_dollars_worked_out_by_hand(book, clock):
    pipeline = make_pipeline(book, clock)

    pipeline.ingest_run(run_payload(), "analyzer")

    rows = {row["opportunity_id"]: row for row in book.list()}
    assert len(rows) == 17
    assert all(row["check_result"]["passed"] for row in rows.values())
    # Each lands where its factors send it.
    assert {name for name, row in rows.items() if row["status"] == ledger.NOT_CONCLUDED} == NOT_CONCLUDED
    assert {name for name, row in rows.items() if row["status"] == ledger.DOES_NOT_APPLY} == DOES_NOT_APPLY
    assert {name for name, row in rows.items() if row["status"] == ledger.CHECKED} == set(applying())
    assert len(applying()) == 12
    assert COST_ONLY <= set(rows) and {rows[name]["finding"]["group"] for name in COST_ONLY} == {"G1"}
    for opportunity_id, (group, usd) in BY_HAND.items():
        recomputed = rows[opportunity_id]["check_result"]["recomputed"]
        assert (recomputed["group"], recomputed["usd_per_year"]) == (group, usd), opportunity_id
    for opportunity_id, (cpu_pct, usd) in CATEGORIES_BY_HAND.items():
        recomputed = rows[opportunity_id]["check_result"]["recomputed"]
        assert (recomputed["category_cpu_pct"], recomputed.get("usd_per_year")) == (cpu_pct, usd), opportunity_id
    # A time saving is bounded by what merging every round could save: 61 ms in all, longest round 12 ms.
    assert rows["g3-feed-api-feature-store"]["check_result"]["recomputed"]["max_ms_off_path"] == 49


@pytest.mark.parametrize(
    "based_on, changes, reason",
    [
        # The headroom of the cluster is not about one category, so it may not cite the rule that is.
        ("g2-feed-api", {"rules": ["G2.2", "G2.7", "G1.4"], "critical_path": "clear"}, "names the cost category"),
        (
            "g2-feed-api-serde",
            {"id": "g2-feed-api-vibes", "category": "vibes"},
            "not a cost category in the rule index",
        ),
        # A known category the profile says nothing about.
        (
            "g2-feed-api-serde",
            {"id": "g2-feed-api-allocation", "category": "allocation"},
            "no CPU share for allocation",
        ),
        ("g2-feed-api-serde", {"rules": ["G2.1", "G1.4"]}, "rests on G2.2"),
        # It is never added to a total, so it has no place in a timing bucket either.
        ("g2-feed-api-serde", {"when": "after_latency_fix"}, "no timing bucket"),
    ],
)
def test_a_cost_category_finding_passes_only_with_a_category_the_profile_shows(based_on, changes, reason, book, clock):
    pipeline = make_pipeline(book, clock)

    # The profile of feed-api in the evidence: serde 21% of CPU, rpc_framework 6, gc 4, compression 1.
    pipeline.ingest_run(run_payload(), "analyzer")
    assert book.get("g2-feed-api-serde")["status"] == ledger.CHECKED

    states = {name: changes.pop(name) for name in list(changes) if name == "critical_path"}
    changed = answered(finding(based_on, **changes), **states)
    others = [f for f in frozen("result.json")["opportunities"] if f["id"] not in (based_on, changed["id"])]
    pipeline.ingest_run(run_payload(others + [changed]), "analyzer")
    row = book.get(changed["id"])
    assert row["status"] == ledger.CHECK_FAILED
    assert any(reason in problem for problem in row["check_result"]["problems"])


def test_where_the_response_waits_decides_whether_cost_category_cpu_is_a_latency_fix_or_cost_only(book, clock):
    pipeline = make_pipeline(book, clock)
    correct = frozen("result.json")["opportunities"]

    # The response waits on feed-api (38% of the home request): its serialization CPU is not cost only.
    as_cost_only = finding(
        "g2-feed-api-serde",
        id="g1-feed-api-serde",
        group="G1",
        rules=["G1.7", "G1.4"],
        classified_by="G1.7",
        unlocks=[],
    )
    as_cost_only["factors"] = [f for f in as_cost_only["factors"] if f["factor"] != "critical_path"]
    # It does not wait on ranker (3% of it): ranker's serialization CPU is no part of a latency fix,
    # not even one that is then ruled out. It is reported once, as a cost saving.
    as_latency_fix = following(
        finding("g1-ranker-serde", id="g2-ranker-serde", group="G2", rules=["G2.2", "G1.4"], classified_by="G2.2"),
        critical_path="blocks",
    )
    others = [f for f in correct if f["id"] not in ("g2-feed-api-serde", "g1-ranker-serde")]

    pipeline.ingest_run(run_payload(others + [as_cost_only, as_latency_fix]), "analyzer")

    for finding_id, reason in (
        ("g1-feed-api-serde", "the response waits on feed-api (G2), so CPU in a cost category there is G2.2"),
        ("g2-ranker-serde", "the evidence puts ranker in G1, not G2; CPU in a cost category there is cost only (G1.7)"),
    ):
        row = book.get(finding_id)
        assert row["status"] == ledger.CHECK_FAILED, finding_id
        assert any(reason in problem for problem in row["check_result"]["problems"]), row["check_result"]["problems"]


@pytest.mark.parametrize("wrong", frozen("wrong_findings.json"), ids=lambda w: w["why_wrong"])
def test_a_wrong_finding_is_dropped_before_anyone_sees_it(wrong, book, clock):
    pipeline = make_pipeline(book, clock)
    submitted = {k: v for k, v in wrong.items() if k != "why_wrong"}
    others = [f for f in frozen("result.json")["opportunities"] if f["id"] != wrong["id"]]

    pipeline.ingest_run(run_payload(others + [submitted]), "analyzer")

    row = book.get(wrong["id"])
    assert row["status"] == ledger.CHECK_FAILED
    assert row["check_result"]["problems"]
    shown = {r["id"] for r in views.program_review(book)["rows"]}
    assert wrong["id"] not in shown
    # It cannot be verified or vetted either: the only way back is a corrected finding in a later run.
    with pytest.raises(Conflict):
        pipeline.record_verification(wrong["id"], row["last_run_id"], "supported", 0.99, "looks fine", None, "verifier")
    with pytest.raises(Conflict):
        pipeline.record_verdict(wrong["id"], row["last_run_id"], ledger.ACCEPTED, None, "expert-a")
    # A wrong finding does not take the right ones down with it.
    assert all(book.get(f["id"])["status"] == lands(f["id"]) for f in others)


@pytest.mark.parametrize(
    "finding_id, cluster, changed, reason",
    [
        ("g1-ranker", "ranker", {"usd_per_year": None}, "dollars need the cluster's cost"),
        # Without the CPU numbers the finding's answer on CPU is no longer the evidence's.
        (
            "g1-ranker",
            "ranker",
            {"cpu_p95_pct": None},
            "factors.cpu_under_target: says clear, the evidence gives not_ch",
        ),
        ("g2-feed-api-serde", "feed-api", {"usd_per_year": None}, "dollars need the cluster's cost"),
        # Memory holds the hosts, so the CPU a fix removes frees none of them.
        ("g2-feed-api-serde", "feed-api", {"mem_p95_pct": 95}, "factors.memory: says clear, the evidence gives blocks"),
    ],
)
def test_dollars_the_evidence_cannot_back_do_not_pass(finding_id, cluster, changed, reason, book, clock):
    pipeline = make_pipeline(book, clock)
    bundle = resized(frozen("bundle.json"), cluster, **changed)

    pipeline.ingest_run(run_payload([finding(finding_id)], bundle), "analyzer")

    row = book.get(finding_id)
    assert row["status"] == ledger.CHECK_FAILED
    assert any(reason in problem for problem in row["check_result"]["problems"])


def test_a_finding_that_is_not_well_formed_never_becomes_a_row_and_counts_as_an_analyzer_error(book, clock):
    pipeline = make_pipeline(book, clock)
    no_evidence = finding("g2-search-root", evidence=[])
    twice = finding("g1-ranker")
    wrong_dollars = finding("g1-notif-worker", size={"kind": "counted", "usd_per_year": 300_000, "basis": "guess"})

    summary = pipeline.ingest_run(
        run_payload([finding("g1-ranker"), twice, no_evidence, "not a finding", wrong_dollars]), "analyzer"
    )

    assert [m["index"] for m in summary["malformed"]] == [1, 2, 3]
    assert book.get("g2-search-root") is None
    assert book.get("g1-ranker")["status"] == ledger.CHECKED
    run = views.runs(book)[0]
    # Five outputs: three not well formed, one whose dollars do not match the evidence, one right.
    assert (run["received"], run["malformed"], run["check_failed"], run["checked"]) == (5, 3, 1, 1)
    assert run["analyzer_error_rate"] == 0.8


def test_totals_that_do_not_add_up_are_flagged_on_the_run(book, clock):
    pipeline = make_pipeline(book, clock)
    payload = run_payload()
    assert views.run_summary(book, _ingested(pipeline, copy.deepcopy(payload)))["totals_match"] is True

    payload["result"]["totals"]["G1"]["now"] += 500_000
    assert views.run_summary(book, _ingested(pipeline, payload))["totals_match"] is False


def _ingested(pipeline, payload):
    return pipeline.book.get_run(pipeline.ingest_run(payload, "analyzer")["run_id"])


@pytest.mark.parametrize(
    "payload_change, message",
    [
        ({"analyzer": {"family": "made-up"}}, "registered analyzer families"),
        ({"bundle": {"windows": {}, "clusters": {}}}, "evidence file cannot be used"),
        ({"result": {"opportunities": "none"}}, "findings are required"),
        ({"run_id": "not-a-uuid"}, "run_id"),
    ],
)
def test_a_run_that_cannot_be_read_is_refused_whole(payload_change, message, book, clock):
    pipeline = make_pipeline(book, clock)

    with pytest.raises(Invalid, match=message):
        pipeline.ingest_run({**run_payload(), **payload_change}, "analyzer")

    assert book.list() == [] and book.list_runs() == []


def test_the_same_run_cannot_be_taken_twice(book, clock):
    pipeline = make_pipeline(book, clock)
    payload = {**run_payload(), "run_id": "6f0c4a51-9a8e-4d0e-8a43-0c1f3f0f5a11"}
    pipeline.ingest_run(payload, "analyzer")

    with pytest.raises(Conflict):
        pipeline.ingest_run(payload, "analyzer")

    assert len(book.list_runs()) == 1
