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
"""The scorecard: each rule's record, counted from the ledger's history.

A rule earns trust from what happened to its findings: how often the recompute check and the
verifier threw them out, how often experts accepted them, what owners did with the tickets, and
whether the savings turned out real. The gate reads this record before it lets a rule's findings
skip the expert.

The record is counted from events, not from the rows' current state, so a finding that is raised
again later does not erase the verdict it got the first time.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Tuple

from backend.opportunities import contract, ledger
from backend.opportunities.policy import L0, L1, Policy

RuleKey = Tuple[str, str]  # analyzer family, rule id

_COUNTER_OF_EVENT = {
    ledger.EV_CHECKED: "checked",
    ledger.EV_CHECK_FAILED: "check_failed",
    ledger.EV_VERDICT_PREFIX + contract.SUPPORTED: "supported",
    ledger.EV_VERDICT_PREFIX + contract.CONFLICTING: "conflicting",
    ledger.EV_VERDICT_PREFIX + contract.REFUTED: "refuted",
    ledger.EV_EXPERT_ACCEPTED: "accepted",
    ledger.EV_EXPERT_REJECTED: "rejected",
    ledger.EV_TICKET_FILED: "tickets",
    ledger.EV_OWNER_DECLINED: "declined",
    ledger.EV_FIX_RESOLVED: "resolved",
    ledger.EV_FIX_PARTLY: "resolved",
    ledger.EV_OUTCOME: "measured",
}
SCORED_EVENTS = tuple(_COUNTER_OF_EVENT)
# Of the findings that passed the check: what their factors added up to.
_COUNTERS = (
    tuple(dict.fromkeys(_COUNTER_OF_EVENT.values()))
    + contract.CONCLUSIONS
    + ("predicted_usd_per_year", "realized_usd_per_year")
)


def _empty() -> Dict[str, int]:
    return {name: 0 for name in _COUNTERS}


def rule_records(events: Iterable[Dict[str, Any]]) -> Dict[RuleKey, Dict[str, int]]:
    """Counts per rule. An event counts once for every rule that contributed to the finding."""
    records: Dict[RuleKey, Dict[str, int]] = {}
    for event in events:
        detail = event.get("detail") or {}
        counter = _COUNTER_OF_EVENT.get(event["event"])
        if counter is None or "analyzer" not in detail:
            continue
        family = detail["analyzer"].split("/", 1)[0]
        for rule_id in detail.get("rules") or []:
            record = records.setdefault((family, rule_id), _empty())
            record[counter] += 1
            if event["event"] == ledger.EV_CHECKED and detail.get("conclusion") in contract.CONCLUSIONS:
                record[detail["conclusion"]] += 1
            # Savings are compared only where a dollar figure was predicted and one was measured.
            if event["event"] == ledger.EV_OUTCOME and detail.get("predicted_usd_per_year") is not None:
                record["predicted_usd_per_year"] += detail["predicted_usd_per_year"]
                record["realized_usd_per_year"] += detail.get("realized_usd_per_year") or 0
    return records


def load_records(book: ledger.Ledger) -> Dict[RuleKey, Dict[str, int]]:
    return rule_records(book.find_events(SCORED_EVENTS))


def verdicts(record: Dict[str, int]) -> int:
    return record["accepted"] + record["rejected"]


def accept_rate(record: Dict[str, int]) -> float:
    return record["accepted"] / verdicts(record) if verdicts(record) else 0.0


def has_track_record(record: Dict[str, int], policy: Policy) -> bool:
    """Enough expert verdicts, and enough of them accepted, for the rule's findings to skip the expert."""
    return verdicts(record) >= policy.l1_min_verdicts and accept_rate(record) >= policy.l1_min_accept_rate


def scorecard(
    records: Dict[RuleKey, Dict[str, int]], policy: Policy, rule_titles: Dict[RuleKey, str]
) -> List[Dict[str, Any]]:
    """One line per rule, for the people who own the rule index and the policy file."""
    lines = []
    for key in sorted(set(records) | set(rule_titles) | set(policy.rules)):
        family, rule_id = key
        record = records.get(key, _empty())
        rule_policy = policy.rule(family, rule_id)
        proven = has_track_record(record, policy)
        analyzer_outputs = record["checked"] + record["check_failed"]
        verifier_verdicts = record["supported"] + record["conflicting"] + record["refuted"]
        lines.append(
            {
                "family": family,
                "rule": rule_id,
                "title": rule_titles.get(key, ""),
                "status": rule_policy.status,
                "vetted_by": rule_policy.vetted_by,
                "level": rule_policy.level,
                # What the gate does with this rule today: the level in the policy file counts only
                # with the record behind it.
                "effective_level": L1 if rule_policy.level == L1 and proven else L0,
                "has_track_record": proven,
                "expert_verdicts": verdicts(record),
                "accept_rate": round(accept_rate(record), 3) if verdicts(record) else None,
                "check_fail_rate": round(record["check_failed"] / analyzer_outputs, 3) if analyzer_outputs else None,
                "refute_rate": round(record["refuted"] / verifier_verdicts, 3) if verifier_verdicts else None,
                **record,
            }
        )
    return lines
