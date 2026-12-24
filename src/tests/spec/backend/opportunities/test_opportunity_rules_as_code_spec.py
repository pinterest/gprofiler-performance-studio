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
"""The serving headroom rules as code (an analyzer at station 2).

What it reports from an evidence file, what it leaves out, and that the recompute check passes
everything it reports: every scenario here puts its findings through the ingest the backend runs.

    cd src && python -m pytest tests/spec/backend/opportunities -q
"""

import re
from typing import Any, Dict, List, Optional

import pytest
from backend.opportunities import ledger
from backend.opportunities.analyzers import serving_headroom_findings as rules_as_code
from opportunity_support import frozen, make_pipeline, run_payload


def utilization(avg: float = 20, p95: float = 30, usd: Optional[float] = 1_000_000, **more: Any) -> Dict[str, Any]:
    """A cluster with room: 1 - max(20 / 60, 30 / 75) = 60% of its hosts, $600,000 of $1,000,000."""
    base = {"cpu_avg_pct": avg, "cpu_p95_pct": p95, "mem_p95_pct": 40, "disk_p95_pct": 10, "hosts": 100}
    return {**base, "usd_per_year": usd, **more}


def cluster(share: Optional[float] = 1, traced: str = "server_spans", **fields: Any) -> Dict[str, Any]:
    entry = {
        "owner": "some-team",
        "traced": traced,
        "path_share_pct": None if share is None else {"home": share},
        "utilization": utilization(),
    }
    return {**entry, **fields}


def call(caller: str, callee: str, **fields: Any) -> Dict[str, Any]:
    """Four serial rounds of one call each, 30 ms a call: 300 ms from first to last, the longest round 40 ms."""
    base = {"rounds": 4, "parallel_per_round": 1, "client_ms": 30, "group_ms": 300, "longest_round_ms": 40}
    return {"caller": caller, "callee": callee, "surface": "home", "path_share_pct": 2, **base, **fields}


def evidence(clusters: Dict[str, Any], calls: Optional[List[Dict[str, Any]]] = None, **more: Any) -> Dict[str, Any]:
    return {"windows": {"traces": "2026-12-14/2026-12-20"}, "clusters": clusters, "calls": calls or [], **more}


@pytest.fixture
def reported(book, clock):
    """Run the rules on an evidence file. Returns the result and its findings by id, all past the recompute check."""

    def run(bundle: Dict[str, Any], scope: rules_as_code.Scope = rules_as_code.Scope()):
        result = rules_as_code.report(bundle, scope=scope)
        if result["opportunities"]:
            make_pipeline(book, clock).ingest_run(run_payload(result["opportunities"], bundle=bundle), "analyzer")
        failed = {r["opportunity_id"]: r["check_result"]["problems"] for r in book.list([ledger.CHECK_FAILED])}
        assert failed == {}
        assert len(book.list([ledger.CHECKED])) == len(result["opportunities"])
        return result, {finding["id"]: finding for finding in result["opportunities"]}

    return run


def test_the_frozen_evidence_gives_the_findings_worked_out_by_hand(reported):
    expected = frozen("result.json")

    result, found = reported(frozen("bundle.json"))

    by_hand = {f["id"]: (f["group"], f["size"]["kind"], f["size"]["usd_per_year"]) for f in expected["opportunities"]}
    assert {i: (f["group"], f["size"]["kind"], f["size"]["usd_per_year"]) for i, f in found.items()} == by_hand
    assert result["totals"] == expected["totals"]
    assert result["coverage"] == expected["coverage"]
    assert {i: f["when"] for i, f in found.items() if f["group"] == "G1"} == {
        "g1-ranker": "now",
        "g1-notif-worker": "now",
        "g1-kv-cache": "after_check",  # each host holds a shard
    }
    assert found["g2-feed-api"]["category"] == "serde"  # 21% of its CPU, the largest
    # Six rounds at 9 ms a call: five of them go, 45 ms. Less than the 61 - 12 = 49 ms the check allows.
    assert found["g3-feed-api-feature-store"]["size"]["ms_off_path"] == 45


@pytest.mark.parametrize(
    "changed, why",
    [
        ({"mem_p95_pct": 93}, "held by memory or disk"),
        ({"disk_p95_pct": 90}, "held by memory or disk"),
        ({"cpu_avg_pct": 61, "cpu_p95_pct": 70}, "already at the CPU target"),
        ({"usd_per_year": None}, "no CPU utilization or cost"),
        ({"cpu_p95_pct": None}, "no CPU utilization or cost"),
    ],
)
def test_a_cluster_off_the_path_whose_hosts_cannot_come_out_is_named_in_the_notes_instead(changed, why, reported):
    bundle = evidence({"cache": cluster(utilization=utilization(**changed)), "ranker": cluster()})

    result, found = reported(bundle)

    assert set(found) == {"g1-ranker"}
    assert [note for note in result["notes"] if why in note and note.endswith("(1): cache")]


