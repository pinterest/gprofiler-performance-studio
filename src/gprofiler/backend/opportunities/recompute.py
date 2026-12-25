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
"""Station 3, the recompute check: no person sees a number that code has not recomputed.

For every finding an analyzer reports, code recomputes the group, the answer to every factor of its
rules, the dollars and the totals from the evidence file alone, and compares. A mismatch drops the
finding and counts as an analyzer error. Nothing here calls a model, so the same evidence and the
same finding always give the same answer.

A finding that passes goes where its factors send it: on to the verifier when the rule applies, and
no further when a factor is not checked yet (not concluded) or blocks the rule (does not apply).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Optional

from backend.opportunities import analyzers, contract, ledger
from backend.opportunities.analyzers.base import Check
from backend.opportunities.ledger import Event, iso
from backend.opportunities.policy import Policy

ACTOR = "station:recompute"


def _own_check(
    finding: Dict[str, Any], family: str, bundle: Dict[str, Any], known_ids: FrozenSet[str], policy: Policy
) -> Check:
    """What can be said about one finding from itself, the evidence and the ids its links may point at."""
    problems = contract.finding_problems(finding)
    if problems:
        return Check(problems, {})
    recomputed: Dict[str, Any] = {}
    analyzer = analyzers.get_analyzer(family, finding["group"])
    if analyzer is None:
        problems.append(f"no analyzer is registered for {family}/{finding['group']}, so nothing can recompute it")
    else:
        result = analyzer.check(finding, bundle)
        problems += result.problems
        recomputed = result.recomputed
    links = (finding.get("blocked_by") or []) + (finding.get("unlocks") or [])
    dangling = [t for t in links if t not in known_ids]
    if dangling:
        problems.append(f"links point at opportunities that do not exist: {', '.join(dangling)}")
    if finding.get("rule_status") == "vetted" and not policy.all_vetted(family, finding["rules"]):
        problems.append("rule_status: says vetted, and the policy file does not list every rule as vetted")
    return Check(problems, recomputed)


def check_run(book: ledger.Ledger, run: Dict[str, Any], policy: Policy, now: datetime) -> Dict[str, Dict[str, Any]]:
    """The check result for every finding of a run, by id: passed or not, why not, and what code computed."""
    findings: Dict[str, Dict[str, Any]] = run["findings"]
    family = run["analyzers"]["family"]
    linked = {t for f in findings.values() for t in (f.get("blocked_by") or []) + (f.get("unlocks") or [])}
    on_ledger = {t for t in linked - set(findings) if book.get(t) is not None}
    known_ids = frozenset(set(findings) | on_ledger)
    own = {fid: _own_check(f, family, run["bundle"], known_ids, policy) for fid, f in findings.items()}

    # Each cluster's dollars are counted once. Only findings that stand on their own take part, so
    # a wrong finding cannot take a right one down with it.
    counted: Dict[str, List[str]] = {}
    for fid, finding in findings.items():
        if not own[fid].problems and finding["size"]["kind"] == contract.COUNTED:
            counted.setdefault(finding["clusters"][0], []).append(fid)

    results = {}
    for fid, finding in findings.items():
        problems = list(own[fid].problems)
        same_cluster = counted.get(finding["clusters"][0], []) if not problems else []
        if fid in same_cluster and len(same_cluster) > 1:
            others = ", ".join(i for i in same_cluster if i != fid)
            problems.append(f"size: {finding['clusters'][0]} is counted twice, here and in {others}")
        results[fid] = {
            "passed": not problems,
            "problems": problems,
            "recomputed": own[fid].recomputed,
            "at": iso(now),
        }
    return results


def _leaves(totals: Any, prefix: str = "") -> Dict[str, float]:
    if not isinstance(totals, dict):
        return {prefix: totals} if contract.is_number(totals) else {}
    out: Dict[str, float] = {}
    for key, value in totals.items():
        out.update(_leaves(value, f"{prefix}.{key}" if prefix else str(key)))
    return out


def check_totals(family: str, findings: List[Dict[str, Any]], reported: Any) -> Optional[Dict[str, Any]]:
    """Compare the totals an analyzer reported with the sums code gets from its findings."""
    recomputed = analyzers.family_totals(family, findings)
    if recomputed is None or reported is None:
        return None
    ours, theirs = _leaves(recomputed), _leaves(reported)
    differences = sorted(k for k in set(ours) | set(theirs) if abs(ours.get(k, 0) - theirs.get(k, 0)) > 1)
    return {"matches": not differences, "differences": differences, "reported": reported, "recomputed": recomputed}


def run_station(book: ledger.Ledger, policy: Policy, now: datetime) -> Dict[str, int]:
    """Check every proposed row against the evidence file of the run that reported it."""
    counts = {ledger.CHECKED: 0, ledger.NOT_CONCLUDED: 0, ledger.DOES_NOT_APPLY: 0, ledger.CHECK_FAILED: 0}
    by_run: Dict[str, List[Dict[str, Any]]] = {}
    for row in book.list([ledger.PROPOSED]):
        by_run.setdefault(row["last_run_id"], []).append(row)
    for run_id, rows in by_run.items():
        run = book.get_run(run_id)
        if run is None:
            continue
        results = check_run(book, run, policy, now)
        for row in rows:
            result = results.get(row["opportunity_id"])
            if result is None:
                continue
            detail = {"problems": result["problems"], **ledger.rule_detail(row)}
            if result["passed"]:
                # The check has made sure the conclusion is what the evidence's answers add up to.
                conclusion = row["finding"]["conclusion"]
                status = ledger.AFTER_CHECK[conclusion]
                event = Event(ledger.EV_CHECKED, ACTOR, run_id, {**detail, "conclusion": conclusion})
            else:
                status = ledger.CHECK_FAILED
                event = Event(ledger.EV_CHECK_FAILED, ACTOR, run_id, detail)
            if book.update(
                row["opportunity_id"],
                {"status": status, "check_result": result},
                event,
                expected_status=ledger.PROPOSED,
                expected_run_id=run_id,
            ):
                counts[status] += 1
    return counts
