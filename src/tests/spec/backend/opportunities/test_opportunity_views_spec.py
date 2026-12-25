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
from opportunity_support import (
    DOES_NOT_APPLY,
    accept,
    applying,
    finding,
    frozen,
    make_pipeline,
    run_payload,
    verify_all,
)


def test_program_review_keeps_vetted_and_draft_dollars_apart_and_adds_only_counted_sizes(book, clock):
    pipeline = make_pipeline(book, clock)
    wrong = finding("g1-ranker", id="g1-account-api", owner="account-team", clusters=["account-api"])
    pipeline.ingest_run(run_payload(frozen("result.json")["opportunities"] + [wrong]), "analyzer")

    before = views.program_review(book)

    # Counted: ranker 900,000, notif-worker 240,000, feed-api 1,312,000, search-root 208,000.
    # Not added: three cost categories of feed-api (744,000 in all, upper bounds), two cost savings off the
    # request path (75,000 in all, upper bounds too), the scorer-gpu fleet cost
    # (3,000,000), a time saving and a finding with no size. The five findings whose rule is not concluded
    # or does not apply are in neither number.
    assert before["totals"]["draft"] == {
        "usd_per_year": 2_660_000,
        "count": 12,
        "by_when": {"now": 1_140_000, "after_latency_fix": 1_520_000},
        "not_added": 8,
    }
    assert before["totals"]["vetted"]["usd_per_year"] == 0
    # The finding the recompute check dropped is counted as dropped and shown to no leader.
    assert "g1-account-api" not in {row["id"] for row in before["rows"]}
    assert before["by_status"] == {
        ledger.CHECKED: 12,
        ledger.NOT_CONCLUDED: 3,
        ledger.DOES_NOT_APPLY: 2,
        ledger.CHECK_FAILED: 1,
    }
    # Largest counted dollars first. The $3,000,000 fleet cost is for scale, so it ranks below every saving.
    ranked = [row["id"] for row in before["rows"]]
    assert ranked[:5] == ["g2-feed-api", "g1-ranker", "g1-notif-worker", "g2-search-root", "g2-feed-api-serde"]
    assert ranked.index("g4-scorer-gpu-memory") > ranked.index("g3-feed-api-feature-store")
    assert {row["stage"] for row in before["rows"]} == {"draft"}

    verify_all(pipeline)
    accept(pipeline, "g1-ranker")
    after = views.program_review(book)["totals"]

    assert (after["vetted"]["usd_per_year"], after["draft"]["usd_per_year"]) == (900_000, 1_760_000)


