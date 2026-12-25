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
from backend.opportunities import contract, ledger
from backend.opportunities.analyzers import serving_headroom_findings as rules_as_code
from opportunity_support import COST_ONLY, DOES_NOT_APPLY, NOT_CONCLUDED, frozen, make_pipeline, run_payload


def utilization(avg: float = 20, p95: float = 30, usd: Optional[float] = 1_000_000, **more: Any) -> Dict[str, Any]:
    """A cluster with room: 1 - max(20 / 60, 30 / 75) = 60% of its hosts, $600,000 of $1,000,000.

    Nothing else holds its hosts: memory and disk space have room, the disks are busy 10% of the time
    (25% with 60% of the hosts gone), and no host holds a shard. A value of None leaves a field out.
    """
    base = {"cpu_avg_pct": avg, "cpu_p95_pct": p95, "mem_p95_pct": 40, "disk_p95_pct": 10, "hosts": 100}
    base.update({"disk_busy_p95_pct": 10, "holds_shard": False, "usd_per_year": usd, **more})
    return {field: value for field, value in base.items() if value is not None or field in NULLABLE}


NULLABLE = ("cpu_avg_pct", "cpu_p95_pct", "usd_per_year")  # the bundle builder writes these as null when it has none


def cluster(share: Optional[float] = 1, traced: str = "server_spans", **fields: Any) -> Dict[str, Any]:
    entry = {
        "owner": "some-team",
        "traced": traced,
        "path_share_pct": None if share is None else {"home": share},
        "utilization": utilization(),
    }
    return {**entry, **fields}


def call(caller: str, callee: str, **fields: Any) -> Dict[str, Any]:
    """Four serial rounds of one call each, 30 ms a call: 300 ms from first to last, the longest round 40 ms.
    No round uses what an earlier one returned, so they can be merged."""
    base = {"rounds": 4, "parallel_per_round": 1, "client_ms": 30, "group_ms": 300, "longest_round_ms": 40}
    base["rounds_depend"] = False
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
        # Each lands where its conclusion sends it: on to be vetted, or aside as open or as ruled out.
        landed = {row["opportunity_id"]: row["status"] for row in book.list()}
        assert landed == {f["id"]: ledger.AFTER_CHECK[f["conclusion"]] for f in result["opportunities"]}
        return result, {finding["id"]: finding for finding in result["opportunities"]}

    return run


def states(finding: Dict[str, Any]) -> Dict[str, str]:
    return {factor["factor"]: factor["state"] for factor in finding["factors"]}


def sized(finding: Dict[str, Any]) -> tuple:
    return finding["conclusion"], finding["size"]["kind"], finding["size"]["usd_per_year"]


NOTHING_COUNTED = {"now": 0, "after_check": 0, "after_code_fix": 0}


def test_the_frozen_evidence_gives_the_findings_worked_out_by_hand(reported):
    expected = frozen("result.json")

    result, found = reported(frozen("bundle.json"))

    def summary(finding):
        claim = contract.claim(finding)
        return finding["group"], finding["conclusion"], states(finding), claim["kind"], claim["usd_per_year"]

    assert {i: summary(f) for i, f in found.items()} == {f["id"]: summary(f) for f in expected["opportunities"]}
    assert {i for i, f in found.items() if f["conclusion"] == "not_concluded"} == NOT_CONCLUDED
    assert {i for i, f in found.items() if f["conclusion"] == "does_not_apply"} == DOES_NOT_APPLY
    assert result["totals"] == expected["totals"]
    assert result["coverage"] == expected["coverage"]
    assert result["deep_dive"] == expected["deep_dive"]
    # Only what applies has a time to act: kv-cache is open, and upload-spool's disks rule it out.
    # CPU in a cost category has no timing bucket, wherever it sits.
    assert {i: f["when"] for i, f in found.items() if f["group"] == "G1"} == {
        "g1-ranker": "now",
        "g1-notif-worker": "now",
        "g1-kv-cache": None,
        "g1-upload-spool": None,
        **{name: None for name in COST_ONLY},
    }
    # Each cost category with 2% of a cluster's CPU or more is a finding of its own. feed-api's count
    # toward the latency fixes. ranker's serialization is off the request path: a cost saving, on its own line.
    assert result["totals"]["upper_bound_by_cost_category"]["serde"] == 504_000
    assert result["totals"]["cost_only_upper_bound_by_cost_category"] == {"serde": 45_000, "logging_metrics": 30_000}
    assert {i for i, f in found.items() if f["rules"][0] == "G1.7"} == COST_ONLY
    assert "g2-feed-api-crypto" not in found  # 1% of its CPU
    # Six rounds at 9 ms a call: five of them go, 45 ms. Less than the 61 - 12 = 49 ms the check allows.
    assert found["g3-feed-api-feature-store"]["size"]["ms_off_path"] == 45


