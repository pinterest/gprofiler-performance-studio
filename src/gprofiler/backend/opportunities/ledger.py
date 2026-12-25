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
"""The opportunity ledger: statuses, the storage interface, and an in-memory implementation.

A ledger stores plain state and decides nothing. All station logic lives in the modules that call
it, so the Postgres ledger (``gprofiler_dev.postgres.opportunity_ledger``) and the in-memory one
below behave the same, and the fast tests that use the in-memory one say something about production.
"""

from __future__ import annotations

import copy
import json
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol

# The column lists live next to the SQL that uses them, so the two ledgers cannot drift apart.
from gprofiler_dev.postgres.opportunity_ledger import (  # noqa: F401
    CREATE_FIELDS,
    JSON_FIELDS,
    MUTABLE_FIELDS,
    RUN_FIELDS,
    Event,
    utcnow,
)

PROPOSED = "proposed"  # an analyzer reported it; nothing has checked it yet
CHECK_FAILED = "check_failed"  # the recompute check found a mismatch; counts as an analyzer error
CHECKED = (
    "checked"  # numbers, group and factors recomputed from the evidence, and the rule applies; waits for the verifier
)
NOT_CONCLUDED = "not_concluded"  # passed the check, and a factor of its rules is not checked: waits for evidence
DOES_NOT_APPLY = "does_not_apply"  # passed the check, and a factor blocks the rule: looked at, nothing to do
VERIFIED = "verified"  # the verifier gave a verdict and a confidence; waits for the gate
REFUTED = "refuted"  # the verifier refuted it; never becomes a ticket
GATED = "gated"  # waits for an efficiency expert
ACCEPTED = "accepted"  # cleared for a ticket, by an expert (L0) or by the gate (L1)
REJECTED = "rejected"  # an expert rejected it, with a reason
TICKETED = "ticketed"  # a ticket is open with the owning project
DECLINED = "declined"  # the owner declined it, with a reason
FIXED = "fixed"  # the ticket closed and a later run no longer reports it, or reports less
MEASURED = "measured"  # realized savings are recorded next to the prediction
WITHDRAWN = "withdrawn"  # a later run covered the cluster and no longer reports it

STATUSES = (
    PROPOSED,
    CHECK_FAILED,
    CHECKED,
    NOT_CONCLUDED,
    DOES_NOT_APPLY,
    VERIFIED,
    REFUTED,
    GATED,
    ACCEPTED,
    REJECTED,
    TICKETED,
    DECLINED,
    FIXED,
    MEASURED,
    WITHDRAWN,
)

# Nobody has decided on these yet, so a new run replaces their content and restarts the checks.
UNDECIDED = (PROPOSED, CHECK_FAILED, CHECKED, NOT_CONCLUDED, DOES_NOT_APPLY, VERIFIED, REFUTED, GATED, WITHDRAWN)

# Where a finding goes once its numbers pass the check, by what its factors add up to. Only one
# whose rule applies goes on to the verifier, the gate and a ticket. The other two stop here: they
# carry no size, and a later run with fuller evidence replaces them.
AFTER_CHECK = {"applies": CHECKED, "not_concluded": NOT_CONCLUDED, "does_not_apply": DOES_NOT_APPLY}


# Still moving through the stations. A run that covers the cluster and no longer reports one of
# these withdraws it.
IN_FLIGHT = (PROPOSED, CHECKED, NOT_CONCLUDED, DOES_NOT_APPLY, VERIFIED, GATED, ACCEPTED)

# Event names. The history is append-only, and the scorecard and the run summaries are counted from it.
EV_PROPOSED = "proposed"
EV_RERAISED = "reraised"  # decided before, and its size changed enough to look again
EV_REOPENED = "reopened"  # fixed before, and a later run reports it again
EV_WITHDRAWN = "withdrawn"
EV_CHECKED = "checked"
EV_CHECK_FAILED = "check_failed"
EV_VERDICT_PREFIX = "verdict_"  # verdict_supported, verdict_conflicting, verdict_refuted
EV_GATED = "gated"
EV_CLEARED = "cleared_for_ticket"
EV_DROPPED = "dropped_refuted"
EV_EXPERT_ACCEPTED = "expert_accepted"
EV_EXPERT_REJECTED = "expert_rejected"
EV_PRIORITIZED = "prioritized"
EV_TICKET_FILED = "ticket_filed"
EV_TICKET_UPDATED = "ticket_updated"
EV_TICKET_COMMENTED = "ticket_commented"
EV_TICKET_FAILED = "ticket_failed"
EV_TICKET_CLOSED = "ticket_closed"
EV_TICKET_REOPENED = "ticket_reopened"
EV_SIZE_CHANGED = "size_changed"
EV_OWNER_DECLINED = "owner_declined"
EV_FIX_RESOLVED = "fix_resolved"
EV_FIX_PARTLY = "fix_partly_resolved"
EV_FIX_STILL_OPEN = "fix_still_open"
EV_OUTCOME = "outcome_measured"
EV_NO_OUTCOME = "outcome_not_measured"