def test_program_review_lists_what_waits_for_evidence_and_what_was_ruled_out_apart_from_the_opportunities(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")

    review = views.program_review(book)

    listed = {row["id"] for row in review["rows"]}
    waiting = review["not_concluded"]["rows"]
    ruled_out = review["does_not_apply"]["rows"]
    assert listed == set(applying())
    # The one that would be largest comes first: that is where more evidence settles the most.
    assert [row["id"] for row in waiting] == ["g1-kv-cache", "g1-ranker-compression", "g2-feed-api-compression"]
    assert {row["id"] for row in ruled_out} == DOES_NOT_APPLY
    # Neither list carries dollars a reader could add up, and neither has a date to act by.
    for row in waiting + ruled_out:
        assert (row["size_kind"], row["usd_per_year"], row["finding"]["when"]) == ("not_sized", None, None), row["id"]
    # What kv-cache would be worth is kept with the one finding, marked as what it is.
    assert waiting[0]["if_it_applies"] == {
        "kind": "upper_bound",
        "usd_per_year": 576_000,
        "basis": "72% by CPU, if replicas could go",
    }
    assert all(row["if_it_applies"] is None for row in ruled_out)
    assert {row["stage"] for row in waiting} == {"not_concluded"}
    assert {row["stage"] for row in ruled_out} == {"does_not_apply"}


def test_program_review_says_which_evidence_the_open_findings_wait_on_and_what_ruled_the_others_out(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")

    review = views.program_review(book)

    waiting_on = {line["factor"]: line for line in review["not_concluded"]["waiting_on"]}
    assert set(waiting_on) == {"shard", "transfer_cost"}
    # Each line says what to fetch, so the list is the work list of the builder's second pass.
    assert waiting_on["transfer_cost"] == {
        "factor": "transfer_cost",
        "title": "Less compression costs less than it saves",
        "answered_by": "tradeoffs.compression: compressed_gb_per_day, ratio and usd_per_gb",
        "needs": "compression_transfer",
        "findings": 2,  # compression on the request path in feed-api, and off it in ranker
        "clusters": 2,
    }
    blocked_by = [
        (line["factor"], line["findings"], line["clusters"]) for line in review["does_not_apply"]["blocked_by"]
    ]
    # CPU off the request path rules nothing out: it is a cost saving, reported as one.
    assert blocked_by == [("disk_io", 1, 1), ("transfer_cost", 1, 1)]


def test_each_finding_shows_the_answer_to_every_factor_of_its_rules_and_where_the_answer_comes_from(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")

    spool = views.detail(book, pipeline.load_policy(), "g1-upload-spool")["opportunity"]

    assert spool["conclusion"] == "does_not_apply"
    assert [(f["factor"], f["state"]) for f in spool["factors"]] == [
        ("memory", "clear"),
        ("disk_space", "clear"),
        ("disk_io", "blocks"),
        ("network", "clear"),
        ("shard", "clear"),
        ("cpu_under_target", "clear"),
    ]
    disk = spool["factors"][2]
    assert disk["title"] == "Disk I/O keeps up with fewer hosts"
    assert "165%" in disk["basis"]
    assert disk["answered_by"].startswith("utilization.disk_busy_p95_pct")
    assert views.detail(book, pipeline.load_policy(), "g1-ranker")["opportunity"]["conclusion"] == "applies"


def test_the_last_run_says_how_many_of_its_findings_apply_are_open_and_do_not_apply(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")

    run = views.program_review(book)["runs"][0]

    assert (run["received"], run["checked"]) == (17, 17)
    assert (run["applies"], run["not_concluded"], run["does_not_apply"]) == (12, 3, 2)


def test_each_rules_record_says_how_many_of_its_findings_apply_are_open_and_were_ruled_out(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")

    record = {line["rule"]: line for line in views.rules(book, pipeline.load_policy())}

    def conclusions(rule):
        line = record[rule]
        return line["checked"], line["applies"], line["not_concluded"], line["does_not_apply"]

    # Fourteen findings rest on G1.4, whether hosts can come out: four clusters that run cold, two the
    # response waits on, and eight cost categories. Nine apply.
    assert conclusions("G1.4") == (14, 9, 3, 2)
    # Five cost categories on the request path: three apply, compression in feed-api waits for what its
    # data costs to move, and in search-root it costs more than the CPU.
    assert conclusions("G2.2") == (5, 3, 1, 1)
    # Three off it, each a cost saving only: compression in ranker waits for the same answer.
    assert conclusions("G1.7") == (3, 2, 1, 0)
    assert conclusions("G3.1") == (1, 1, 0, 0)


def test_each_row_says_what_kind_of_opportunity_it_is_so_kinds_can_be_added_up_across_services(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload(), "analyzer")

    review = views.program_review(book)
    everything = review["rows"] + review["not_concluded"]["rows"] + review["does_not_apply"]["rows"]
    kinds = {row["id"]: row["kind"] for row in everything}

    # Serialization CPU is one kind across the services the response waits on, and another across the ones
    # it does not: the second saves cost only, so the two are never on one line.
    assert kinds["g2-feed-api-serde"] == {
        "group": "G2",
        "rule": "G2.2",
        "rule_title": "CPU by cost category",
        "category": "serde",
        "category_title": "Serialization",
    }
    assert kinds["g1-ranker-serde"] == {
        "group": "G1",
        "rule": "G1.7",
        "rule_title": "CPU by cost category, cost only",
        "category": "serde",
        "category_title": "Serialization",
    }
    # Compression is of the same kind in ranker whatever its factors add up to: it is open there.
    assert kinds["g1-ranker-compression"] == {
        **kinds["g1-ranker-serde"],
        "category": "compression",
        "category_title": "Compression",
    }
    assert (kinds["g2-feed-api"]["rule"], kinds["g2-feed-api"]["category"]) == ("G2.1", None)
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
    # Only findings whose rule applies are put to an expert.
    assert set(queue) == set(applying())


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
    assert work["remaining"] == 9  # twelve findings apply; the other five are never sent to the verifier
    feed = work["pending"][0]
    assert feed["context"]["clusters"]["feed-api"]["utilization"]["cpu_p95_pct"] == 34
    assert {call["callee"] for call in feed["context"]["calls"]} == {"feature-store", "ranker"}
    # The other findings on the same cluster are there to cross-check against: its calls, and where its CPU goes,
    # the open one included and marked as open.
    siblings = {sibling["id"]: sibling["conclusion"] for sibling in feed["context"]["siblings"]}
    assert siblings == {
        "g3-feed-api-feature-store": "applies",
        "g2-feed-api-serde": "applies",
        "g2-feed-api-rpc_framework": "applies",
        "g2-feed-api-gc": "applies",
        "g2-feed-api-compression": "not_concluded",
    }
    assert feed["context"]["run"]["windows"]["traces"] == "2026-12-14/2026-12-20"
    # It gets the rules the finding rests on, and with each the factors the finding had to answer.
    assert {rule["id"]: rule["factors"] for rule in feed["rules"]} == {
        "G2.1": [],
        "G2.7": ["cpu_under_target"],
        "G1.4": ["memory", "disk_space", "disk_io", "network", "shard"],
    }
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