# ---------------------------------------------------------------- step 2: a candidate answers its rule's factors


def test_a_cluster_that_runs_cold_with_nothing_else_holding_its_hosts_is_an_opportunity_now(reported):
    result, found = reported(evidence({"ranker": cluster()}))

    finding = found["g1-ranker"]
    # Off the path (G1.1), hosts can come out (G1.4), sized by CPU against its target (G1.6).
    assert (finding["rules"], finding["conclusion"], finding["when"]) == (["G1.1", "G1.4", "G1.6"], "applies", "now")
    assert set(states(finding).values()) == {"clear"}
    assert list(states(finding)) == ["memory", "disk_space", "disk_io", "network", "shard", "cpu_under_target"]
    assert "Raise the autoscaler CPU target" in finding["ask"]
    assert finding["size"] == {
        "kind": "counted",
        "usd_per_year": 600_000,
        "basis": "60.0% of 100 hosts freed when CPU reaches 60% average or 75% p95",
    }
    assert finding["confidence"] == "inferred"  # nothing here load tested it
    assert (result["totals"]["G1"]["now"], result["deep_dive"]) == (600_000, [])


@pytest.mark.parametrize(
    "changed, blocked_by, reason",
    [
        # Disks busy 40% of the time are busy 100% of it once 60% of the hosts are gone.
        ({"disk_busy_p95_pct": 40}, "disk_io", "disk I/O at 40% p95, 100% with 60% fewer hosts, limit 80%"),
        ({"mem_p95_pct": 93}, "memory", "memory at 93% p95, limit 90%"),
        ({"disk_p95_pct": 90}, "disk_space", "disk space at 90% p95, limit 90%"),
        ({"network_p95_pct": 35}, "network", "network at 35% p95, 87.5% with 60% fewer hosts, limit 80%"),
        ({"holds_shard": True, "spare_replica_pct": 0}, "shard", "the data needs every replica"),
        ({"cpu_avg_pct": 61, "cpu_p95_pct": 70}, "cpu_under_target", "CPU at 61% average and 70% p95"),
    ],
)
def test_a_cluster_that_runs_cold_but_is_held_by_something_else_is_reported_as_looked_at_with_no_dollars(
    changed, blocked_by, reason, reported
):
    result, found = reported(evidence({"spool": cluster(utilization=utilization(**changed)), "ranker": cluster()}))

    finding = found["g1-spool"]
    assert sized(finding) == ("does_not_apply", "not_sized", None)
    assert [name for name, state in states(finding).items() if state == "blocks"] == [blocked_by]
    assert reason in finding["size"]["basis"]
    assert (finding["when"], finding["ask"]) == (None, "Nothing to do here while that holds.")
    assert "if_it_applies" not in finding["size"]
    # Only ranker is counted, and nothing is left for a deep dive: the answer is in.
    assert result["totals"]["G1"] == {**NOTHING_COUNTED, "now": 600_000}
    assert result["coverage"]["conclusions"] == {"applies": 1, "not_concluded": 0, "does_not_apply": 1}
    assert result["deep_dive"] == []


