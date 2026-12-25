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
"""Shared by the opportunity tests: the frozen evidence, a ticket system that lives in memory, and a
few steps every scenario repeats. The Postgres integration tests import it too, so the same
scenarios run against both ledgers.
"""

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.opportunities import contract, ledger, tickets
from backend.opportunities.pipeline import Pipeline
from backend.opportunities.policy import parse_policy

FROZEN = Path(__file__).resolve().parent / "frozen" / "serving_demo"
FAMILY = "serving-headroom"


def frozen(name: str) -> Any:
    with open(FROZEN / name) as f:
        return json.load(f)


# What the factors of each frozen finding add up to, by hand from bundle.json. Every other finding applies.
NOT_CONCLUDED = {
    "g1-kv-cache",  # every host holds a shard, and the evidence does not say how many replicas are spare
    "g2-feed-api-compression",  # nothing in the evidence says what its data would cost to move with less compression
    "g1-ranker-compression",  # the same question, for CPU the response does not wait on
}
DOES_NOT_APPLY = {
    "g1-upload-spool",  # disks busy 55% of the time; 165% with the 66.7% of hosts its CPU could spare gone
    "g2-search-root-compression",  # $98,550 a year more to move the data, against $60,000 of CPU
}
# CPU in a cost category where the response does not wait on it: a cost saving only (G1.7), an upper bound.
COST_ONLY = {
    "g1-ranker-serde",  # ranker takes 3% of the request
    "g1-ranker-compression",
    "g1-notif-worker-logging_metrics",  # 91% of its time on the path is spent waiting on the push provider
}


def lands(finding_id: str) -> str:
    """The status a correct frozen finding has once its numbers pass the check."""
    if finding_id in NOT_CONCLUDED:
        return ledger.NOT_CONCLUDED
    return ledger.DOES_NOT_APPLY if finding_id in DOES_NOT_APPLY else ledger.CHECKED


def applying() -> List[str]:
    """The ids of the frozen findings whose rule applies: the ones that go on to be vetted."""
    return [f["id"] for f in frozen("result.json")["opportunities"] if lands(f["id"]) == ledger.CHECKED]


def policy_data(**overrides: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "default_level": "L0",
        "rules": {},
        "min_confidence_for_ticket": 0.8,
        "l1": {"min_verdicts": 10, "min_accept_rate": 0.9, "expert_sample_pct": 20},
        "reraise_size_change_pct": 25,
        "weekly_ticket_cap_per_owner": 5,
        "experts": [],
        "leaders": [],
    }
    data.update(overrides)
    return data


class Clock:
    """A clock the test moves by hand."""

    def __init__(self, start: datetime = datetime(2026, 12, 21, 9, 0, 0)):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class FakeTickets:
    """A ticket system held in memory, behind the same four calls the Jira client makes."""

    def __init__(self) -> None:
        self.issues: Dict[str, Dict[str, Any]] = {}
        self.down = False  # every call fails while True
        self.creates = 0

    def _check(self) -> None:
        if self.down:
            raise tickets.TicketError("the ticket system answered 503")

    def find(self, label: str) -> Optional[tickets.Ticket]:
        self._check()
        for key, issue in self.issues.items():
            if label in issue["labels"]:
                return tickets.Ticket(key, f"https://tickets.example/browse/{key}")
        return None

    def create(self, project: str, summary: str, description: str, labels: List[str]) -> tickets.Ticket:
        self._check()
        self.creates += 1
        key = f"{project}-{len(self.issues) + 1}"
        self.issues[key] = {
            "project": project,
            "summary": summary,
            "description": description,
            "labels": list(labels),
            "comments": [],
            "state": tickets.TicketState("Open", False),
        }
        return tickets.Ticket(key, f"https://tickets.example/browse/{key}")

    def comment(self, key: str, body: str) -> None:
        self._check()
        self.issues[key]["comments"].append(body)

    def state(self, key: str) -> tickets.TicketState:
        self._check()
        return self.issues[key]["state"]

    def close(self, key: str, resolution: str = "Done", closed_at: Optional[datetime] = None) -> None:
        self.issues[key]["state"] = tickets.TicketState("Closed", True, resolution, closed_at)

    def reopen(self, key: str) -> None:
        self.issues[key]["state"] = tickets.TicketState("Open", False)