def iso(ts: Optional[datetime]) -> Optional[str]:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None


def parse_iso(text: Optional[str]) -> Optional[datetime]:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ") if text else None


def family_of(row: Dict[str, Any]) -> str:
    """The analyzer family of a ledger row, from its analyzer name (``<family>/<group>``)."""
    return row["analyzer"].split("/", 1)[0]


def rule_detail(row: Dict[str, Any]) -> Dict[str, Any]:
    """What an event carries so the scorecard can count it for each rule behind the finding."""
    return {"analyzer": row["analyzer"], "rules": list(row["rules"])}


# Dollars that can be counted rank first, then upper bounds, then time savings. A figure given for
# scale only is not a saving and never outranks one.
_KIND_RANK = {"counted": 0, "upper_bound": 1, "time": 2, "not_counted": 3, "not_sized": 4}


def size_rank(size: Dict[str, Any]) -> int:
    return _KIND_RANK.get(str(size.get("kind")), 5)


def rank_key(row: Dict[str, Any]) -> Any:
    """Order for queues and lists: what leaders chose to pursue first, then by size, largest first."""
    return (
        row.get("priority") != "pursue",
        _KIND_RANK.get(row["size_kind"], 5),
        -(row.get("usd_per_year") or 0),
        row["opportunity_id"],
    )


def size_change_pct(old: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]]) -> float:
    """How far a size moved, in percent of the old one. A different kind of size counts as a full change."""
    old, new = old or {}, new or {}
    if old.get("kind") != new.get("kind"):
        return 100.0
    field = "ms_off_path" if old.get("kind") == "time" else "usd_per_year"
    before, after = old.get(field), new.get(field)
    if before is None or after is None:
        return 0.0 if before is after else 100.0
    if before == 0:
        return 0.0 if after == 0 else 100.0
    return abs(after - before) / before * 100.0