@pytest.mark.parametrize(
    "fields, open_factor, needs",
    [
        ({"utilization": utilization(disk_busy_p95_pct=None)}, "disk_io", "disk_io"),
        ({"utilization": utilization(mem_p95_pct=None)}, "memory", "utilization"),
        ({"utilization": utilization(holds_shard=None)}, "shard", "shard"),
        # A fan-out root on network-optimized hosts is where the network tends to be the limit.
        (
            {"tier_role": "fan_out_root", "utilization": utilization(instance_types=["c7gn.4xlarge"])},
            "network",
            "network",
        ),
    ],
)
def test_nothing_is_concluded_while_the_evidence_leaves_a_factor_open_and_the_result_says_what_to_fetch(
    fields, open_factor, needs, reported
):
    result, found = reported(evidence({"ranker": cluster(**fields), "cache": cluster()}))

    finding = found["g1-ranker"]
    assert sized(finding) == ("not_concluded", "not_sized", None)
    assert finding["when"] is None
    assert [name for name, state in states(finding).items() if state == "not_checked"] == [open_factor]
    # What it would be worth is kept with the finding, and is in no total.
    assert finding["size"]["if_it_applies"]["usd_per_year"] == 600_000
    assert result["totals"]["G1"] == {**NOTHING_COUNTED, "now": 600_000}  # cache alone
    # The deep dive is asked for that evidence, for that cluster and no other.
    assert [(ask["needs"], ask["clusters"], ask["findings"]) for ask in result["deep_dive"]] == [(needs, ["ranker"], 1)]
    assert list(result["deep_dive"][0]["answers"]) == [open_factor]


def test_hosts_that_hold_a_shard_come_out_only_as_the_replicas_the_data_does_not_need(reported):
    shards = {"holds_shard": True, "spare_replica_pct": 25}

    _, found = reported(evidence({"kv": cluster(utilization=utilization(**shards))}))

    finding = found["g1-kv"]
    # CPU alone would free 60% of the hosts; a quarter of them are spare. It stays an upper bound.
    assert sized(finding) == ("applies", "upper_bound", 250_000)
    assert "25.0% of its hosts are replicas the data does not need" in finding["size"]["basis"]
    assert states(finding)["shard"] == "clear"


def test_a_source_that_worked_out_that_hosts_hold_no_shard_says_how_and_the_finding_repeats_it(reported):
    how = "the host count rose and fell by 18% within a day on 7 of 7 days"
    worked_out = utilization(holds_shard=False, holds_shard_basis=f"  {how}\n")
    stated = utilization(holds_shard=False)

    _, found = reported(evidence({"api": cluster(utilization=worked_out), "jobs": cluster(utilization=stated)}))

    def shard(finding):
        return next(f["basis"] for f in finding["factors"] if f["factor"] == "shard")

    # A reader who doubts the fact sees what it rests on. It is text from a source, shown and never acted on.
    assert shard(found["g1-api"]) == f"its hosts hold no shard: {how}"
    assert shard(found["g1-jobs"]) == "its hosts hold no shard"
    assert sized(found["g1-api"]) == sized(found["g1-jobs"]) == ("applies", "counted", 600_000)


def test_a_cluster_with_no_cpu_or_cost_in_the_evidence_is_no_candidate_and_is_named_in_the_notes(reported):
    clusters = {
        "ranker": cluster(),
        "no-cost": cluster(utilization=utilization(usd=None)),
        "no-cpu": cluster(utilization=utilization(p95=None)),
    }

    result, found = reported(evidence(clusters))

    assert set(found) == {"g1-ranker"}
    assert result["notes"] == [
        "Off the request path, with no CPU utilization or cost in the evidence, so not sized (2): no-cost, no-cpu"
    ]


@pytest.mark.parametrize(
    "profile, conclusion, open_or_blocking",
    [
        # Of the CPU on its event loops, 10% is its own work: under the 40% where it would queue.
        ({"event_loop_cpu_pct": 30, "event_loop_app_cpu_pct": 10}, "applies", None),
        ({"event_loop_cpu_pct": 30, "event_loop_app_cpu_pct": 45}, "does_not_apply", "own_work"),
        ({"event_loop_cpu_pct": 0}, "applies", None),  # no event loop to hold up
        # The profile source cut 35% of the loop's samples: with the 10% seen, its own work could be 45%.
        (
            {"event_loop_cpu_pct": 30, "event_loop_app_cpu_pct": 10, "event_loop_unresolved_pct": 35},
            "not_concluded",
            "own_work",
        ),
        ({}, "not_concluded", "own_work"),
        (None, "not_concluded", "own_work"),
    ],
)
def test_a_cluster_that_waits_on_an_outside_party_can_run_hotter_only_if_its_own_work_would_not_queue(
    profile, conclusion, open_or_blocking, reported
):
    profile = None if profile is None else {"status": "ok", "type": "cpu", "env": "prod", **profile}
    notif = cluster(share=20, outside_wait_pct=90, profile=profile)

    result, found = reported(evidence({"notif": notif}))

    finding = found["g1-notif"]
    # The request passes through it, so it is G1 by G1.2, and G1.3 has to hold too.
    assert finding["rules"] == ["G1.2", "G1.3", "G1.4", "G1.6"]
    assert finding["conclusion"] == conclusion
    assert [name for name, state in states(finding).items() if state != "clear"] == (
        [open_or_blocking] if open_or_blocking else []
    )
    asks = [(ask["needs"], ask["clusters"]) for ask in result["deep_dive"]]
    assert asks == ([("event_loop", ["notif"])] if conclusion == "not_concluded" else [])


