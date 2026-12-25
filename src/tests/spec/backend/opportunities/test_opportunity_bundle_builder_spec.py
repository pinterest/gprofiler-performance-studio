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
"""The bundle builder (station 1) against what the backend reads (stations 2 and 3).

The builder lives with the indexer (src/gprofiler_indexer/trace_reports/evidence_bundle.py) and the
checks live in the backend, so nothing but this file stops the two from drifting apart. It builds a
bundle from the builder's own synthetic traces, profile and cluster facts, and puts it through the
backend: the shape check, the grouping, the headroom formula and a whole analyzer run.

The run has two passes, as in production. The first bundle has what every cluster gets, and the
rules find candidates in it whose factors it cannot answer. The builder's second pass fetches what
the result lists under ``deep_dive`` for those clusters, and the rules conclude on the fuller bundle.
"""

import json
import sys
from pathlib import Path

import pytest
from backend.opportunities import contract, ledger
from backend.opportunities.analyzers import serving_headroom, serving_headroom_factors, serving_headroom_findings
from opportunity_support import answered, finding, make_pipeline, run_payload

TRACE_REPORTS = Path(__file__).resolve().parents[4] / "gprofiler_indexer" / "trace_reports"
sys.path.insert(0, str(TRACE_REPORTS))

import evidence_bundle  # noqa: E402
import test_evidence_bundle as fixtures  # noqa: E402


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence_bundle, "log", lambda message: None)
    return fixtures.built(str(tmp_path))


# What the sources of the second pass know, when they are asked.
DEEP_DIVE_FACTS = {
    "clusters": {
        "feed-api-prod": {
            "utilization": {"mem_p95_pct": 50, "disk_p95_pct": 20, "disk_busy_p95_pct": 10, "holds_shard": False},
            # 100 GB a day leave compressed three to one: 200 GB a day more without, $730 a year at a cent a GB.
            "tradeoffs": {"compression": {"compressed_gb_per_day": 100, "ratio": 3, "usd_per_gb": 0.01}},
        },
        # Memory holds its hosts.
        "ranker-prod": {
            "utilization": {"mem_p95_pct": 95, "disk_p95_pct": 20, "disk_busy_p95_pct": 10, "holds_shard": False}
        },
    }
}
DEEP_DIVE_SOURCES = [
    {"type": "table", "label": "host metrics", "answers": ["utilization", "disk_io", "network"], "path": "deep.json"},
    {"type": "table", "label": "owners", "answers": ["shard", "compression_transfer"], "path": "deep.json"},
]


def second_pass(bundle, work, tmp_path):
    """The builder's second pass over a bundle: fetch what the work list names, from the sources above."""
    (tmp_path / "deep.json").write_text(json.dumps(DEEP_DIVE_FACTS))
    cfg, evidence = fixtures.load(str(tmp_path), deep_dive_sources=DEEP_DIVE_SOURCES)
    registry = fixtures.registry_with(fixtures.FakeProfiles({"feed-api": fixtures.PROFILE}))
    return evidence_bundle.deep_dive(bundle, work, cfg, evidence, registry, str(tmp_path), now=fixtures.NOW)


@pytest.fixture
def deepened(bundle, tmp_path):
    """The built bundle after the second pass has fetched what the rules as code said they wait on."""
    return second_pass(bundle, serving_headroom_findings.report(bundle)["deep_dive"], tmp_path)


def test_a_built_bundle_has_the_shape_the_backend_accepts(bundle):
    assert contract.bundle_problems(bundle) == []


def test_the_backend_puts_the_clusters_of_a_built_bundle_in_their_groups(bundle):
    index = serving_headroom.load_index()

    groups = {name: serving_headroom.classify(cluster, index) for name, cluster in bundle["clusters"].items()}

    assert groups == {
        "feed-api-prod": "G2",  # 76% of the request path, and 20% of that waits outside
        "ranker-prod": "G2",  # 14% of the request path
        "search-prod": "G4",  # seen only through its callers
        "batch-prod": None,  # asked for, and in no trace
    }


def test_the_headroom_formula_reads_the_cost_the_builder_worked_out(bundle):
    index = serving_headroom.load_index()
    utilization = bundle["clusters"]["feed-api-prod"]["utilization"]

    # 100 hosts x $0.125 an hour x 8,760 hours = $109,500; x (1 - max(34 / 60, 41 / 75)).
    assert utilization["usd_per_year"] == 109_500
    assert round(serving_headroom.headroom_usd(utilization, index)) == 47_450


