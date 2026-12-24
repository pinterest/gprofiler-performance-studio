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
correct frozen finding passes the check with the group and dollars worked out by hand, and every
seeded wrong finding is dropped before a person could see it.

    cd src && python -m pytest tests/spec/backend/opportunities -q
"""

import copy

import pytest
from backend.opportunities import ledger, views
from backend.opportunities.pipeline import Conflict, Invalid
from opportunity_support import finding, frozen, make_pipeline, resized, run_payload

# Worked out by hand from bundle.json: cost x (1 - max(cpu_avg / 60, cpu_p95 / 75)).
BY_HAND = {
    "g1-ranker": ("G1", 900_000),  # 1,500,000 x (1 - 30/75)
    "g1-notif-worker": ("G1", 240_000),  # 600,000 x (1 - 45/75); on the path, but 91% of it waits outside
    "g1-kv-cache": ("G1", 576_000),  # 800,000 x (1 - 21/75), an upper bound: hosts hold a shard
    "g2-feed-api": ("G2", 1_312_000),  # 2,400,000 x (1 - 34/75); 38% of the home request
    "g2-search-root": ("G2", 208_000),  # 1,200,000 x (1 - 62/75)
}


def test_correct_findings_pass_with_the_group_and_dollars_worked_out_by_hand(book, clock):
    pipeline = make_pipeline(book, clock)

    pipeline.ingest_run(run_payload(), "analyzer")

    rows = {row["opportunity_id"]: row for row in book.list()}
    assert {row["status"] for row in rows.values()} == {ledger.CHECKED}
    assert len(rows) == 8
    for opportunity_id, (group, usd) in BY_HAND.items():
        recomputed = rows[opportunity_id]["check_result"]["recomputed"]
        assert (recomputed["group"], recomputed["usd_per_year"]) == (group, usd), opportunity_id
    # A time saving is bounded by what merging every round could save: 61 ms in all, longest round 12 ms.
    assert rows["g3-feed-api-feature-store"]["check_result"]["recomputed"]["max_ms_off_path"] == 49


@pytest.mark.parametrize(
    "category, reason",
    [
        (None, "names the cost category"),
        ("vibes", "not a cost category in the rule index"),
        ("allocation", "no CPU share for allocation"),  # a known category the profile says nothing about
    ],
)
def test_a_cost_category_finding_passes_only_with_a_category_the_profile_shows(category, reason, book, clock):
    pipeline = make_pipeline(book, clock)

    # The profile of feed-api in the evidence: serde 21% of CPU, rpc_framework 6, gc 4, compression 1.
    pipeline.ingest_run(run_payload(), "analyzer")
    right = book.get("g2-feed-api")
    assert right["status"] == ledger.CHECKED
    assert right["check_result"]["recomputed"]["category_cpu_pct"] == 21

    others = [f for f in frozen("result.json")["opportunities"] if f["id"] != "g2-feed-api"]
    pipeline.ingest_run(run_payload(others + [finding("g2-feed-api", category=category)]), "analyzer")
    row = book.get("g2-feed-api")
    assert row["status"] == ledger.CHECK_FAILED
    assert any(reason in problem for problem in row["check_result"]["problems"])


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
    assert all(book.get(f["id"])["status"] == ledger.CHECKED for f in others)


@pytest.mark.parametrize(
    "missing, reason",
    [
        ({"usd_per_year": None}, "dollars need the cluster's cost"),
        ({"cpu_p95_pct": None}, "needs average and p95 CPU"),
    ],
)
def test_dollars_without_the_evidence_to_recompute_them_do_not_pass(missing, reason, book, clock):
    pipeline = make_pipeline(book, clock)
    bundle = resized(frozen("bundle.json"), "ranker", **missing)

    pipeline.ingest_run(run_payload([finding("g1-ranker")], bundle), "analyzer")

    row = book.get("g1-ranker")
    assert row["status"] == ledger.CHECK_FAILED
    assert any(reason in problem for problem in row["check_result"]["problems"])


def test_a_finding_that_is_not_well_formed_never_becomes_a_row_and_counts_as_an_analyzer_error(book, clock):
    pipeline = make_pipeline(book, clock)
    no_evidence = finding("g2-search-root", evidence=[])
    twice = finding("g1-ranker")
    wrong_dollars = finding("g1-kv-cache", size={"kind": "upper_bound", "usd_per_year": 700_000, "basis": "guess"})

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