def test_a_tier_seen_only_through_its_callers_is_a_candidate_only_when_the_evidence_says_it_holds_no_shard(reported):
    said = cluster(share=None, traced="client_spans_only")
    not_said = cluster(share=None, traced="client_spans_only", utilization=utilization(holds_shard=None))
    tested = {**said, "load_test": {"cpu_pct_held": 65}}

    result, found = reported(evidence({"retrieval": said, "scorer": not_said, "index": tested}))

    assert set(found) == {
        "g4-retrieval-tracing",
        "g4-scorer-tracing",
        "g4-index-tracing",
        "g1-retrieval",
        "g1-index",
    }
    # Handed over by G4.3: nothing shows what more load does to its callers' latency until a load test does.
    handed_over = found["g1-retrieval"]
    assert handed_over["rules"] == ["G4.3", "G1.4", "G1.6"]
    assert sized(handed_over) == ("not_concluded", "not_sized", None)
    assert states(handed_over)["callers_latency"] == "not_checked"
    assert [(ask["needs"], ask["clusters"]) for ask in result["deep_dive"]] == [("load_test", ["retrieval"])]
    # A load test that held latency up to 65% CPU covers the 60% the size assumes.
    assert sized(found["g1-index"]) == ("applies", "counted", 600_000)
    assert found["g1-index"]["when"] == "now"


@pytest.mark.parametrize(
    "changed, blocked_by, reason",
    [
        ({"cpu_avg_pct": 63, "cpu_p95_pct": 72}, "cpu_under_target", "CPU at 63% average and 72% p95"),
        ({"mem_p95_pct": 95}, "memory", "memory at 95% p95, limit 90%"),
        ({"disk_busy_p95_pct": 40}, "disk_io", "100% with 60% fewer hosts"),
    ],
)
def test_the_headroom_of_a_cluster_the_response_waits_on_does_not_apply_while_its_hosts_cannot_come_out(
    changed, blocked_by, reason, reported
):
    result, found = reported(evidence({"feed-api": cluster(share=30, utilization=utilization(**changed))}))

    finding = found["g2-feed-api"]
    assert sized(finding) == ("does_not_apply", "not_sized", None)
    assert [name for name, state in states(finding).items() if state == "blocks"] == [blocked_by]
    assert reason in finding["size"]["basis"]
    assert result["totals"]["G2"] == {"after_latency_fix": 0}


def test_a_cluster_the_response_waits_on_with_no_cost_in_the_evidence_is_reported_without_a_size(reported):
    _, found = reported(evidence({"feed-api": cluster(share=30, utilization=utilization(usd=None))}))

    finding = found["g2-feed-api"]
    assert sized(finding) == ("applies", "not_sized", None)
    assert "no CPU utilization or cost" in finding["size"]["basis"]