def test_the_starter_cost_categories_are_the_ones_the_rule_index_has():
    index = serving_headroom.load_index()

    assert {name for name, _ in evidence_bundle.DEFAULT_COST_CATEGORIES} == set(index.cost_categories)


def test_the_example_config_names_the_needs_the_rule_index_asks_for():
    """A deployment starts from the example. A need spelled another way there would never be fetched."""
    index = serving_headroom.load_index()
    asked_for = {factor["needs"] for factor in index.factors.values()}
    example = evidence_bundle.Evidence(str(TRACE_REPORTS / "config.example.json"))

    answered_there = {need for source in example.deep_dive_sources for need in source["answers"]}

    # The first pass reads utilization, the profile answers the event loop, and only more traces answer traces.
    assert asked_for - answered_there == {"utilization", "event_loop", "traces"}
    assert answered_there <= asked_for


def test_the_example_facts_answer_the_factors_of_freeing_hosts():
    """The example facts file shows every field: what it gives a cluster leaves no such factor open."""
    index = serving_headroom.load_index()
    facts = json.loads((TRACE_REPORTS / "cluster-facts.example.json").read_text())

    def states(name):
        found = {"id": f"g1-{name}", "group": "G1", "rules": ["G1.1", "G1.4", "G1.6"], "clusters": [name]}
        answers = serving_headroom_factors.answers(index, found, {"clusters": facts["clusters"]})
        return {factor: answer.state for factor, answer in answers.items()}

    assert set(states("checkout-prod").values()) == {contract.CLEAR}
    # search-prod holds a shard, and a quarter of its hosts are spare replicas. It gives no memory or disk figures.
    assert states("search-prod")["shard"] == contract.CLEAR
    assert states("search-prod")["memory"] == contract.NOT_CHECKED


def test_the_second_pass_leaves_a_bundle_the_backend_accepts(deepened):
    assert contract.bundle_problems(deepened) == []


def test_findings_from_a_built_bundle_pass_the_recompute_check(deepened, book, clock):
    bundle = deepened
    pipeline = make_pipeline(book, clock)
    headroom = finding(
        "g2-feed-api",
        id="g2-feed-api-prod",
        clusters=["feed-api-prod"],
        size={"kind": "counted", "usd_per_year": 47_450, "basis": "43.3% of hosts freed at 60% average CPU"},
        blocked_by=[],
    )
    serde = finding(
        "g2-feed-api-serde",
        id="g2-feed-api-prod-serde",
        clusters=["feed-api-prod"],
        # 25% of the profile the builder read, of a cluster it priced at $109,500 a year.
        size={"kind": "upper_bound", "usd_per_year": 27_375, "basis": "25% of the cluster's cost"},
        unlocks=[],
    )

    pipeline.ingest_run(run_payload([headroom, serde], bundle=bundle), "analyzer")

    rows = {row["opportunity_id"]: row for row in book.list()}
    assert {name: row["status"] for name, row in rows.items()} == {
        "g2-feed-api-prod": ledger.CHECKED,
        "g2-feed-api-prod-serde": ledger.CHECKED,
    }
    recomputed = rows["g2-feed-api-prod"]["check_result"]["recomputed"]
    assert (recomputed["group"], recomputed["usd_per_year"]) == ("G2", 47_450)
    recomputed = rows["g2-feed-api-prod-serde"]["check_result"]["recomputed"]
    assert (recomputed["category_cpu_pct"], recomputed["usd_per_year"]) == (25.0, 27_375)


def test_a_finding_that_says_more_than_the_first_pass_knows_fails_the_check(bundle, book, clock):
    pipeline = make_pipeline(book, clock)
    # Every factor clear, as in the frozen finding. The first pass has no disk I/O and no word on shards.
    found = finding(
        "g2-feed-api",
        id="g2-feed-api-prod",
        clusters=["feed-api-prod"],
        size={"kind": "counted", "usd_per_year": 47_450, "basis": "43.3% of hosts freed at 60% average CPU"},
        blocked_by=[],
    )

    pipeline.ingest_run(run_payload([found], bundle=bundle), "analyzer")

    row = book.get("g2-feed-api-prod")
    assert row["status"] == ledger.CHECK_FAILED
    problems = " ".join(row["check_result"]["problems"])
    assert "factors.disk_io: says clear, the evidence gives not_checked" in problems
    assert "factors.shard: says clear, the evidence gives not_checked" in problems

    # Saying so is what passes: the same finding with those factors left open, and no size of its own.
    honest = answered(found, memory="not_checked", disk_space="not_checked", disk_io="not_checked", shard="not_checked")
    honest.update(
        when=None, size={"kind": "not_sized", "usd_per_year": None, "basis": "open", "if_it_applies": found["size"]}
    )
    pipeline.ingest_run(run_payload([honest], bundle=bundle), "analyzer")
    assert book.get("g2-feed-api-prod")["status"] == ledger.NOT_CONCLUDED


