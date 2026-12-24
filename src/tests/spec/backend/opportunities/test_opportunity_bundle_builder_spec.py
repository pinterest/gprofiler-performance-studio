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
"""

import sys
from pathlib import Path

import pytest
from backend.opportunities import contract, ledger
from backend.opportunities.analyzers import serving_headroom, serving_headroom_findings
from opportunity_support import finding, make_pipeline, run_payload

TRACE_REPORTS = Path(__file__).resolve().parents[4] / "gprofiler_indexer" / "trace_reports"
sys.path.insert(0, str(TRACE_REPORTS))

import evidence_bundle  # noqa: E402
import test_evidence_bundle as fixtures  # noqa: E402


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence_bundle, "log", lambda message: None)
    return fixtures.built(str(tmp_path))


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


def test_a_finding_from_a_built_bundle_passes_the_recompute_check(bundle, book, clock):
    pipeline = make_pipeline(book, clock)
    found = finding(
        "g2-feed-api",
        id="g2-feed-api-prod",
        clusters=["feed-api-prod"],
        category="serde",  # 25% of the profile the builder read
        size={"kind": "counted", "usd_per_year": 47_450, "basis": "43.3% of hosts freed at 60% average CPU"},
        blocked_by=[],
    )

    pipeline.ingest_run(run_payload([found], bundle=bundle), "analyzer")

    row = book.get("g2-feed-api-prod")
    assert row["status"] == ledger.CHECKED, row["check_result"]
    assert row["check_result"]["recomputed"]["group"] == "G2"
    assert row["check_result"]["recomputed"]["usd_per_year"] == 47_450
    assert row["check_result"]["recomputed"]["category_cpu_pct"] == 25.0


def test_a_finding_the_built_evidence_does_not_support_fails_the_check(bundle, book, clock):
    pipeline = make_pipeline(book, clock)
    found = finding(
        "g2-feed-api",
        id="g2-feed-api-prod",
        clusters=["feed-api-prod"],
        category="gc",  # the profile has no garbage collection in it
        size={"kind": "counted", "usd_per_year": 47_450, "basis": "43.3% of hosts freed at 60% average CPU"},
        blocked_by=[],
    )

    pipeline.ingest_run(run_payload([found], bundle=bundle), "analyzer")

    row = book.get("g2-feed-api-prod")
    assert row["status"] == ledger.CHECK_FAILED
    assert any("no CPU share for gc" in problem for problem in row["check_result"]["problems"])


def test_the_rules_as_code_read_a_built_bundle_and_the_check_passes_what_they_report(bundle, book, clock):
    pipeline = make_pipeline(book, clock)

    result = serving_headroom_findings.report(bundle)
    pipeline.ingest_run(run_payload(result["opportunities"], bundle=bundle), "analyzer")

    rows = {row["opportunity_id"]: row for row in book.list()}
    assert {name: row["status"] for name, row in rows.items()} == {
        "g2-feed-api-prod": ledger.CHECKED,
        "g2-ranker-prod": ledger.CHECKED,
        "g4-search-prod-tracing": ledger.CHECKED,
    }
    # The same $47,450 and the same 25% of CPU in serialization as the finding written by hand above.
    assert rows["g2-feed-api-prod"]["usd_per_year"] == 47_450
    assert rows["g2-feed-api-prod"]["finding"]["category"] == "serde"
    # The builder counted two traces of the surface, and the rules ask for thirty.
    assert {row["finding"]["confidence"] for name, row in rows.items() if name.startswith("g2-")} == {"hypothesis"}