@pytest.mark.parametrize(
    "profile, usd_by_category, claim",
    [
        # Of a cluster that costs $1,000,000 a year. Crypto is under the 2% a finding needs.
        (
            {"env": "prod", "cpu_by_category_pct": {"gc": 9, "serde": 12, "crypto": 1}},
            {"serde": 120_000, "gc": 90_000},
            "measured",
        ),
        ({"env": "canary", "cpu_by_category_pct": {"gc": 9}}, {"gc": 90_000}, "inferred"),
        ({"env": "prod", "cpu_by_category_pct": {"crypto": 1}}, {}, None),
        (None, {}, None),
    ],
)
def test_each_cost_category_a_profile_shows_is_a_finding_of_its_own_and_an_upper_bound(
    profile, usd_by_category, claim, reported
):
    result, found = reported(evidence({"feed-api": cluster(share=30, profile=profile)}))

    by_category = {f["category"]: f for f in found.values() if "category" in f}
    assert {c: (f["id"], f["size"]["kind"], f["size"]["usd_per_year"]) for c, f in by_category.items()} == {
        c: (f"g2-feed-api-{c}", "upper_bound", usd) for c, usd in usd_by_category.items()
    }
    # The CPU is on the request path (G2.2), and less of it frees hosts only if hosts can come out (G1.4).
    assert {tuple(f["rules"]) for f in by_category.values()} <= {("G2.2", "G1.4")}
    assert {f["conclusion"] for f in by_category.values()} <= {"applies"}
    assert {f["confidence"] for f in by_category.values()} == ({claim} if claim else set())
    # The gate holds a finding built on a stand-in profile for an expert, so each profile entry says where it is from.
    from_profile = [e for f in by_category.values() for e in f["evidence"] if e["kind"] == "profile"]
    assert {e["env"] for e in from_profile} == ({profile["env"]} if usd_by_category else set())
    # The headroom of the cluster is the one figure in a total. It names no category and comes after them.
    headroom = found["g2-feed-api"]
    assert (headroom["rules"], headroom["when"], "category" in headroom) == (
        ["G2.1", "G2.7", "G1.4"],
        "after_latency_fix",
        False,
    )
    assert set(headroom["blocked_by"]) == {f["id"] for f in by_category.values()}
    assert result["totals"]["G2"] == {"after_latency_fix": 600_000}
    assert result["totals"]["upper_bound_by_cost_category"] == usd_by_category


@pytest.mark.parametrize(
    "where, finding_id, rule, why_cost_only",
    [
        # The response waits on its own work: less CPU in serialization is part of its latency fix.
        ({"share": 30}, "g2-svc-serde", "G2.2", None),
        # It takes 1% of the request: the same CPU costs the same money, and the response does not wait on it.
        ({"share": 1}, "g1-svc-serde", "G1.7", "its largest share of a request is 1% (home), under 5%"),
        # On the path, and 90% of its time there is spent waiting on someone else.
        (
            {"share": 20, "outside_wait_pct": 90},
            "g1-svc-serde",
            "G1.7",
            "90% of that is waiting on an outside party, not on its CPU",
        ),
        # The traces do not show it. What the CPU costs is known all the same; whether anyone waits on it is not.
        ({"share": None, "traced": "absent"}, "g1-svc-serde", "G1.7", "the traces do not show where it sits"),
    ],
)
def test_cpu_in_serialization_is_a_latency_fix_where_the_response_waits_on_it_and_a_cost_saving_elsewhere(
    where, finding_id, rule, why_cost_only, reported
):
    profile = {"status": "ok", "env": "prod", "cpu_by_category_pct": {"serde": 12}, "event_loop_cpu_pct": 0}

    result, found = reported(evidence({"svc": cluster(profile=profile, **where)}))

    # Reported once, under the rule where it sits, and sized the same either way: 12% of $1,000,000.
    assert {i for i, f in found.items() if f.get("category")} == {finding_id}
    finding = found[finding_id]
    assert (finding["rules"], finding["classified_by"]) == ([rule, "G1.4"], rule)
    assert sized(finding) == ("applies", "upper_bound", 120_000)
    assert finding["when"] is None
    on_path = rule == "G2.2"
    # Each is added up on its own line: CPU on the request path, and CPU that saves cost only.
    assert result["totals"]["upper_bound_by_cost_category"] == ({"serde": 120_000} if on_path else {})
    assert result["totals"]["cost_only_upper_bound_by_cost_category"] == ({} if on_path else {"serde": 120_000})
    if on_path:
        assert states(finding)["critical_path"] == "clear"
        assert finding["unlocks"] == ["g2-svc"]  # part of what its headroom waits for
        assert "Cost only" not in finding["finding"] and "cost saving only" not in finding["size"]["basis"]
    else:
        # Where the response waits is what tells the two apart, so it is no factor of the cost-only rule.
        assert "critical_path" not in states(finding)
        assert (finding["unlocks"], finding["blocked_by"]) == ([], [])
        assert "Cost only: " in finding["finding"] and why_cost_only in finding["finding"]
        assert "A cost saving only: it is in no latency figure." in finding["size"]["basis"]
    # Whether anyone waits on CPU the traces do not show is said to be unknown, not assumed.
    unknown = [gap for gap in finding["not_measured"] if gap.startswith("Whether the response waits on this CPU")]
    assert len(unknown) == (1 if where.get("traced") == "absent" else 0)