SETTINGS = tickets.TicketSettings(
    default_project=None,
    owner_projects={
        "ranking-team": "RANK",
        "home-feed-team": "FEED",
        "search-team": "SRCH",
        "notifications-team": "NOTIF",
        "storage-team": "STOR",
    },
    ui_base_url="https://gprofiler.example",
)


def make_pipeline(
    book: ledger.Ledger,
    clock: Any = ledger.utcnow,
    policy: Optional[Dict[str, Any]] = None,
    ticket_client: Optional[tickets.TicketClient] = None,
    settings: tickets.TicketSettings = SETTINGS,
) -> Pipeline:
    parsed = parse_policy(policy or policy_data())
    return Pipeline(book, lambda: parsed, ticket_client, settings, clock)


def run_payload(
    findings: Optional[List[Dict[str, Any]]] = None,
    bundle: Optional[Dict[str, Any]] = None,
    scope: str = "demo",
    **result_extra: Any,
) -> Dict[str, Any]:
    """A run as an analyzer sends it. Defaults to the frozen evidence and the correct findings from it."""
    result = frozen("result.json")
    if findings is not None:
        result = {"opportunities": findings, **result_extra}
    return {
        "analyzer": {"family": FAMILY, "version": "0.3.0"},
        "scope": scope,
        "bundle": bundle if bundle is not None else frozen("bundle.json"),
        "result": result,
    }


def finding(finding_id: str, **changes: Any) -> Dict[str, Any]:
    """One of the correct frozen findings, with some fields changed."""
    found = next(f for f in frozen("result.json")["opportunities"] if f["id"] == finding_id)
    found = copy.deepcopy(found)
    found.update(changes)
    return found


def answered(found: Dict[str, Any], **states: str) -> Dict[str, Any]:
    """A finding with some of its factors answered differently, and the conclusion those answers add up to.

    Its size and timing are left as they are, so a test that needs them to follow sets them itself.
    """
    changed = copy.deepcopy(found)
    for factor in changed["factors"]:
        if factor["factor"] in states:
            factor["state"] = states.pop(factor["factor"])
    changed["factors"] += [{"factor": name, "state": state, "basis": "said so"} for name, state in states.items()]
    changed["conclusion"] = contract.conclusion_of(changed["factors"])
    return changed


def following(found: Dict[str, Any], **states: str) -> Dict[str, Any]:
    """A finding with some factors answered differently, and the size and timing that follow from it.

    Where the rule no longer applies it has no size. Where it is not concluded, the size it had is
    the size it would have.
    """
    changed = answered(found, **states)
    if changed["conclusion"] == contract.APPLIES:
        return changed
    size: Dict[str, Any] = {"kind": "not_sized", "usd_per_year": None, "basis": f"{changed['conclusion']}: see factors"}
    if changed["conclusion"] == contract.NOT_CONCLUDED and found["size"]["kind"] != "not_sized":
        size["if_it_applies"] = found["size"]
    changed.update(size=size, when=None)
    return changed


def resized(bundle: Dict[str, Any], cluster: str, **utilization: Any) -> Dict[str, Any]:
    """The evidence with one cluster's utilization changed."""
    changed = copy.deepcopy(bundle)
    changed["clusters"][cluster]["utilization"].update(utilization)
    return changed


def verify_all(pipeline: Pipeline, verdict: str = "supported", confidence: float = 0.9) -> List[str]:
    """Play the verifier: give every checked row the same verdict."""
    done = []
    for row in pipeline.book.list([ledger.CHECKED]):
        pipeline.record_verification(
            row["opportunity_id"],
            row["last_run_id"],
            verdict,
            confidence,
            "checked against the evidence",
            None,
            "verifier",
        )
        done.append(row["opportunity_id"])
    return done


def accept(pipeline: Pipeline, opportunity_id: str, actor: str = "expert-a") -> Dict[str, Any]:
    row = pipeline.book.get(opportunity_id)
    assert row is not None
    return pipeline.record_verdict(opportunity_id, row["last_run_id"], ledger.ACCEPTED, None, actor)


def events_of(book: ledger.Ledger, opportunity_id: str) -> List[str]:
    return [e["event"] for e in book.events(opportunity_id)]
