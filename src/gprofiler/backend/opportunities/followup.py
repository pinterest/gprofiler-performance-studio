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
"""Stations 7 and 8: what happened after the ticket closed.

The fix check (station 7) waits for the first analysis run made after a ticket closed that covers
the same cluster, and reads it: the finding is gone or no longer applies (resolved), smaller
(partly resolved), or still there (still open). The outcome measure (station 8) then compares the evidence before the ticket
with the evidence after the fix, and writes the realized size next to the predicted one.

Neither station asks anyone whether the fix worked. They read fresh evidence.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from backend.opportunities import analyzers, contract, ledger, recompute
from backend.opportunities.ledger import Event, iso, parse_iso
from backend.opportunities.policy import Policy

FIX_ACTOR = "station:fix_check"
OUTCOME_ACTOR = "station:outcome"

RESOLVED = "resolved"
PARTLY_RESOLVED = "partly_resolved"
STILL_OPEN = "still_open"

RUNS_TO_SEARCH = 200


def covering_run(
    runs: List[Dict[str, Any]], family: str, scope: str, cluster: str, after: datetime
) -> Optional[Dict[str, Any]]:
    """The newest run of the same analyzers over the same scope that looked at the cluster after a moment.

    Times on the ledger are kept to the second, so a run made in the same second does not count as after.
    """
    for run in runs:  # newest first
        if (
            run["created_at"].replace(microsecond=0) > after
            and run["scope"] == scope
            and (run.get("analyzers") or {}).get("family") == family
            and cluster in ((run.get("result_meta") or {}).get("covered_clusters") or [])
        ):
            return run
    return None


def _shrunk_enough(before: Dict[str, Any], after: Dict[str, Any], by_pct: float) -> bool:
    if before.get("kind") != after.get("kind"):
        return False
    field = "ms_off_path" if before.get("kind") == contract.TIME else "usd_per_year"
    old, new = before.get(field), after.get(field)
    if not contract.is_number(old) or not contract.is_number(new) or old <= 0:
        return False
    return new <= old * (1 - by_pct / 100.0)


def run_fix_check(book: ledger.Ledger, policy: Policy, now: datetime) -> Dict[str, int]:
    counts = {RESOLVED: 0, PARTLY_RESOLVED: 0, STILL_OPEN: 0}
    closed = [
        row
        for row in book.list([ledger.TICKETED])
        if (row.get("ticket") or {}).get("closed") and (row.get("ticket") or {}).get("closed_at")
    ]
    if not closed:
        return counts
    runs = book.list_runs(RUNS_TO_SEARCH)
    scopes = {run["run_id"]: run["scope"] for run in runs}
    for row in closed:
        scope = scopes.get(row["last_run_id"])
        if scope is None:
            reported_by = book.get_run(row["last_run_id"])
            scope = reported_by["scope"] if reported_by else None
        if scope is None:
            continue
        cluster = contract.acting_cluster(row["finding"])
        closed_at = parse_iso(row["ticket"]["closed_at"])
        assert closed_at is not None
        later = covering_run(runs, ledger.family_of(row), scope, cluster, closed_at)
        # Nothing has looked since the ticket closed, or this run's answer is already on the row.
        if later is None or (row.get("fix") or {}).get("run_id") == later["run_id"]:
            continue
        later = book.get_run(later["run_id"])
        if later is None:
            continue
        size_before = row["finding"]["size"]
        fix: Dict[str, Any] = {"run_id": later["run_id"], "checked_at": iso(now), "size_before": size_before}
        again = later["findings"].get(row["opportunity_id"])
        if again is None:
            fix.update(result=RESOLVED, size_after=None)
        else:
            # The later finding's numbers get the same check as any other before anything is read off them.
            check = recompute.check_run(book, later, policy, now)[row["opportunity_id"]]
            fix["size_after"] = again["size"]
            if not check["passed"]:
                fix.update(result=STILL_OPEN, note="a later run reports it, and its numbers did not pass the check")
            elif again["conclusion"] == contract.DOES_NOT_APPLY:
                # The later evidence blocks the rule: there is nothing left to do, which is what a fix leaves behind.
                fix.update(result=RESOLVED, note=f"a later run looked again: {again['size'].get('basis') or ''}"[:600])
            elif again["conclusion"] == contract.NOT_CONCLUDED:
                fix.update(result=STILL_OPEN, note="a later run reports it, and its evidence leaves a factor open")
            elif _shrunk_enough(size_before, again["size"], policy.reraise_size_change_pct):
                fix.update(result=PARTLY_RESOLVED)
            else:
                fix.update(result=STILL_OPEN)

        result = fix["result"]
        detail = {**fix, **ledger.rule_detail(row)}
        if result == STILL_OPEN:
            done = book.update(
                row["opportunity_id"],
                {"fix": fix},
                Event(ledger.EV_FIX_STILL_OPEN, FIX_ACTOR, later["run_id"], detail),
                expected_status=ledger.TICKETED,
            )
        else:
            name = ledger.EV_FIX_RESOLVED if result == RESOLVED else ledger.EV_FIX_PARTLY
            done = book.update(
                row["opportunity_id"],
                {"status": ledger.FIXED, "fix": fix},
                Event(name, FIX_ACTOR, later["run_id"], detail),
                expected_status=ledger.TICKETED,
            )
        counts[result] += bool(done)
    return counts


def run_outcome_measure(book: ledger.Ledger, now: datetime) -> Dict[str, int]:
    counts = {"measured": 0, "not_measured": 0}
    for row in book.list([ledger.FIXED]):
        if row.get("outcome") is not None:
            continue
        before = book.get_run(row["last_run_id"])
        after = book.get_run(row["fix"]["run_id"])
        analyzer = analyzers.by_name(row["analyzer"])
        measured = None
        if before and after and analyzer:
            measured = analyzer.measure(row["finding"], before["bundle"], after["bundle"])
        size = row["finding"]["size"]
        outcome: Dict[str, Any] = {
            "measured": measured is not None,
            "at": iso(now),
            "before_run_id": row["last_run_id"],
            "after_run_id": row["fix"]["run_id"],
            # Only a counted size is a prediction of dollars. An upper bound never was one.
            "predicted_usd_per_year": size.get("usd_per_year") if size["kind"] == contract.COUNTED else None,
            "predicted_ms_off_path": size.get("ms_off_path") if size["kind"] == contract.TIME else None,
        }
        if measured is None:
            outcome["reason"] = "the evidence before and after does not carry what this finding would be measured by"
            event = Event(ledger.EV_NO_OUTCOME, OUTCOME_ACTOR, row["fix"]["run_id"], {"reason": outcome["reason"]})
            if book.update(row["opportunity_id"], {"outcome": outcome}, event, expected_status=ledger.FIXED):
                counts["not_measured"] += 1
            continue
        outcome.update(measured)
        event = Event(ledger.EV_OUTCOME, OUTCOME_ACTOR, row["fix"]["run_id"], {**outcome, **ledger.rule_detail(row)})
        if book.update(
            row["opportunity_id"], {"status": ledger.MEASURED, "outcome": outcome}, event, expected_status=ledger.FIXED
        ):
            counts["measured"] += 1
    return counts