class Ledger(Protocol):
    def create_run(self, run: Dict[str, Any]) -> None: ...

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]: ...

    def update_run_meta(self, run_id: str, result_meta: Dict[str, Any]) -> None: ...

    def list_runs(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Newest first, without the evidence file and the findings."""
        ...

    def get(self, opportunity_id: str) -> Optional[Dict[str, Any]]: ...

    def list(self, statuses: Optional[Iterable[str]] = None, owner: Optional[str] = None) -> List[Dict[str, Any]]: ...

    def insert(self, row: Dict[str, Any], event: Event) -> None: ...

    def update(
        self,
        opportunity_id: str,
        fields: Dict[str, Any],
        event: Optional[Event] = None,
        expected_status: Optional[str] = None,
        expected_run_id: Optional[str] = None,
    ) -> bool:
        """Write ``fields`` and the event together. With ``expected_status`` or ``expected_run_id``,
        write only if the row still has them, and return False otherwise. Two writers then cannot both
        move one row, and a result computed from one run never lands on the content of a newer one."""
        ...

    def events(self, opportunity_id: str) -> List[Dict[str, Any]]: ...

    def find_events(
        self, names: Iterable[str], run_id: Optional[str] = None, since: Optional[datetime] = None
    ) -> List[Dict[str, Any]]:
        """Events of the given kinds across all opportunities, oldest first."""
        ...

    def acquire(self, name: str, ttl_seconds: int) -> Optional[str]:
        """Take a short lease and return its token, or None while someone else holds it."""
        ...

    def release(self, name: str, token: str) -> None: ...


def _plain(value: Any) -> Any:
    """What the value looks like after a round trip through a jsonb column."""
    return json.loads(json.dumps(value))


class InMemoryLedger:
    """A ledger held in memory, for the fast tests and for trying the stations without a database."""

    def __init__(self, clock: Callable[[], datetime] = utcnow):
        self._clock = clock
        self._lock = threading.RLock()
        self._runs: Dict[str, Dict[str, Any]] = {}
        self._rows: Dict[str, Dict[str, Any]] = {}
        self._events: List[Dict[str, Any]] = []
        self._leases: Dict[str, Any] = {}

    def create_run(self, run: Dict[str, Any]) -> None:
        with self._lock:
            if run["run_id"] in self._runs:
                raise ValueError(f"run {run['run_id']} already exists")
            stored = {name: _plain(run.get(name)) for name in RUN_FIELDS}
            stored["created_at"] = self._clock()
            self._runs[run["run_id"]] = stored

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._runs.get(run_id))

    def update_run_meta(self, run_id: str, result_meta: Dict[str, Any]) -> None:
        with self._lock:
            self._runs[run_id]["result_meta"] = _plain(result_meta)

    def list_runs(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            newest_first = list(reversed(list(self._runs.values())))[:limit]
            return [
                copy.deepcopy({k: v for k, v in run.items() if k not in ("bundle", "findings")}) for run in newest_first
            ]

    def get(self, opportunity_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._rows.get(opportunity_id))

    def list(self, statuses: Optional[Iterable[str]] = None, owner: Optional[str] = None) -> List[Dict[str, Any]]:
        wanted = set(statuses) if statuses is not None else None
        with self._lock:
            return [
                copy.deepcopy(row)
                for _, row in sorted(self._rows.items())
                if (wanted is None or row["status"] in wanted) and (owner is None or row["owner"] == owner)
            ]

    def insert(self, row: Dict[str, Any], event: Event) -> None:
        with self._lock:
            if row["opportunity_id"] in self._rows:
                raise ValueError(f"opportunity {row['opportunity_id']} already exists")
            now = self._clock()
            stored: Dict[str, Any] = {name: None for name in MUTABLE_FIELDS}
            for name in CREATE_FIELDS:
                stored[name] = _plain(row[name]) if name in JSON_FIELDS else copy.deepcopy(row[name])
            stored["created_at"] = stored["updated_at"] = now
            self._rows[row["opportunity_id"]] = stored
            self._add_event(row["opportunity_id"], event)

    def update(
        self,
        opportunity_id: str,
        fields: Dict[str, Any],
        event: Optional[Event] = None,
        expected_status: Optional[str] = None,
        expected_run_id: Optional[str] = None,
    ) -> bool:
        unknown = set(fields) - set(MUTABLE_FIELDS)
        if unknown:
            raise ValueError(f"not a writable ledger field: {sorted(unknown)}")
        with self._lock:
            row = self._rows.get(opportunity_id)
            if row is None or (expected_status is not None and row["status"] != expected_status):
                return False
            if expected_run_id is not None and row["last_run_id"] != expected_run_id:
                return False
            for name, value in fields.items():
                row[name] = _plain(value) if name in JSON_FIELDS else copy.deepcopy(value)
            row["updated_at"] = self._clock()
            if event is not None:
                self._add_event(opportunity_id, event)
            return True

    def events(self, opportunity_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            return [copy.deepcopy(e) for e in self._events if e["opportunity_id"] == opportunity_id]

    def find_events(
        self, names: Iterable[str], run_id: Optional[str] = None, since: Optional[datetime] = None
    ) -> List[Dict[str, Any]]:
        wanted = set(names)
        with self._lock:
            return [
                copy.deepcopy(e)
                for e in self._events
                if e["event"] in wanted
                and (run_id is None or e["run_id"] == run_id)
                and (since is None or e["created_at"] >= since)
            ]

    def acquire(self, name: str, ttl_seconds: int) -> Optional[str]:
        with self._lock:
            held = self._leases.get(name)
            if held is not None and held[1] >= self._clock():
                return None
            token = uuid.uuid4().hex
            self._leases[name] = (token, self._clock() + timedelta(seconds=ttl_seconds))
            return token

    def release(self, name: str, token: str) -> None:
        with self._lock:
            if self._leases.get(name, (None,))[0] == token:
                del self._leases[name]

    def _add_event(self, opportunity_id: str, event: Event) -> None:
        self._events.append(
            {
                "id": len(self._events) + 1,
                "opportunity_id": opportunity_id,
                "event": event.event,
                "actor": event.actor,
                "run_id": event.run_id,
                "detail": _plain(event.detail),
                "created_at": self._clock(),
            }
        )