def test_a_finding_the_built_evidence_does_not_support_fails_the_check(deepened, book, clock):
    bundle = deepened
    pipeline = make_pipeline(book, clock)
    found = finding(
        "g2-feed-api-serde",
        id="g2-feed-api-prod-gc",
        clusters=["feed-api-prod"],
        category="gc",  # the profile has no garbage collection in it
        size={"kind": "upper_bound", "usd_per_year": 4_380, "basis": "4% of the cluster's cost"},
        unlocks=[],
    )

    pipeline.ingest_run(run_payload([found], bundle=bundle), "analyzer")

    row = book.get("g2-feed-api-prod-gc")
    assert row["status"] == ledger.CHECK_FAILED
    assert any("no CPU share for gc" in problem for problem in row["check_result"]["problems"])


def test_the_rules_as_code_find_candidates_in_the_first_pass_and_conclude_after_the_second(
    bundle, book, clock, tmp_path
):
    pipeline = make_pipeline(book, clock)

    # First pass: every cluster gets traces, a profile and the cluster facts, and no more.
    result = serving_headroom_findings.report(bundle)
    pipeline.ingest_run(run_payload(result["opportunities"], bundle=bundle), "analyzer")

    rows = {row["opportunity_id"]: row for row in book.list()}
    assert {name: row["status"] for name, row in rows.items()} == {
        "g2-feed-api-prod": ledger.NOT_CONCLUDED,
        "g2-feed-api-prod-serde": ledger.NOT_CONCLUDED,
        "g2-feed-api-prod-rpc_framework": ledger.NOT_CONCLUDED,
        "g2-feed-api-prod-compression": ledger.NOT_CONCLUDED,
        "g2-ranker-prod": ledger.NOT_CONCLUDED,
        "g4-search-prod-tracing": ledger.CHECKED,  # states what the traces show: its rule has no factor
    }
    assert all(row["usd_per_year"] is None for row in rows.values())
    # What the result asks the second pass for, and for which clusters. search-prod is not among them.
    asked = {entry["needs"]: entry["clusters"] for entry in result["deep_dive"]}
    assert asked == {
        "utilization": ["feed-api-prod", "ranker-prod"],  # memory and disk space
        "disk_io": ["feed-api-prod", "ranker-prod"],
        "shard": ["feed-api-prod", "ranker-prod"],
        "compression_transfer": ["feed-api-prod"],
    }

    # Second pass: the builder fetches that, and the same rules read the fuller bundle.
    bundle = second_pass(bundle, result["deep_dive"], tmp_path)
    result = serving_headroom_findings.report(bundle)
    clock.advance(hours=1)
    pipeline.ingest_run(run_payload(result["opportunities"], bundle=bundle), "analyzer")

    rows = {row["opportunity_id"]: row for row in book.list()}
    assert {name: row["status"] for name, row in rows.items()} == {
        "g2-feed-api-prod": ledger.CHECKED,
        "g2-feed-api-prod-serde": ledger.CHECKED,
        "g2-feed-api-prod-rpc_framework": ledger.CHECKED,
        # 15% of $109,500 is $16,425 of CPU, and moving its data uncompressed would add $730.
        "g2-feed-api-prod-compression": ledger.CHECKED,
        "g2-ranker-prod": ledger.DOES_NOT_APPLY,  # memory at 95% holds its hosts
        "g4-search-prod-tracing": ledger.CHECKED,
    }
    assert result["deep_dive"] == []
    # The same $47,450 of headroom and $27,375 of serialization as the findings written by hand above.
    assert rows["g2-feed-api-prod"]["usd_per_year"] == 47_450
    assert rows["g2-feed-api-prod-serde"]["usd_per_year"] == 27_375
    assert rows["g2-ranker-prod"]["usd_per_year"] is None
    # The builder counted two traces of the surface, and the rules ask for thirty. Where the CPU goes does
    # not rest on the traces, so only the headroom findings are a hypothesis.
    claims = {name: row["finding"]["confidence"] for name, row in rows.items() if name.startswith("g2-")}
    assert {claims["g2-feed-api-prod"], claims["g2-ranker-prod"]} == {"hypothesis"}
    assert claims["g2-feed-api-prod-serde"] == "measured"
