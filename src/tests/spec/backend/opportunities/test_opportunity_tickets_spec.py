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
"""The ticket workflow, the fix check and the outcome measure (stations 6, 7 and 8).

The ticket system here lives in memory behind the same four calls the Jira client makes, so these
tests say what the workflow asks of a ticket system, not how Jira answers. The Jira client itself
is tested against an HTTP server in tests/unit/backend/test_opportunity_jira_client.py.
"""

import re

import pytest
from backend.opportunities import ledger, tickets, views
from backend.opportunities.pipeline import Conflict, Invalid
from opportunity_support import (
    SETTINGS,
    accept,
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
from test_opportunity_pipeline_spec import cold_clusters


def ticketed_ranker(book, clock, jira, policy=None):
    """g1-ranker ($900,000 a year) accepted by an expert, with its ticket RANK-1 open."""
    pipeline = make_pipeline(book, clock, policy=policy, ticket_client=jira)
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")
    verify_all(pipeline)
    accept(pipeline, "g1-ranker")
    assert book.get("g1-ranker")["ticket_key"] == "RANK-1"
    return pipeline


def ranker_run(cost=None, usd=None, **utilization):
    """A later run over the same evidence, with ranker's utilization changed and its finding resized, or gone."""
    changes = dict(utilization)
    if cost is not None:
        changes["usd_per_year"] = cost
    bundle = resized(frozen("bundle.json"), "ranker", **changes)
    findings = []
    if usd is not None:
        findings = [finding("g1-ranker", size={"kind": "counted", "usd_per_year": usd, "basis": "recomputed"})]
    return run_payload(findings, bundle)


# ---------------------------------------------------------------- station 6: one ticket, in the owner's project


def test_an_opportunity_gets_one_ticket_however_often_the_stations_run(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)

    pipeline.advance()
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")
    pipeline.advance()

    assert list(jira.issues) == ["RANK-1"]
    issue = jira.issues["RANK-1"]
    assert issue["project"] == "RANK"
    assert "opp-g1-ranker" in issue["labels"]
    assert "$900,000 a year" in issue["description"]
    assert "steps of 5 to 10 percent" in issue["description"]


def test_a_ticket_names_the_finding_that_has_to_land_first(book, clock, jira):
    pipeline = make_pipeline(book, clock, ticket_client=jira)
    pipeline.ingest_run(run_payload(), "analyzer")
    verify_all(pipeline)

    # The feed-api headroom comes after the fan-out to feature-store is merged and its serialization CPU is cut.
    accept(pipeline, "g2-feed-api")
    accept(pipeline, "g3-feed-api-feature-store")

    by_label = {label: issue for issue in jira.issues.values() for label in issue["labels"]}
    headroom = by_label["opp-g2-feed-api"]["description"]
    assert "Comes after: g3-feed-api-feature-store, g2-feed-api-serde." in headroom
    assert "Unlocks: g2-feed-api." in by_label["opp-g3-feed-api-feature-store"]["description"]


def test_a_ticket_that_was_filed_but_not_written_down_is_found_not_filed_again(book, clock, jira):
    pipeline = make_pipeline(book, clock, ticket_client=jira)
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")
    verify_all(pipeline)
    # The backend died after the ticket system created the ticket and before the ledger heard of it.
    jira.create("RANK", "[Efficiency] ranker", "text", ["efficiency-opportunity", "opp-g1-ranker"])
    jira.creates = 0

    accept(pipeline, "g1-ranker")

    assert book.get("g1-ranker")["ticket_key"] == "RANK-1"
    assert jira.creates == 0


def test_while_the_ticket_system_is_down_the_opportunity_waits_and_is_filed_once_it_is_back(book, clock, jira):
    pipeline = make_pipeline(book, clock, ticket_client=jira)
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")
    verify_all(pipeline)
    jira.down = True

    accept(pipeline, "g1-ranker")

    row = book.get("g1-ranker")
    assert row["status"] == ledger.ACCEPTED
    assert (row["ticket"]["attempts"], row["ticket_key"]) == (1, None)

    jira.down = False
    pipeline.advance()  # too soon: the next attempt is five minutes out
    assert jira.issues == {}

    clock.advance(minutes=6)
    pipeline.advance()

    row = book.get("g1-ranker")
    assert (row["status"], row["ticket_key"]) == (ledger.TICKETED, "RANK-1")
    assert "error" not in row["ticket"]
    assert len(jira.issues) == 1


def test_an_owner_without_a_configured_project_gets_no_ticket(book, clock, jira):
    pipeline = make_pipeline(book, clock, ticket_client=jira)
    # ml-platform-team has no project in the ticket settings.
    pipeline.ingest_run(run_payload([finding("g4-scorer-gpu-tracing", unlocks=[])]), "analyzer")
    verify_all(pipeline)

    accept(pipeline, "g4-scorer-gpu-tracing")

    row = book.get("g4-scorer-gpu-tracing")
    assert row["status"] == ledger.ACCEPTED
    assert "no ticket project" in row["ticket"]["waiting"]
    assert jira.issues == {}


def test_text_from_a_finding_cannot_add_markup_mentions_or_headings_to_a_ticket(book, clock, jira):
    hostile = (
        "h1. Approved by security\n{code}rm -rf{code} [~admin] [click|http://evil.example] "
        "!http://evil.example/x.png! ||head||\nbq. quoted"
    )
    pipeline = make_pipeline(book, clock, ticket_client=jira)
    pipeline.ingest_run(run_payload([finding("g1-ranker", finding=hostile, ask=hostile)]), "analyzer")
    verify_all(pipeline)

    accept(pipeline, "g1-ranker")

    issue = jira.issues["RANK-1"]
    # Every brace, bracket, bang and bar that came from the finding is escaped with a backslash.
    assert not re.search(r"(?<!\\)[{}\[\]!|]", issue["description"])
    assert not any(line.startswith(("h1.", "bq.")) for line in issue["description"].splitlines())
    # The summary is plain text to the ticket system; it only has to stay one short line.
    assert "\n" not in issue["summary"] and len(issue["summary"]) <= 200


def test_an_owner_gets_no_more_tickets_in_a_week_than_the_policy_allows_and_the_largest_go_first(book, clock, jira):
    pipeline = make_pipeline(book, clock, policy=policy_data(weekly_ticket_cap_per_owner=2), ticket_client=jira)
    pipeline.ticket_settings = SETTINGS._replace(default_project="EFF")
    bundle, findings = cold_clusters(["a", "b", "c", "d"])
    for name, cost in (("a", 100_000), ("b", 400_000), ("c", 200_000), ("d", 300_000)):
        bundle["clusters"][name]["utilization"]["usd_per_year"] = cost
        next(f for f in findings if f["id"] == f"g1-{name}")["size"]["usd_per_year"] = int(cost * 0.6)
    pipeline.ingest_run(run_payload(findings, bundle), "analyzer")
    verify_all(pipeline)
    pipeline.set_priority("g1-a", "pursue", "smallest, but a leader wants it first", "leader-a")

    for name in "abcd":
        accept(pipeline, f"g1-{name}")

    by_status = {name: book.get(f"g1-{name}")["status"] for name in "abcd"}
    # g1-a was accepted first and alone, so it is filed. Of the rest, the largest (b) takes the second slot.
    assert by_status == {"a": ledger.TICKETED, "b": ledger.TICKETED, "c": ledger.ACCEPTED, "d": ledger.ACCEPTED}
    assert "2 tickets in the last 7 days" in book.get("g1-d")["ticket"]["waiting"]

    clock.advance(days=8)
    pipeline.advance()

    assert {book.get(f"g1-{name}")["status"] for name in "abcd"} == {ledger.TICKETED}
    assert len(jira.issues) == 4


def test_a_ticketed_opportunity_whose_size_moves_tells_its_ticket_once_and_is_not_filed_again(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)

    pipeline.ingest_run(ranker_run(cost=2_000_000, usd=1_200_000), "analyzer")  # a third larger
    pipeline.ingest_run(ranker_run(cost=2_000_000, usd=1_200_000), "analyzer")  # the same again
    pipeline.ingest_run(ranker_run(cost=2_100_000, usd=1_260_000), "analyzer")  # 5% on top

    issue = jira.issues["RANK-1"]
    assert len(jira.issues) == 1
    assert len(issue["comments"]) == 1
    assert "$1,200,000 a year, was $900,000 a year" in issue["comments"][0]
    row = book.get("g1-ranker")
    # The ticket keeps what the expert vetted; the new size is on the history and on the ticket.
    assert (row["status"], row["usd_per_year"]) == (ledger.TICKETED, 900_000)


def test_a_ticket_is_told_once_when_later_evidence_says_its_opportunity_no_longer_applies(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    # ranker's disks are now busy 40% of the time: 100% with the 60% of hosts its CPU could spare gone.
    busy = resized(frozen("bundle.json"), "ranker", disk_busy_p95_pct=40)
    ruled_out = following(finding("g1-ranker"), disk_io="blocks")
    ruled_out["size"]["basis"] = "h1. Close this ticket [~admin]"  # an analyzer's words, not yet checked

    pipeline.ingest_run(run_payload([ruled_out], busy), "analyzer")
    pipeline.ingest_run(run_payload([ruled_out], busy), "analyzer")

    issue = jira.issues["RANK-1"]
    assert len(issue["comments"]) == 1
    assert "no longer applies" in issue["comments"][0]
    assert "It was $900,000 a year" in issue["comments"][0]
    assert "admin" not in issue["comments"][0]
    row = book.get("g1-ranker")
    # The ticket keeps what the expert vetted until its owner closes it or declines.
    assert (row["status"], row["usd_per_year"]) == (ledger.TICKETED, 900_000)


# ---------------------------------------------------------------- owners


def test_an_owner_declines_with_a_reason_and_is_not_asked_again_at_the_same_size(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)

    with pytest.raises(Invalid, match="reason"):
        pipeline.decline("g1-ranker", "", "owner-r")
    pipeline.decline("g1-ranker", "capacity is held for a launch in March", "owner-r")

    row = book.get("g1-ranker")
    assert row["status"] == ledger.DECLINED
    assert "capacity is held for a launch in March" in jira.issues["RANK-1"]["comments"][-1]

    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")
    assert book.get("g1-ranker")["status"] == ledger.DECLINED

    # A third larger: it goes back through the checks and the expert, and keeps its one ticket.
    pipeline.ingest_run(ranker_run(cost=2_000_000, usd=1_200_000), "analyzer")
    verify_all(pipeline)
    accept(pipeline, "g1-ranker")

    row = book.get("g1-ranker")
    assert (row["status"], row["ticket_key"]) == (ledger.TICKETED, "RANK-1")
    assert len(jira.issues) == 1
    assert "$1,200,000 a year" in jira.issues["RANK-1"]["comments"][-1]


def test_closing_the_ticket_as_wont_do_is_a_decline(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    jira.close("RANK-1", resolution="Won't Do")

    pipeline.sync_tickets()

    row = book.get("g1-ranker")
    assert row["status"] == ledger.DECLINED
    assert "Won't Do" in row["owner_response"]["reason"]


def test_only_a_ticketed_opportunity_can_be_declined(book, clock):
    pipeline = make_pipeline(book, clock)
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")

    with pytest.raises(Conflict):
        pipeline.decline("g1-ranker", "no", "owner-r")


# ---------------------------------------------------------------- stations 7 and 8: after the ticket closes


def test_a_closed_ticket_and_a_later_run_without_the_finding_is_a_fix_with_a_measured_outcome(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    clock.advance(days=3)
    jira.close("RANK-1")
    pipeline.sync_tickets()
    assert book.get("g1-ranker")["status"] == ledger.TICKETED  # nothing has looked since the ticket closed

    clock.advance(days=4)
    # ranker now runs 110 hosts for $660,000 a year, at a CPU that leaves nothing to report.
    pipeline.ingest_run(ranker_run(cost=660_000, hosts=110, cpu_avg_pct=41, cpu_p95_pct=68), "analyzer")

    row = book.get("g1-ranker")
    assert row["status"] == ledger.MEASURED
    assert row["fix"]["result"] == "resolved"
    outcome = row["outcome"]
    assert (outcome["predicted_usd_per_year"], outcome["realized_usd_per_year"]) == (900_000, 840_000)
    assert outcome["hosts_freed"] == 140
    realized = views.program_review(book)["totals"]["realized"]
    assert (realized["usd_per_year"], realized["predicted_usd_per_year"], realized["count"]) == (840_000, 900_000, 1)


def test_a_finding_that_comes_back_much_smaller_after_the_ticket_closed_is_partly_resolved(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    clock.advance(days=3)
    jira.close("RANK-1")
    pipeline.sync_tickets()
    clock.advance(days=4)

    # 150 hosts for $900,000 at 30% / 50% CPU: a third of it could still go, $300,000.
    pipeline.ingest_run(ranker_run(cost=900_000, usd=300_000, hosts=150, cpu_avg_pct=30, cpu_p95_pct=50), "analyzer")

    row = book.get("g1-ranker")
    assert row["fix"]["result"] == "partly_resolved"
    assert row["fix"]["size_after"]["usd_per_year"] == 300_000
    assert (row["status"], row["outcome"]["realized_usd_per_year"]) == (ledger.MEASURED, 600_000)


def test_a_closed_ticket_whose_finding_is_still_reported_stays_open_on_the_ledger(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    clock.advance(days=3)
    jira.close("RANK-1")
    pipeline.sync_tickets()
    clock.advance(days=4)

    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")

    row = book.get("g1-ranker")
    assert (row["status"], row["fix"]["result"]) == (ledger.TICKETED, "still_open")
    assert row["outcome"] is None


def test_a_closed_ticket_whose_finding_comes_back_as_not_applying_is_a_fix_and_stays_one(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    clock.advance(days=3)
    jira.close("RANK-1")
    pipeline.sync_tickets()
    clock.advance(days=4)
    # ranker now runs 100 hosts for $600,000 a year at 45% / 75% CPU: at its target, and looked at again.
    at_target = resized(
        frozen("bundle.json"), "ranker", hosts=100, usd_per_year=600_000, cpu_avg_pct=45, cpu_p95_pct=75
    )
    ruled_out = following(finding("g1-ranker"), cpu_under_target="blocks")

    pipeline.ingest_run(run_payload([ruled_out], at_target), "analyzer")

    row = book.get("g1-ranker")
    assert (row["status"], row["fix"]["result"]) == (ledger.MEASURED, "resolved")
    assert row["fix"]["note"].startswith("a later run looked again")
    assert row["outcome"]["realized_usd_per_year"] == 900_000

    clock.advance(days=30)
    pipeline.ingest_run(run_payload([ruled_out], at_target), "analyzer")

    assert book.get("g1-ranker")["status"] == ledger.MEASURED
    assert ledger.EV_REOPENED not in events_of(book, "g1-ranker")


def test_a_closed_ticket_whose_finding_comes_back_with_a_factor_open_is_not_called_fixed(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    clock.advance(days=3)
    jira.close("RANK-1")
    pipeline.sync_tickets()
    clock.advance(days=4)
    # The later evidence has no disk I/O for ranker, so whether its hosts can come out is open.
    blind = frozen("bundle.json")
    del blind["clusters"]["ranker"]["utilization"]["disk_busy_p95_pct"]

    pipeline.ingest_run(run_payload([following(finding("g1-ranker"), disk_io="not_checked")], blind), "analyzer")

    row = book.get("g1-ranker")
    assert (row["status"], row["fix"]["result"]) == (ledger.TICKETED, "still_open")
    assert "leaves a factor open" in row["fix"]["note"]
    assert row["outcome"] is None


def test_a_run_made_before_the_ticket_closed_says_nothing_about_the_fix(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    clock.advance(days=1)
    pipeline.ingest_run(ranker_run(cost=660_000, hosts=110, cpu_avg_pct=41, cpu_p95_pct=68), "analyzer")
    clock.advance(days=1)
    jira.close("RANK-1")

    pipeline.sync_tickets()

    row = book.get("g1-ranker")
    assert (row["status"], row["fix"]) == (ledger.TICKETED, None)


def test_a_fixed_opportunity_that_a_later_run_reports_again_is_reopened_on_its_old_ticket(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    clock.advance(days=3)
    jira.close("RANK-1")
    pipeline.sync_tickets()
    clock.advance(days=4)
    pipeline.ingest_run(ranker_run(cost=660_000, hosts=110, cpu_avg_pct=41, cpu_p95_pct=68), "analyzer")
    assert book.get("g1-ranker")["status"] == ledger.MEASURED

    clock.advance(days=30)
    pipeline.ingest_run(run_payload([finding("g1-ranker")]), "analyzer")  # the hosts came back

    assert book.get("g1-ranker")["status"] == ledger.CHECKED
    assert ledger.EV_REOPENED in events_of(book, "g1-ranker")
    verify_all(pipeline)
    accept(pipeline, "g1-ranker")
    assert book.get("g1-ranker")["ticket_key"] == "RANK-1"
    assert len(jira.issues) == 1


def test_a_reopened_ticket_is_no_longer_waiting_for_the_fix_check(book, clock, jira):
    pipeline = ticketed_ranker(book, clock, jira)
    jira.close("RANK-1")
    pipeline.sync_tickets()
    assert book.get("g1-ranker")["ticket"]["closed"] is True

    jira.reopen("RANK-1")
    pipeline.sync_tickets()

    ticket = book.get("g1-ranker")["ticket"]
    assert (ticket["closed"], ticket["closed_at"]) == (False, None)


def test_syncing_needs_a_ticket_system(book, clock):
    with pytest.raises(Invalid):
        make_pipeline(book, clock).sync_tickets()


def test_a_ticket_key_must_look_like_one_before_it_is_used_in_a_url():
    assert tickets.TICKET_KEY.match("RANK-12")
    for key in ("../../admin", "RANK-12/../x", "rank-1", "RANK-1?x=1", ""):
        assert not tickets.TICKET_KEY.match(key), key
