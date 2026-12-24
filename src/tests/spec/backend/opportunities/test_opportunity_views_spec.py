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
"""What each reader is shown: leaders, experts, owners and the verifier agent."""

from backend.opportunities import ledger, views
from opportunity_support import accept, finding, frozen, make_pipeline, run_payload, verify_all


def test_program_review_keeps_vetted_and_draft_dollars_apart_and_adds_only_counted_sizes(book, clock):
    pipeline = make_pipeline(book, clock)
    wrong = finding("g1-ranker", id="g1-account-api", owner="account-team", clusters=["account-api"])
    pipeline.ingest_run(run_payload(frozen("result.json")["opportunities"] + [wrong]), "analyzer")

    before = views.program_review(book)

    # Counted: ranker 900,000, notif-worker 240,000, feed-api 1,312,000, search-root 208,000.
    # Not added: the kv-cache upper bound (576,000), the scorer-gpu fleet cost (3,000,000), a time saving.
    assert before["totals"]["draft"] == {
        "usd_per_year": 2_660_000,
        "count": 8,
        "by_when": {"now": 1_140_000, "after_latency_fix": 1_520_000},
        "not_added": 4,
    }
    assert before["totals"]["vetted"]["usd_per_year"] == 0
    # The finding the recompute check dropped is counted as dropped and shown to no leader.
    assert "g1-account-api" not in {row["id"] for row in before["rows"]}
    assert before["by_status"] == {ledger.CHECKED: 8, ledger.CHECK_FAILED: 1}
    # Largest counted dollars first. The $3,000,000 fleet cost is for scale, so it ranks below every saving.
    ranked = [row["id"] for row in before["rows"]]
    assert ranked[:5] == ["g2-feed-api", "g1-ranker", "g1-notif-worker", "g2-search-root", "g1-kv-cache"]
    assert ranked.index("g4-scorer-gpu-memory") > ranked.index("g3-feed-api-feature-store")
    assert {row["stage"] for row in before["rows"]} == {"draft"}

    verify_all(pipeline)
    accept(pipeline, "g1-ranker")
    after = views.program_review(book)["totals"]

    assert (after["vetted"]["usd_per_year"], after["draft"]["usd_per_year"]) == (900_000, 1_760_000)


def test_each_row_says_what_kind_of_opportunity_it_is_so_kinds_can_be_added_up_across_services(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")

    kinds = {row["id"]: row["kind"] for row in views.program_review(book)["rows"]}

    # feed-api cites G2.2 and G2.7 and names serde: it counts under the rule it rests on, and its category.
    assert kinds["g2-feed-api"] == {
        "group": "G2",
        "rule": "G2.2",
        "rule_title": "CPU by cost category",
        "category": "serde",
        "category_title": "Serialization",
    }
    # kv-cache cites G1.1, G1.4 and G1.6: one kind, the first rule of its own group.
    assert kinds["g1-kv-cache"] == {
        "group": "G1",
        "rule": "G1.1",
        "rule_title": "Off the path",
        "category": None,
        "category_title": None,
    }
    assert (kinds["g1-notif-worker"]["rule"], kinds["g2-search-root"]["rule"]) == ("G1.2", "G2.1")


def test_a_leaders_choice_puts_an_opportunity_at_the_top_of_the_experts_queue(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")
    verify_all(pipeline)

    pipeline.set_priority("g2-search-root", "pursue", "search is the Q1 focus", "leader-a")

    queue = [row["id"] for row in views.vetting(book)["queue"]]
    assert queue[:3] == ["g2-search-root", "g2-feed-api", "g1-ranker"]
    assert len(queue) == 8


def test_the_vetting_view_shows_experts_what_the_checks_and_the_verifier_threw_out(book, clock):
    pipeline = make_pipeline(book, clock)
    wrong = finding("g1-ranker", id="g1-account-api", owner="account-team", clusters=["account-api"])
    run_id = pipeline.ingest_run(run_payload([finding("g1-ranker"), finding("g2-search-root"), wrong]), "analyzer")[
        "run_id"
    ]
    assert views.vetting(book)["waiting_for_verifier"] == 2
    pipeline.record_verification("g1-ranker", run_id, "refuted", 0.9, "the floor is a launch hold", None, "verifier")
    pipeline.record_verification("g2-search-root", run_id, "supported", 0.9, "holds", None, "verifier")

    view = views.vetting(book)

    assert [row["id"] for row in view["queue"]] == ["g2-search-root"]
    assert {row["id"]: row["status"] for row in view["dropped"]} == {
        "g1-ranker": ledger.REFUTED,
        "g1-account-api": ledger.CHECK_FAILED,
    }
    assert view["waiting_for_verifier"] == 0


def test_owners_see_only_what_was_vetted_for_their_own_services(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")
    verify_all(pipeline)
    accept(pipeline, "g1-ranker")
    accept(pipeline, "g2-feed-api")

    ranking = views.my_services(book, "ranking-team")
    everyone = views.my_services(book, None)

    assert [row["id"] for row in ranking["rows"]] == ["g1-ranker"]
    # feed-api's other finding still waits for an expert, so its owner does not see it yet.
    assert [row["id"] for row in views.my_services(book, "home-feed-team")["rows"]] == ["g2-feed-api"]
    assert {owner["owner"]: owner["open"] for owner in everyone["owners"]} == {"home-feed-team": 1, "ranking-team": 1}
    assert views.my_services(book, "search-team")["rows"] == []


def test_the_verifier_gets_each_checked_finding_with_its_evidence_and_the_other_findings_on_its_clusters(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")

    work = views.pending_verification(book, pipeline.load_policy(), limit=3)

    assert [item["opportunity"]["id"] for item in work["pending"]] == ["g2-feed-api", "g1-ranker", "g1-notif-worker"]
    assert work["remaining"] == 5
    feed = work["pending"][0]
    assert feed["context"]["clusters"]["feed-api"]["utilization"]["cpu_p95_pct"] == 34
    assert {call["callee"] for call in feed["context"]["calls"]} == {"feature-store", "ranker"}
    # The call finding on the same cluster is there to cross-check against.
    assert [sibling["id"] for sibling in feed["context"]["siblings"]] == ["g3-feed-api-feature-store"]
    assert feed["context"]["run"]["windows"]["traces"] == "2026-12-14/2026-12-20"
    assert [rule["id"] for rule in feed["rules"]] == ["G2.2", "G2.7"]
    assert all(rule["level"] == "L0" for rule in feed["rules"])


def test_detail_gives_the_history_and_what_a_reader_needs_to_reprice_the_size(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")
    verify_all(pipeline)

    detail = views.detail(book, pipeline.load_policy(), "g1-ranker")

    assert [event["event"] for event in detail["events"]] == ["proposed", "checked", "verdict_supported", "gated"]
    assert detail["opportunity"]["pricing"] == {
        "cluster_usd_per_year": 1_500_000,
        "hosts": 250,
        "instance_types": ["m7g.2xlarge"],
    }
    assert detail["opportunity"]["stand_in_profile"] is False
    assert views.detail(book, pipeline.load_policy(), "g1-notif-worker")["opportunity"]["stand_in_profile"] is True
    assert views.detail(book, pipeline.load_policy(), "g1-nothing") is None
