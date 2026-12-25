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
"""The pipeline: what can be written to the ledger, and by whom.

    analyzers      ingest_run            findings become ``proposed`` rows
    code           advance               stations 3, 5, 6, 7 and 8 move what is ready
    verifier       record_verification   a verdict and a confidence on a checked row
    leaders        set_priority          pursue, or later
    experts        record_verdict        accept or reject, with a reason
    owners         decline               with a reason

Agents write through ``ingest_run`` and ``record_verification`` only. Neither can route a finding,
vet it or file a ticket: code and people do that.

Text in a finding comes from traces and profiles. It is stored and shown, and never acted on.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from backend.opportunities import analyzers, contract, followup, gate, ledger, recompute, tickets
from backend.opportunities.ledger import Event, iso
from backend.opportunities.policy import Policy

MAX_FINDINGS_PER_RUN = 500
MAX_ACTOR = 200
PRIORITIES = ("pursue", "later")


class OpportunityError(Exception):
    """A request the pipeline will not carry out. ``str()`` is safe to show to the caller."""


class Invalid(OpportunityError):
    pass


class NotFound(OpportunityError):
    pass


class Conflict(OpportunityError):
    """The row is not where the caller thought it was: someone else moved it, or newer evidence replaced it."""


class Forbidden(OpportunityError):
    pass


def _text(value: Any, what: str, limit: int = contract.MAX_TEXT, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise Invalid(f"{what}: required, {limit} characters at most" if required else f"{what}: too long")
    return value.strip()


def _content(finding: Dict[str, Any], family: str, version: Optional[str]) -> Dict[str, Any]:
    """The ledger columns that come from a finding."""
    size = finding["size"]
    return {
        "analyzer": f"{family}/{finding['group']}",
        "analyzer_version": version,
        "group_name": finding["group"],
        "rules": finding["rules"],
        # The analyzer's claim. The recompute check fails a finding that says vetted when the policy file does not.
        "rule_status": "vetted" if finding.get("rule_status") == "vetted" else "draft",
        "owner": finding["owner"],
        "clusters": finding["clusters"],
        "finding": finding,
        "size_kind": size["kind"],
        "usd_per_year": int(size["usd_per_year"]) if size.get("usd_per_year") is not None else None,
    }


# What a row carries from the stations after the analyzer. A row that is raised again starts without it.
_RESTART = {
    "check_result": None,
    "verification": None,
    "gate": None,
    "expert": None,
    "owner_response": None,
    "fix": None,
    "outcome": None,
}


class Pipeline:
    def __init__(
        self,
        book: ledger.Ledger,
        load_policy: Callable[[], Policy],
        ticket_client: Optional[tickets.TicketClient] = None,
        ticket_settings: tickets.TicketSettings = tickets.TicketSettings(),
        clock: Callable[[], datetime] = ledger.utcnow,
    ):
        self.book = book
        self.load_policy = load_policy
        self.ticket_client = ticket_client
        self.ticket_settings = ticket_settings
        self.clock = clock

    # ------------------------------------------------------------------ station 2 hands over

    def ingest_run(self, payload: Dict[str, Any], submitted_by: str) -> Dict[str, Any]:
        """Take one analysis run: the evidence file and the findings an analyzer family reported from it."""
        policy = self.load_policy()
        now = self.clock()
        if not isinstance(payload, dict):
            raise Invalid("a run must be a JSON object")
        analyzer = payload.get("analyzer")
        if not isinstance(analyzer, dict) or analyzer.get("family") not in analyzers.registry():
            known = ", ".join(sorted(analyzers.registry()))
            raise Invalid(f"analyzer.family: must be one of the registered analyzer families ({known})")
        family = analyzer["family"]
        version = _text(analyzer.get("version"), "analyzer.version", 50, required=False) or None
        scope = _text(payload.get("scope", "all"), "scope", 200)
        run_id = payload.get("run_id") or str(uuid.uuid4())
        try:
            run_id = str(uuid.UUID(str(run_id)))
        except ValueError:
            raise Invalid("run_id: must be a UUID")
        if self.book.get_run(run_id) is not None:
            raise Conflict(f"run {run_id} is already on the ledger")

        bundle = payload.get("bundle")
        problems = contract.bundle_problems(bundle)
        if problems or not isinstance(bundle, dict):
            raise Invalid("the evidence file cannot be used: " + "; ".join(problems[:10]))
        result = payload.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("opportunities"), list):
            raise Invalid("result.opportunities: the findings are required, as a list")
        submitted = result["opportunities"]
        if len(submitted) > MAX_FINDINGS_PER_RUN:
            raise Invalid(f"result.opportunities: {MAX_FINDINGS_PER_RUN} findings at most in one run")

        # A finding that is not well formed never becomes a row. It is kept on the run and counts
        # as an analyzer error.
        findings: Dict[str, Dict[str, Any]] = {}
        malformed: List[Dict[str, Any]] = []
        for index, finding in enumerate(submitted):
            found = contract.finding_problems(finding)
            if not found and finding["id"] in findings:
                found = ["id: reported twice in this run"]
            if found:
                given = finding.get("id") if isinstance(finding, dict) else None
                malformed.append(
                    {"index": index, "id": given[:200] if isinstance(given, str) else None, "problems": found}
                )
            else:
                findings[finding["id"]] = finding

        covered = sorted(bundle["clusters"])
        self.book.create_run(
            {
                "run_id": run_id,
                "scope": scope,
                "analyzers": {"family": family, "version": version},
                "bundle": bundle,
                "findings": findings,
                "result_meta": {
                    "received": len(submitted),
                    "malformed": malformed,
                    "covered_clusters": covered,
                    "notes": result.get("notes") if isinstance(result.get("notes"), list) else [],
                    "coverage": result.get("coverage") if isinstance(result.get("coverage"), dict) else {},
                    "totals_check": recompute.check_totals(family, list(findings.values()), result.get("totals")),
                },
                "submitted_by": submitted_by,
            }
        )

        actor = f"analyzer:{family}"
        summary: Dict[str, List[str]] = {"proposed": [], "reraised": [], "unchanged": [], "size_changed": []}
        for finding in findings.values():
            outcome = self._take_finding(finding, family, version, run_id, actor, policy, now)
            summary[outcome].append(finding["id"])

        # A row still moving through the stations, whose cluster this run looked at without reporting
        # it again, is no longer supported by the evidence.
        withdrawn = []
        reported = set(findings) | {m["id"] for m in malformed if m["id"]}
        scope_of_run: Dict[str, Optional[str]] = {run_id: scope}
        for row in self.book.list(ledger.IN_FLIGHT):
            if (
                row["opportunity_id"] in reported
                or ledger.family_of(row) != family
                or contract.acting_cluster(row["finding"]) not in bundle["clusters"]
            ):
                continue
            if row["last_run_id"] not in scope_of_run:
                earlier = self.book.get_run(row["last_run_id"])
                scope_of_run[row["last_run_id"]] = earlier["scope"] if earlier else None
            if scope_of_run[row["last_run_id"]] != scope:
                continue
            event = Event(ledger.EV_WITHDRAWN, "station:ingest", run_id, {"was": row["status"]})
            if self.book.update(
                row["opportunity_id"], {"status": ledger.WITHDRAWN}, event, expected_status=row["status"]
            ):
                withdrawn.append(row["opportunity_id"])

        return {
            "run_id": run_id,
            "received": len(submitted),
            "malformed": malformed,
            "withdrawn": withdrawn,
            **summary,
            "stations": self.advance(),
        }

    def _take_finding(
        self,
        finding: Dict[str, Any],
        family: str,
        version: Optional[str],
        run_id: str,
        actor: str,
        policy: Policy,
        now: datetime,
    ) -> str:
        content = _content(finding, family, version)
        fresh = {**content, **_RESTART, "status": ledger.PROPOSED, "last_run_id": run_id, "last_seen_at": now}
        threshold = policy.reraise_size_change_pct
        for _ in range(3):  # a person or a station can move the row between the read and the write
            row = self.book.get(finding["id"])
            if row is None:
                new = {
                    **content,
                    "opportunity_id": finding["id"],
                    "status": ledger.PROPOSED,
                    "first_run_id": run_id,
                    "last_run_id": run_id,
                    "first_seen_at": now,
                    "last_seen_at": now,
                }
                self.book.insert(new, Event(ledger.EV_PROPOSED, actor, run_id))
                return "proposed"

            status = row["status"]
            if status in ledger.UNDECIDED:
                # Nobody has decided on it, so the newest evidence replaces it and the checks start over.
                event = Event(ledger.EV_PROPOSED, actor, run_id, {"replaces": status})
                if self.book.update(finding["id"], fresh, event, expected_status=status):
                    return "proposed"
                continue

            if status == ledger.TICKETED:
                # An open opportunity is not raised again. Its ticket hears about a size that moved.
                told = [e for e in self.book.events(finding["id"]) if e["event"] == ledger.EV_SIZE_CHANGED]
                baseline = told[-1]["detail"]["to"] if told else row["finding"]["size"]
                moved = ledger.size_change_pct(baseline, finding["size"])
                changed: Optional[Event] = None
                if moved >= threshold:
                    comment = (
                        "The latest evidence sizes this opportunity differently: "
                        f"{tickets.size_text(finding['size'])}, was {tickets.size_text(baseline)}."
                    )
                    if finding["conclusion"] != contract.APPLIES:
                        # Its factors no longer all hold. The finding's own words stay out of the
                        # comment: they come from an analyzer, and the recompute check has not run yet.
                        words = "no longer applies" if finding["conclusion"] == contract.DOES_NOT_APPLY else "is open"
                        comment = (
                            f"The latest evidence says this opportunity {words}: see its factors on the"
                            f" opportunity page. It was {tickets.size_text(baseline)}."
                        )
                    moved_by = {"from": baseline, "to": finding["size"], "change_pct": round(moved, 1)}
                    changed = Event(ledger.EV_SIZE_CHANGED, actor, run_id, {**moved_by, "ticket_comment": comment})
                if self.book.update(finding["id"], {"last_seen_at": now}, changed, expected_status=status):
                    return "size_changed" if changed else "unchanged"
                continue

            # Decided: accepted, rejected, declined, fixed or measured. Raised again only if the size
            # moved enough since the decision; a fix that made it go away is undone by any return.
            if status in (ledger.FIXED, ledger.MEASURED):
                if finding["conclusion"] == contract.DOES_NOT_APPLY:
                    # Looked at again and there is nothing to do: that is what fixed means, so it stays fixed.
                    if self.book.update(finding["id"], {"last_seen_at": now}, expected_status=status):
                        return "unchanged"
                    continue
                baseline = (row.get("fix") or {}).get("size_after")
                moved = 100.0 if baseline is None else ledger.size_change_pct(baseline, finding["size"])
                name = ledger.EV_REOPENED
            else:
                baseline = row["finding"]["size"]
                moved = ledger.size_change_pct(baseline, finding["size"])
                name = ledger.EV_RERAISED
                if status != ledger.ACCEPTED and finding["conclusion"] != contract.APPLIES:
                    # A person said no, and the newer finding does not say the rule applies, so there is
                    # nothing to ask them again. An accepted one goes back: it must not get a ticket now.
                    moved = 0.0
            if moved < threshold:
                if self.book.update(finding["id"], {"last_seen_at": now}, expected_status=status):
                    return "unchanged"
                continue
            detail = {"was": status, "from": baseline, "to": finding["size"], "change_pct": round(moved, 1)}
            if self.book.update(finding["id"], fresh, Event(name, actor, run_id, detail), expected_status=status):
                return "reraised"
        raise Conflict(f"{finding['id']} kept changing while the run was being taken; send the run again")

    # ------------------------------------------------------------------ code stations

    def advance(self) -> Dict[str, Dict[str, int]]:
        """Run every code station on what is ready for it. Safe to call at any time, and again."""
        policy = self.load_policy()
        now = self.clock()
        return {
            "recompute_check": recompute.run_station(self.book, policy, now),
            "gate": gate.run_station(self.book, policy, now),
            "tickets": tickets.run_station(self.book, self.ticket_client, self.ticket_settings, policy, now),
            "fix_check": followup.run_fix_check(self.book, policy, now),
            "outcome": followup.run_outcome_measure(self.book, now),
        }

    def sync_tickets(self) -> Dict[str, Any]:
        """Read each open ticket's state from the ticket system, then let the fix check act on it."""
        if self.ticket_client is None:
            raise Invalid("no ticket system is configured")
        synced = tickets.sync(self.book, self.ticket_client, self.ticket_settings, self.clock())
        return {"tickets": synced, "stations": self.advance()}

    # ------------------------------------------------------------------ station 4 hands over

    def record_verification(
        self,
        opportunity_id: str,
        run_id: str,
        verdict: str,
        confidence: float,
        note: str,
        conflicts_with: Optional[List[str]],
        actor: str,
    ) -> Dict[str, Any]:
        """The verifier's verdict on a checked finding. It says what it thinks; the gate decides what follows."""
        if verdict not in contract.VERDICTS:
            raise Invalid(f"verdict: must be one of {', '.join(contract.VERDICTS)}")
        if not contract.is_number(confidence) or not 0 <= confidence <= 1:
            raise Invalid("confidence: must be a number from 0 to 1")
        note = _text(note, "note")
        others = conflicts_with or []
        if not isinstance(others, list) or len(others) > 50 or not all(isinstance(o, str) for o in others):
            raise Invalid("conflicts_with: must be a list of opportunity ids")
        if verdict == contract.CONFLICTING and not others:
            raise Invalid("conflicts_with: a conflicting verdict names the findings it conflicts with")
        unknown = [o for o in others if self.book.get(o) is None]
        if unknown:
            raise Invalid(f"conflicts_with: not on the ledger: {', '.join(unknown[:5])}")

        row = self._row(opportunity_id)
        verification = {
            "verdict": verdict,
            "confidence": float(confidence),
            "note": note,
            "conflicts_with": others,
            "by": actor,
            "at": iso(self.clock()),
        }
        event = Event(
            ledger.EV_VERDICT_PREFIX + verdict,
            actor,
            run_id,
            {"confidence": float(confidence), **ledger.rule_detail(row)},
        )
        if not self.book.update(
            opportunity_id,
            {"status": ledger.VERIFIED, "verification": verification},
            event,
            expected_status=ledger.CHECKED,
            expected_run_id=run_id,
        ):
            self._raise_moved(opportunity_id, ledger.CHECKED, run_id, "waiting for the verifier")
        self.advance()
        return self._row(opportunity_id)

    # ------------------------------------------------------------------ people

    def set_priority(self, opportunity_id: str, priority: Optional[str], note: Optional[str], actor: str) -> Dict:
        """A leader marks an opportunity to pursue, or for later. It orders the queues; it vets nothing."""
        policy = self.load_policy()
        self._allow(actor, policy.leaders, "set a priority")
        if priority is not None and priority not in PRIORITIES:
            raise Invalid(f"priority: must be one of {', '.join(PRIORITIES)}, or null to clear it")
        note = _text(note, "note", 1000, required=False)
        self._row(opportunity_id)
        detail = {"priority": priority, "note": note, "by": actor, "at": iso(self.clock())}
        self.book.update(
            opportunity_id,
            {"priority": priority, "priority_detail": detail if priority else None},
            Event(ledger.EV_PRIORITIZED, actor, None, {"priority": priority, "note": note}),
        )
        return self._row(opportunity_id)

    def record_verdict(
        self, opportunity_id: str, run_id: str, verdict: str, reason: Optional[str], actor: str
    ) -> Dict[str, Any]:
        """An efficiency expert accepts or rejects a finding. A rejection always carries its reason.

        ``run_id`` is the run the expert was looking at. If newer evidence has replaced the finding
        since, the verdict is refused: nobody vets what they have not seen.
        """
        policy = self.load_policy()
        self._allow(actor, policy.experts, "vet a finding")
        if verdict not in (ledger.ACCEPTED, ledger.REJECTED):
            raise Invalid("verdict: must be accepted or rejected")
        reason = _text(reason, "reason", required=verdict == ledger.REJECTED)
        row = self._row(opportunity_id)
        expert = {"verdict": verdict, "reason": reason, "by": actor, "at": iso(self.clock()), "run_id": run_id}
        name = ledger.EV_EXPERT_ACCEPTED if verdict == ledger.ACCEPTED else ledger.EV_EXPERT_REJECTED
        detail: Dict[str, Any] = {"reason": reason, **ledger.rule_detail(row)}

        if row["status"] == ledger.GATED:
            done = self.book.update(
                opportunity_id,
                {"status": verdict, "expert": expert},
                Event(name, actor, run_id, detail),
                expected_status=ledger.GATED,
                expected_run_id=run_id,
            )
        elif self._awaits_sample_review(row):
            # The gate cleared it on the rule's record. This verdict keeps that record honest: a
            # rejection here takes the finding back, and enough of them take the rule back to L0.
            detail["sample"] = True
            fields: Dict[str, Any] = {"expert": expert}
            if verdict == ledger.REJECTED:
                fields["status"] = ledger.REJECTED
                if row.get("ticket_key"):
                    detail["ticket_comment"] = (
                        f"An efficiency expert reviewed this opportunity and rejected it: {tickets.plain(reason)} "
                        "This ticket can be closed."
                    )
            done = self.book.update(
                opportunity_id,
                fields,
                Event(name, actor, run_id, detail),
                expected_status=row["status"],
                expected_run_id=run_id,
            )
        else:
            raise Conflict(f"{opportunity_id} is {row['status']}; it is not waiting for an expert")
        if not done:
            self._raise_moved(opportunity_id, row["status"], run_id, "waiting for an expert")
        self.advance()
        return self._row(opportunity_id)

    @staticmethod
    def _awaits_sample_review(row: Dict[str, Any]) -> bool:
        return (
            row["status"] in (ledger.ACCEPTED, ledger.TICKETED)
            and bool((row.get("gate") or {}).get("sample"))
            and row.get("expert") is None
        )

    def decline(self, opportunity_id: str, reason: str, actor: str) -> Dict[str, Any]:
        """The owner declines a ticketed opportunity, with a reason. It is not raised again unless its size changes."""
        reason = _text(reason, "reason")
        row = self._row(opportunity_id)
        response = {"response": "declined", "reason": reason, "by": actor, "at": iso(self.clock())}
        detail = {
            "reason": reason,
            "size": row["finding"]["size"],
            "ticket_comment": f"Declined in gProfiler by {tickets.plain(actor)}: {tickets.plain(reason)}",
            **ledger.rule_detail(row),
        }
        if not self.book.update(
            opportunity_id,
            {"status": ledger.DECLINED, "owner_response": response},
            Event(ledger.EV_OWNER_DECLINED, actor, None, detail),
            expected_status=ledger.TICKETED,
        ):
            raise Conflict(
                f"{opportunity_id} is {self._row(opportunity_id)['status']}; only a ticketed one can be declined"
            )
        self.advance()
        return self._row(opportunity_id)

    # ------------------------------------------------------------------ helpers

    def _row(self, opportunity_id: str) -> Dict[str, Any]:
        row = self.book.get(opportunity_id) if isinstance(opportunity_id, str) else None
        if row is None:
            raise NotFound("no such opportunity")
        return row

    def _raise_moved(self, opportunity_id: str, expected_status: str, run_id: str, waiting_for: str) -> None:
        row = self._row(opportunity_id)
        if row["last_run_id"] != run_id:
            raise Conflict(f"{opportunity_id} has newer evidence than the run you looked at; read it again")
        raise Conflict(f"{opportunity_id} is {row['status']}; it is not {waiting_for}")

    @staticmethod
    def _allow(actor: str, allowed: tuple, action: str) -> None:
        # An empty list in the policy file leaves the action open to anyone who can reach the page.
        if allowed and actor not in allowed:
            raise Forbidden(f"{actor} is not listed in the policy file as someone who may {action}")