def test_a_cluster_off_the_request_path_keeps_its_own_headroom_whatever_its_cost_categories_say(reported):
    profile = {"env": "prod", "cpu_by_category_pct": {"compression": 8, "serde": 4}}

    result, found = reported(evidence({"ranker": cluster(profile=profile)}))

    # Its serialization is a cost saving, shown beside its headroom and added to no total. Its compression
    # is open: nothing says what the data would cost to move. ranker can run hotter now all the same.
    assert sized(found["g1-ranker-serde"]) == ("applies", "upper_bound", 40_000)
    assert sized(found["g1-ranker-compression"]) == ("not_concluded", "not_sized", None)
    assert found["g1-ranker-compression"]["size"]["if_it_applies"]["usd_per_year"] == 80_000
    assert sized(found["g1-ranker"]) == ("applies", "counted", 600_000)
    assert found["g1-ranker"]["blocked_by"] == []
    assert result["totals"]["G1"] == {**NOTHING_COUNTED, "now": 600_000}
    assert result["totals"]["G2"] == {"after_latency_fix": 0}
    assert result["totals"]["upper_bound_by_cost_category"] == {}
    assert result["totals"]["cost_only_upper_bound_by_cost_category"] == {"serde": 40_000}


@pytest.mark.parametrize(
    "held, conclusion, reason",
    [
        ({"mem_p95_pct": 95}, "does_not_apply", "memory at 95% p95, limit 90%"),
        # Hosts hold a shard, and nothing says how many replicas are spare.
        ({"holds_shard": True}, "not_concluded", "Hosts hold no shard, or hold spare replicas"),
    ],
)
def test_a_cost_saving_needs_hosts_that_can_come_out_like_any_other(held, conclusion, reason, reported):
    profile = {"env": "prod", "cpu_by_category_pct": {"serde": 12}}

    _, found = reported(evidence({"store": cluster(profile=profile, utilization=utilization(**held))}))

    finding = found["g1-store-serde"]
    assert sized(finding) == (conclusion, "not_sized", None)
    assert reason in finding["size"]["basis"]


@pytest.mark.parametrize(
    "tradeoff, conclusion, reason",
    [
        # 5% of the CPU of a cluster that costs $1,000,000 a year is $50,000. Sent uncompressed, 1,000 GB a
        # day at 3x is 2,000 GB a day more: $7,300 a year at a cent a gigabyte.
        (
            {"compressed_gb_per_day": 1000, "ratio": 3, "usd_per_gb": 0.01},
            "applies",
            "$7,300 a year more to move",
        ),
        # 9,000 GB a day at 4x is 27,000 GB a day more: $98,550 a year, against $50,000 of CPU.
        (
            {"compressed_gb_per_day": 9000, "ratio": 4, "usd_per_gb": 0.01},
            "does_not_apply",
            "$98,550 a year more to move (9,000 GB a day at 4x, $0.01 a GB), against $50,000 of CPU",
        ),
        (None, "not_concluded", "does not say how much data it compresses"),
        ({"compressed_gb_per_day": 9000}, "not_concluded", "does not say how much data it compresses"),
    ],
)
def test_less_compression_is_an_opportunity_only_while_it_saves_more_cpu_than_the_data_costs_to_move(
    tradeoff, conclusion, reason, reported
):
    profile = {"env": "prod", "cpu_by_category_pct": {"compression": 5, "serde": 12}}
    tradeoffs = {"compression": tradeoff} if tradeoff else None
    fields = {"tradeoffs": tradeoffs} if tradeoffs else {}

    result, found = reported(evidence({"search-root": cluster(share=30, profile=profile, **fields)}))

    finding = found["g2-search-root-compression"]
    assert finding["conclusion"] == conclusion
    transfer = next(f for f in finding["factors"] if f["factor"] == "transfer_cost")
    assert reason in transfer["basis"]
    # Only compression answers for the cost of moving data: serialization beside it does not.
    assert "transfer_cost" not in states(found["g2-search-root-serde"])
    by_category = result["totals"]["upper_bound_by_cost_category"]
    assert by_category == ({"serde": 120_000, "compression": 50_000} if conclusion == "applies" else {"serde": 120_000})
    asks = [(ask["needs"], ask["clusters"]) for ask in result["deep_dive"]]
    assert asks == ([("compression_transfer", ["search-root"])] if conclusion == "not_concluded" else [])


