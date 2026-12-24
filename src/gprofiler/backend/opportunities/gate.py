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
"""Station 5, the confidence gate: code decides where a verified finding goes next.

The gate reads three things and nothing else: the policy file, the verifier's verdict and
confidence, and each rule's record on the ledger. No agent sets its own level.

    refuted by the verifier            -> refuted; it never becomes a ticket
    anything at L0                     -> gated; it waits for an efficiency expert
    every rule at L1, with its record  -> accepted; the ticket workflow files it, experts review a sample

A finding is at L1 only if every rule behind it is. One reason is enough to hold it at L0: a rule
the policy keeps at L0, a rule without a track record, a verifier that saw a conflict or was not
confident, or a profile that stands in for prod.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any, Dict, List, NamedTuple

from backend.opportunities import contract, ledger, scorecard
from backend.opportunities.ledger import Event
from backend.opportunities.policy import L0, L1, Policy

ACTOR = "station:gate"

EXPERT_REVIEW = "expert_review"
TICKET = "ticket"
DROPPED = "dropped"


class Decision(NamedTuple):
    status: str
    gate: Dict[str, Any]


def _sampled(opportunity_id: str, run_id: str, percent: float) -> bool:
    """A stable pick, so running the gate again does not change which findings experts sample."""
    digest = hashlib.sha256(f"{opportunity_id}:{run_id}".encode()).hexdigest()
    return int(digest[:8], 16) % 100 < percent


def decide(row: Dict[str, Any], policy: Policy, records: Dict[scorecard.RuleKey, Dict[str, int]]) -> Decision:
    verification = row["verification"]
    if verification["verdict"] == contract.REFUTED:
        return Decision(ledger.REFUTED, {"level": None, "route": DROPPED, "reasons": ["the verifier refuted it"]})

    family = ledger.family_of(row)
    reasons: List[str] = []
    for rule_id in row["rules"]:
        rule_policy = policy.rule(family, rule_id)
        record = records.get((family, rule_id))
        if rule_policy.level != L1:
            reasons.append(f"{rule_id} is at L0 in the policy file")
        elif record is None or not scorecard.has_track_record(record, policy):
            seen = scorecard.verdicts(record) if record else 0
            rate = f" at {scorecard.accept_rate(record):.0%} accepted" if record and seen else ""
            reasons.append(
                f"{rule_id} has {seen} expert verdicts{rate}; "
                f"L1 needs {policy.l1_min_verdicts} at {policy.l1_min_accept_rate:.0%}"
            )
    if verification["verdict"] == contract.CONFLICTING:
        reasons.append("the verifier found another analyzer that disagrees")
    if verification["confidence"] < policy.min_confidence_for_ticket:
        reasons.append(f"confidence {verification['confidence']:.0%} is under {policy.min_confidence_for_ticket:.0%}")
    if ((row.get("check_result") or {}).get("recomputed") or {}).get("stand_in_profile"):
        reasons.append("it is built on a profile that stands in for prod")

    if reasons:
        return Decision(ledger.GATED, {"level": L0, "route": EXPERT_REVIEW, "reasons": reasons})
    return Decision(
        ledger.ACCEPTED,
        {
            "level": L1,
            "route": TICKET,
            "reasons": ["every rule behind it is vetted, at L1 and has a track record"],
            "sample": _sampled(row["opportunity_id"], row["last_run_id"], policy.l1_expert_sample_pct),
        },
    )


_EVENT_OF_STATUS = {
    ledger.GATED: ledger.EV_GATED,
    ledger.ACCEPTED: ledger.EV_CLEARED,
    ledger.REFUTED: ledger.EV_DROPPED,
}


def run_station(book: ledger.Ledger, policy: Policy, now: datetime) -> Dict[str, int]:
    """Route every verified row. Safe to run again: a row is routed once, from ``verified``."""
    counts = {ledger.GATED: 0, ledger.ACCEPTED: 0, ledger.REFUTED: 0}
    rows = book.list([ledger.VERIFIED])
    if not rows:
        return counts
    records = scorecard.load_records(book)
    for row in rows:
        decision = decide(row, policy, records)
        routed = {**decision.gate, "at": ledger.iso(now)}
        event = Event(_EVENT_OF_STATUS[decision.status], ACTOR, row["last_run_id"], routed)
        if book.update(
            row["opportunity_id"],
            {"status": decision.status, "gate": routed},
            event,
            expected_status=ledger.VERIFIED,
            expected_run_id=row["last_run_id"],
        ):
            counts[decision.status] += 1
    return counts