@pytest.mark.parametrize(
    "fields, when, cited, asks_for",
    [
        ({}, "now", ["G1.1", "G1.6"], "Raise the autoscaler CPU target"),
        (
            {"tier_role": "fan_out_root", "utilization": utilization(instance_types=["c7gn.4xlarge"])},
            "after_check",
            ["G1.1", "G1.6"],
            "network throughput per host",
        ),
        ({"utilization": utilization(mem_p95_pct=None)}, "after_check", ["G1.1", "G1.4", "G1.6"], "memory use"),
    ],
)
def test_hosts_come_out_now_unless_the_evidence_leaves_something_to_check_first(
    fields, when, cited, asks_for, reported
):
    _, found = reported(evidence({"ranker": cluster(**fields)}))

    finding = found["g1-ranker"]
    assert (finding["when"], finding["rules"]) == (when, cited)
    assert asks_for in finding["ask"]
    assert finding["size"] == {
        "kind": "counted",
        "usd_per_year": 600_000,
        "basis": "60.0% of 100 hosts freed when CPU reaches 60% average or 75% p95",
    }
    assert finding["confidence"] == "inferred"  # nothing here load tested it


def test_a_tier_seen_only_through_its_callers_is_sized_only_when_the_evidence_says_it_holds_no_shard(reported):
    said = cluster(share=None, traced="client_spans_only", utilization=utilization(holds_shard=False))
    not_said = cluster(share=None, traced="client_spans_only")

    _, found = reported(evidence({"retrieval": said, "scorer": not_said}))

    assert set(found) == {"g4-retrieval-tracing", "g1-retrieval", "g4-scorer-tracing"}
    handed_over = found["g1-retrieval"]
    assert handed_over["rules"] == ["G4.3", "G1.6"]
    assert (handed_over["when"], handed_over["size"]["usd_per_year"]) == ("after_check", 600_000)


@pytest.mark.parametrize(
    "changed, basis",
    [
        ({"cpu_avg_pct": 63, "cpu_p95_pct": 72}, "runs at or over the CPU target"),
        ({"mem_p95_pct": 95}, "memory at 95% p95: hosts cannot come out on CPU alone"),
        ({"usd_per_year": None}, "no CPU utilization or cost"),
    ],
)
def test_a_cluster_the_response_waits_on_gets_no_dollars_while_its_hosts_cannot_come_out(changed, basis, reported):
    _, found = reported(evidence({"feed-api": cluster(share=30, utilization=utilization(**changed))}))

    size = found["g2-feed-api"]["size"]
    assert (size["kind"], size["usd_per_year"]) == ("not_sized", None)
    assert basis in size["basis"]


@pytest.mark.parametrize(
    "profile, cited, category, claim",
    [
        (
            {"env": "prod", "cpu_by_category_pct": {"gc": 9, "serde": 12, "crypto": 1}},
            ["G2.2", "G2.7"],
            "serde",
            "measured",
        ),
        ({"env": "canary", "cpu_by_category_pct": {"gc": 9}}, ["G2.2", "G2.7"], "gc", "inferred"),
        ({"env": "prod", "cpu_by_category_pct": {"crypto": 1}}, ["G2.1", "G2.7"], None, "inferred"),  # under 2%
        (None, ["G2.1", "G2.7"], None, "inferred"),
    ],
)
def test_a_latency_finding_names_the_largest_cost_category_a_profile_shows(profile, cited, category, claim, reported):
    _, found = reported(evidence({"feed-api": cluster(share=30, profile=profile)}))

    finding = found["g2-feed-api"]
    assert (finding["rules"], finding.get("category"), finding["confidence"]) == (cited, category, claim)
    assert (finding["when"], finding["size"]["usd_per_year"]) == ("after_latency_fix", 600_000)
    # The gate holds a finding built on a stand-in profile for an expert, so each profile entry says where it is from.
    from_profile = [e for e in finding["evidence"] if e["kind"] == "profile"]
    assert {e["env"] for e in from_profile} == ({profile["env"]} if category else set())