@pytest.mark.parametrize(
    "changed, conclusion, reason",
    [
        ({"mem_p95_pct": 95}, "does_not_apply", "memory at 95% p95, limit 90%"),
        ({"usd_per_year": None}, "applies", "no cost"),
    ],
)
def test_a_cost_category_gets_no_dollars_where_less_cpu_frees_no_host_or_the_cost_is_not_known(
    changed, conclusion, reason, reported
):
    profile = {"env": "prod", "cpu_by_category_pct": {"serde": 12}}

    _, found = reported(evidence({"feed-api": cluster(share=30, profile=profile, utilization=utilization(**changed))}))

    finding = found["g2-feed-api-serde"]
    assert sized(finding) == (conclusion, "not_sized", None)
    assert reason in finding["size"]["basis"]


def test_a_cost_category_read_from_part_of_a_profile_says_the_share_can_be_higher(reported):
    profile = {"env": "prod", "cpu_by_category_pct": {"serde": 12}, "unresolved_pct": 30}

    _, found = reported(evidence({"ranker": cluster(share=30, profile=profile)}))

    finding = found["g2-ranker-serde"]
    assert finding["size"]["usd_per_year"] == 120_000  # 12% of $1,000,000: what the samples that came back show
    assert "going by the 70% of the samples the profile source returned" in finding["size"]["basis"]
    left_out = "The profile source left out 30% of the samples, so the share, and the dollars with it, can be higher."
    assert left_out in finding["not_measured"]


@pytest.mark.parametrize("share, prefix", [(30, "g2"), (1, "g1")])
def test_a_cost_category_whose_id_is_another_clusters_finding_is_left_out_and_named(share, prefix, reported):
    gc = {"env": "prod", "cpu_by_category_pct": {"gc": 9}}

    # The garbage collection of "api" and the headroom of "api-gc" would share an id, on the path or off it.
    result, found = reported(evidence({"api": cluster(share=share, profile=gc), "api-gc": cluster(share=share)}))

    assert set(found) == {f"{prefix}-api", f"{prefix}-api-gc"}
    assert found[f"{prefix}-api-gc"]["clusters"] == ["api-gc"]
    assert result["notes"] == [f"Cost categories whose id belongs to another cluster's finding (1): {prefix}-api-gc"]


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


@pytest.mark.parametrize(
    "rounds_depend, conclusion, answer",
    [
        (False, "applies", "clear"),
        (True, "does_not_apply", "blocks"),  # a later round uses what an earlier one returned
        (None, "not_concluded", "not_checked"),  # the traces show the rounds, not what flows between them
    ],
)
def test_serial_rounds_can_be_merged_only_if_no_round_uses_what_an_earlier_one_returned(
    rounds_depend, conclusion, answer, reported
):
    rounds = call("feed-api", "feature-store")
    if rounds_depend is None:
        del rounds["rounds_depend"]
    else:
        rounds["rounds_depend"] = rounds_depend

    result, found = reported(evidence({"feed-api": cluster(share=30)}, [rounds]))

    finding = found["g3-feed-api-feature-store"]
    assert (finding["conclusion"], states(finding)) == (conclusion, {"rounds_independent": answer})
    # It is part of the caller's latency fix only where it applies.
    linked = ["g3-feed-api-feature-store"] if conclusion == "applies" else []
    assert found["g2-feed-api"]["blocked_by"] == linked
    if conclusion == "applies":
        assert finding["size"]["ms_off_path"] == 90
    else:
        assert (finding["size"]["kind"], finding["size"].get("ms_off_path")) == ("not_sized", None)
    if conclusion == "not_concluded":
        assert finding["size"]["if_it_applies"]["ms_off_path"] == 90
        # The deep dive is asked about this pair of clusters and no other.
        ask = result["deep_dive"][0]
        assert (ask["needs"], ask["calls"]) == ("call_dependencies", [["feed-api", "feature-store"]])
    else:
        assert result["deep_dive"] == []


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