@pytest.mark.parametrize(
    "request_ms, ms_off_path",
    [
        (None, 90),  # three of the four rounds go, at 30 ms a call
        (1000, 15),  # the calls hold 2% of a 1,000 ms request, 20 ms, and one round in four stays
    ],
)
def test_time_off_the_request_is_no_more_than_the_calls_hold_on_its_path(request_ms, ms_off_path, reported):
    surfaces = {"home": {"traces": 40, "request_ms_mean": request_ms}}
    bundle = evidence({"feed-api": cluster(share=30)}, [call("feed-api", "feature-store")], surfaces=surfaces)

    _, found = reported(bundle)

    finding = found["g3-feed-api-feature-store"]
    assert (finding["rules"], finding["size"]["kind"]) == (["G3.1"], "time")
    assert finding["size"]["ms_off_path"] == ms_off_path
    # Shorter calls are part of the caller's latency fix, so the two findings point at each other.
    assert finding["unlocks"] == ["g2-feed-api"]
    assert found["g2-feed-api"]["blocked_by"] == ["g3-feed-api-feature-store"]


def test_calls_side_by_side_get_no_time_and_do_not_hold_the_caller_back(reported):
    side_by_side = call("feed-api", "signals", rounds=1, parallel_per_round=12, group_ms=30, longest_round_ms=30)

    _, found = reported(evidence({"feed-api": cluster(share=30)}, [side_by_side]))

    finding = found["g3-feed-api-signals"]
    assert (finding["rules"], finding["size"]["kind"]) == (["G3.2"], "not_sized")
    assert finding["unlocks"] == [] and found["g2-feed-api"]["blocked_by"] == []


def test_storage_rounds_are_one_finding_for_the_cluster_that_makes_them(reported):
    calls = [
        call("signals", "cache:rows", storage_read=True, path_share_pct=0.5),  # (4 - 1) x 30 ms
        call("signals", "kv:main", storage_read=True, rounds=3, client_ms=5, path_share_pct=0.2),  # (3 - 1) x 5 ms
        call("signals", "kv:side", storage_read=True, rounds=1),  # one round: nothing to merge
    ]

    _, found = reported(evidence({"signals": cluster()}, calls))

    finding = found["g3-signals-callee"]
    assert (finding["rules"], finding["clusters"]) == (["G3.3"], ["signals"])
    assert finding["size"]["ms_off_path"] == 100
    assert len(finding["evidence"]) == 2


def test_calls_that_nobody_here_can_batch_or_name_get_no_finding(reported):
    calls = [
        call("bidder", "exchange.example.com", outside_party=True),
        call("bidder", "store with spaces"),
    ]

    result, found = reported(evidence({"bidder": cluster(share=None, traced="absent")}, calls))

    assert found == {}
    assert result["notes"] == ["Calls to a callee whose name cannot be used in an id (1): bidder to store with spaces"]


def test_the_scope_of_a_run_leaves_out_what_it_names_and_says_so(reported):
    clusters = {
        "ranker": cluster(),
        "ranker-canary": cluster(),
        "small": cluster(utilization=utilization(usd=10_000)),  # $6,000 of headroom
    }
    calls = [
        call("ranker", "features", client_ms=0.2),  # 0.6 ms off the request
        call("ranker-canary", "features"),
    ]
    bundle = evidence(clusters, calls)

    _, everything = reported(bundle)
    scope = rules_as_code.Scope(re.compile("canary$"), min_usd_per_year=25_000, min_ms_off_path=1)
    result = rules_as_code.report(bundle, scope=scope)

    assert set(everything) == {
        "g1-ranker",
        "g1-ranker-canary",
        "g1-small",
        "g3-ranker-features",
        "g3-ranker-canary-features",
    }
    assert [finding["id"] for finding in result["opportunities"]] == ["g1-ranker"]
    assert sorted(result["notes"]) == [
        "Dollar findings under the floor of the run (1): g1-small",
        "Outside the scope of the run (1): ranker-canary",
        "Serial rounds that save less time than the floor of the run (1): ranker to features",
    ]


def test_a_finding_that_rests_on_fewer_traces_than_the_rules_ask_for_is_a_hypothesis(reported):
    clusters = {"ranker": cluster(), "feed-api": cluster(share=30)}

    result, found = reported(evidence(clusters, surfaces={"home": {"traces": 12}}))

    assert {finding["confidence"] for finding in found.values()} == {"hypothesis"}
    assert result["notes"] == ["home: 12 traces, and the rules ask for 30 a surface"]
    assert "few traces (12 of home)" in found["g1-ranker"]["not_measured"][-1]
