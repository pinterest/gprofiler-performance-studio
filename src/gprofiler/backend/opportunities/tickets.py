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
"""Station 6, the ticket workflow: one ticket per opportunity, in the project that owns the fix.

Code files the ticket. No agent can: the text of a finding comes from traces and profiles, so it is
escaped and kept on one line before it goes into a ticket, and the project a ticket lands in comes
from the deployment's own configuration, never from a finding or the evidence file.

A ticket carries a label unique to its opportunity. Before creating one, the workflow looks for that
label, so a retry after a half-finished attempt finds the ticket instead of filing a second one.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, NamedTuple, Optional, Protocol, Tuple

from backend.opportunities import contract, ledger
from backend.opportunities.ledger import Event, iso, parse_iso
from backend.opportunities.policy import Policy

ACTOR = "station:tickets"
LEASE_SECONDS = 300

TICKET_KEY = re.compile(r"^[A-Z][A-Z0-9_]*-\d+$")
PROJECT_KEY = re.compile(r"^[A-Z][A-Z0-9_]*$")
COMMON_LABEL = "efficiency-opportunity"

WHEN_TEXT = {
    "now": "now",
    "after_check": "after a check",
    "after_code_fix": "after a code fix",
    "after_latency_fix": "after the latency fixes",
}


class TicketError(Exception):
    """The ticket system refused or could not be reached. The row stays where it is and is retried."""


class Ticket(NamedTuple):
    key: str
    url: str


class TicketState(NamedTuple):
    name: str
    closed: bool
    resolution: Optional[str] = None  # how it was closed, such as Done or Won't Do
    closed_at: Optional[datetime] = None  # naive UTC, when the ticket system knows it


class TicketClient(Protocol):
    def find(self, label: str) -> Optional[Ticket]: ...

    def create(self, project: str, summary: str, description: str, labels: List[str]) -> Ticket: ...

    def comment(self, key: str, body: str) -> None: ...

    def state(self, key: str) -> TicketState: ...


class TicketSettings(NamedTuple):
    default_project: Optional[str] = None
    owner_projects: Dict[str, str] = {}
    ui_base_url: str = ""  # where the opportunity pages live, for the link back from a ticket
    # Closing a ticket with one of these resolutions is the owner declining the opportunity.
    declined_resolutions: Tuple[str, ...] = ("Won't Do", "Won't Fix", "Declined")

    def project_for(self, owner: str) -> Optional[str]:
        return self.owner_projects.get(owner) or self.default_project


class JiraClient:
    """Jira over its REST API v2. ``user`` set means basic auth (user and API token); unset means a bearer token."""

    def __init__(
        self,
        base_url: str,
        token: str,
        user: Optional[str] = None,
        issue_type: str = "Task",
        timeout: float = 15.0,
        session: Any = None,
    ):
        import requests  # imported here so the rest of this module needs only the standard library

        self._requests = requests
        self.base_url = base_url.rstrip("/")
        self.issue_type = issue_type
        self.timeout = timeout
        self.session = session or requests.Session()
        if user:
            self.session.auth = (user, token)
        else:
            self.session.headers["Authorization"] = f"Bearer {token}"
        self.session.headers["Accept"] = "application/json"

    def _call(self, method: str, path: str, **kwargs: Any) -> Dict[str, Any]:
        try:
            response = self.session.request(method, f"{self.base_url}{path}", timeout=self.timeout, **kwargs)
        except self._requests.RequestException as e:
            raise TicketError(f"could not reach the ticket system: {type(e).__name__}")
        if response.status_code >= 400:
            # The body can echo what we sent; keep the message short and free of ticket text.
            raise TicketError(f"the ticket system answered {response.status_code} to {method} {path}")
        try:
            return response.json() if response.content else {}
        except ValueError:
            raise TicketError(f"the ticket system sent something that is not JSON for {method} {path}")

    def _ticket(self, key: Any) -> Ticket:
        if not isinstance(key, str) or not TICKET_KEY.match(key):
            raise TicketError("the ticket system returned something that is not a ticket key")
        return Ticket(key, f"{self.base_url}/browse/{key}")

    def find(self, label: str) -> Optional[Ticket]:
        found = self._call(
            "GET", "/rest/api/2/search", params={"jql": f'labels = "{label}"', "fields": "key", "maxResults": 1}
        )
        issues = found.get("issues") or []
        return self._ticket(issues[0].get("key")) if issues else None

    def create(self, project: str, summary: str, description: str, labels: List[str]) -> Ticket:
        created = self._call(
            "POST",
            "/rest/api/2/issue",
            json={
                "fields": {
                    "project": {"key": project},
                    "summary": summary,
                    "description": description,
                    "issuetype": {"name": self.issue_type},
                    "labels": labels,
                }
            },
        )
        return self._ticket(created.get("key"))

    def comment(self, key: str, body: str) -> None:
        self._call("POST", f"/rest/api/2/issue/{key}/comment", json={"body": body})

    def state(self, key: str) -> TicketState:
        issue = self._call("GET", f"/rest/api/2/issue/{key}", params={"fields": "status,resolution,resolutiondate"})
        fields = issue.get("fields") or {}
        status = fields.get("status") or {}
        resolution = (fields.get("resolution") or {}).get("name")
        return TicketState(
            name=str(status.get("name") or "unknown")[:100],
            closed=(status.get("statusCategory") or {}).get("key") == "done",
            resolution=str(resolution)[:100] if resolution else None,
            closed_at=_ticket_time(fields.get("resolutiondate")),
        )


def _ticket_time(text: Any) -> Optional[datetime]:
    """Jira writes 2026-12-20T10:15:30.000+0000. Returns naive UTC, or None when it is anything else."""
    try:
        return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%S.%f%z").astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def opportunity_label(opportunity_id: str) -> str:
    return f"opp-{opportunity_id}"


_BLOCK_START = re.compile(r"^(h[1-6]\.|bq\.|[*#-])")


def plain(text: Any) -> str:
    """Text from a finding, made safe to sit inside ticket markup.

    It comes out as one line, so it cannot start a block of its own further down. Braces, brackets,
    bangs and bars are escaped, which is what macros, links, mentions, images and tables are made
    of. A heading, quote or list marker at its start is escaped too.
    """
    one_line = " ".join(str(text).split())
    escaped = re.sub(r"([{}\[\]!|\\])", r"\\\1", one_line)
    return "\\" + escaped if _BLOCK_START.match(escaped) else escaped


def size_text(size: Dict[str, Any]) -> str:
    kind, usd = size["kind"], size.get("usd_per_year")
    if kind == contract.COUNTED:
        return f"${usd:,} a year"
    if kind == contract.UPPER_BOUND:
        return f"at most ${usd:,} a year (an upper bound, not a saving)"
    if kind == contract.NOT_COUNTED:
        return f"${usd:,} a year of fleet cost, for scale only (not a saving)"
    if kind == contract.TIME:
        return f"up to {size['ms_off_path']:g} ms off the request"
    return "not sized"


def render_summary(row: Dict[str, Any]) -> str:
    ask = " ".join(str(row["finding"]["ask"]).split())
    first_sentence = re.split(r"(?<=[.!?])\s", ask, maxsplit=1)[0]
    return f"[Efficiency] {row['clusters'][0]}: {first_sentence}"[:200]


def render_description(row: Dict[str, Any], windows: Dict[str, Any], settings: TicketSettings) -> str:
    finding, verification, expert = row["finding"], row.get("verification") or {}, row.get("expert") or {}
    size = finding["size"]
    lines = [
        "h3. What we found",
        plain(finding["finding"]),
        "",
        "h3. What we ask",
        plain(finding["ask"]),
        "",
        "h3. Size",
        size_text(size) + (f" ({plain(size['basis'])})" if size.get("basis") else ""),
    ]
    if finding.get("when"):
        lines.append(f"Hosts can come out: {WHEN_TEXT.get(finding['when'], plain(finding['when']))}.")
    # The ids were checked against the run: each names another finding of it.
    if finding.get("blocked_by"):
        lines.append(f"Comes after: {', '.join(plain(other) for other in finding['blocked_by'])}.")
    if finding.get("unlocks"):
        lines.append(f"Unlocks: {', '.join(plain(other) for other in finding['unlocks'])}.")
    lines += ["", "h3. How sure", f"The analyzer labels its claim as {finding['confidence']}."]
    if verification:
        lines.append(
            f"A second agent checked it against the evidence and the other analyzers: {verification['verdict']}, "
            f"{verification['confidence']:.0%} confident. {plain(verification.get('note', ''))}"
        )
    if expert.get("verdict") == "accepted":
        lines.append(f"Vetted by {plain(expert['by'])} on {expert['at'][:10]}.")
    else:
        lines.append("The rules behind it are vetted and have a track record; an expert reviews a sample.")
    lines += ["", "h3. Evidence"]
    for item in finding["evidence"]:
        extras = "".join(f", {k} {plain(item[k])}" for k in ("n", "env") if item.get(k) is not None)
        lines.append(f"* {item['kind']}: {plain(item['what'])}: {plain(item.get('value', ''))}{extras}")
    if windows:
        lines.append("Time windows: " + "; ".join(f"{plain(k)} {plain(v)}" for k, v in sorted(windows.items())) + ".")
    if finding.get("not_measured"):
        lines += ["", "h3. Not measured"] + [f"* {plain(item)}" for item in finding["not_measured"]]
    lines += [
        "",
        "h3. Before you change anything",
        "Change a CPU target or a host count in steps of 5 to 10 percent, and watch p99 and success rate at each "
        "step. Your own load test decides. Nothing in this ticket has changed any setting.",
        "",
    ]
    if settings.ui_base_url:
        link = f"{settings.ui_base_url.rstrip('/')}/opportunities?view=my_services&opportunity={row['opportunity_id']}"
        lines.append(f"Evidence and history: {link}. To decline, give a reason there or in a comment here.")
    # The version is whatever the analyzer called itself; the id, analyzer and rules passed the checks.
    version = f" {plain(row['analyzer_version'])}" if row.get("analyzer_version") else ""
    lines.append(
        f"Opportunity {row['opportunity_id']}, from {row['analyzer']}{version}, rules {', '.join(row['rules'])}."
    )
    return "\n".join(lines)


def file_ticket(
    client: TicketClient, row: Dict[str, Any], project: str, windows: Dict[str, Any], settings: TicketSettings
) -> Ticket:
    """Find this opportunity's ticket, or create it."""
    if not PROJECT_KEY.match(project):
        raise TicketError(f"{project!r} is not a project key")
    label = opportunity_label(row["opportunity_id"])
    existing = client.find(label)
    if existing is not None:
        return existing
    return client.create(
        project, render_summary(row), render_description(row, windows, settings), [COMMON_LABEL, label]
    )


def _backoff(attempts: int) -> timedelta:
    """Five minutes after the first failure, doubling, a day at most."""
    return timedelta(minutes=min(5 * 2 ** (attempts - 1), 24 * 60))


def _waiting(ticket: Dict[str, Any], now: datetime) -> bool:
    retry_at = parse_iso(ticket.get("next_attempt_at"))
    return retry_at is not None and retry_at > now


def _failed(book: ledger.Ledger, row: Dict[str, Any], error: TicketError, now: datetime) -> None:
    ticket = dict(row.get("ticket") or {})
    attempts = int(ticket.get("attempts") or 0) + 1
    ticket.update(error=str(error), attempts=attempts, next_attempt_at=iso(now + _backoff(attempts)))
    ticket.pop("waiting", None)
    event = Event(ledger.EV_TICKET_FAILED, ACTOR, row["last_run_id"], {"error": str(error), "attempts": attempts})
    book.update(row["opportunity_id"], {"ticket": ticket}, event, expected_status=row["status"])


def _hold(book: ledger.Ledger, row: Dict[str, Any], reason: str) -> None:
    """Say on the row why no ticket has been filed yet. Written once per reason, so it leaves no trail of events."""
    ticket = dict(row.get("ticket") or {})
    if ticket.get("waiting") != reason:
        ticket["waiting"] = reason
        book.update(row["opportunity_id"], {"ticket": ticket}, expected_status=row["status"])


def _settled(ticket: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in ticket.items() if k not in ("error", "attempts", "next_attempt_at", "waiting")}


def _reraise_comment(row: Dict[str, Any], settings: TicketSettings) -> str:
    size = row["finding"]["size"]
    text = (
        "The latest evidence reports this opportunity again, and an efficiency expert accepted it again. "
        f"Size now: {size_text(size)}. What we found: {plain(row['finding']['finding'])}"
    )
    if settings.ui_base_url:
        text += f" Evidence: {settings.ui_base_url.rstrip('/')}/opportunities?opportunity={row['opportunity_id']}"
    return text


def _file_accepted(
    book: ledger.Ledger, client: TicketClient, settings: TicketSettings, policy: Policy, owner: str, now: datetime
) -> Dict[str, int]:
    counts = {"filed": 0, "updated": 0, "waiting": 0, "failed": 0}
    # Read again under the lease: another worker may have filed these since the caller listed them.
    accepted = book.list([ledger.ACCEPTED], owner=owner)
    # What leaders chose to pursue goes first, then the largest, so the weekly cap holds back the least.
    accepted.sort(key=ledger.rank_key)
    week_ago = now - timedelta(days=7)
    filed_this_week = sum(
        1
        for e in book.find_events([ledger.EV_TICKET_FILED], since=week_ago)
        if (e["detail"] or {}).get("owner") == owner
    )
    for row in accepted:
        ticket = dict(row.get("ticket") or {})
        if _waiting(ticket, now):
            counts["waiting"] += 1
            continue
        run = book.get_run(row["last_run_id"]) or {}
        try:
            if row.get("ticket_key"):
                # Raised again after a decline or a fix. It keeps its one ticket, and the owner hears why.
                client.comment(row["ticket_key"], _reraise_comment(row, settings))
                # The ticket may still be closed. Its state is left as the last sync saw it, so a
                # closed ticket with a finding that is still reported shows up as exactly that.
                ticket = {**_settled(ticket), "reraised_at": iso(now)}
                event = Event(ledger.EV_TICKET_UPDATED, ACTOR, row["last_run_id"], {"key": row["ticket_key"]})
                if book.update(
                    row["opportunity_id"], {"status": ledger.TICKETED, "ticket": ticket}, event, ledger.ACCEPTED
                ):
                    counts["updated"] += 1
                continue
            project = settings.project_for(owner)
            if project is None:
                _hold(book, row, "no ticket project is configured for this owner")
                counts["waiting"] += 1
                continue
            if filed_this_week >= policy.weekly_ticket_cap_per_owner:
                _hold(book, row, f"this owner already got {filed_this_week} tickets in the last 7 days")
                counts["waiting"] += 1
                continue
            filed = file_ticket(client, row, project, (run.get("bundle") or {}).get("windows") or {}, settings)
        except TicketError as error:
            _failed(book, row, error, now)
            counts["failed"] += 1
            continue
        ticket = {
            "key": filed.key,
            "url": filed.url,
            "project": project,
            "filed_at": iso(now),
            "state": "open",
            "closed": False,
            "closed_at": None,
            "size_at_filing": row["finding"]["size"],
        }
        event = Event(
            ledger.EV_TICKET_FILED,
            ACTOR,
            row["last_run_id"],
            {"key": filed.key, "project": project, "owner": owner, **ledger.rule_detail(row)},
        )
        if book.update(
            row["opportunity_id"],
            {"status": ledger.TICKETED, "ticket": ticket, "ticket_key": filed.key},
            event,
            ledger.ACCEPTED,
        ):
            counts["filed"] += 1
            filed_this_week += 1
    return counts


# Events that can carry a line for the ticket (``detail.ticket_comment``).
COMMENT_EVENTS = (ledger.EV_SIZE_CHANGED, ledger.EV_OWNER_DECLINED, ledger.EV_EXPERT_REJECTED)
COMMENT_WINDOW = timedelta(days=30)


def _untold(book: ledger.Ledger, now: datetime) -> Dict[str, List[Dict[str, Any]]]:
    """Per opportunity, what its ticket has not been told yet: a new size, a decline, a rejection.

    Stations and people leave the text on an event. Only ``_post_comments``, under the owner's lease,
    talks to the ticket and moves the row's marker past the event.
    """
    untold: Dict[str, List[Dict[str, Any]]] = {}
    for event in book.find_events(COMMENT_EVENTS, since=now - COMMENT_WINDOW):
        if (event.get("detail") or {}).get("ticket_comment"):
            untold.setdefault(event["opportunity_id"], []).append(event)
    return untold


def _post_comments(
    book: ledger.Ledger, client: TicketClient, untold: Dict[str, List[Dict[str, Any]]], owner: str, now: datetime
) -> int:
    posted = 0
    for opportunity_id, events in sorted(untold.items()):
        row = book.get(opportunity_id)  # read under the lease
        if row is None or row["owner"] != owner or not row.get("ticket_key"):
            continue
        ticket = dict(row.get("ticket") or {})
        if _waiting(ticket, now):
            continue
        for event in events:
            if event["id"] <= int(ticket.get("last_comment_event") or 0):
                continue
            try:
                client.comment(row["ticket_key"], event["detail"]["ticket_comment"])
            except TicketError as error:
                _failed(book, {**row, "ticket": ticket}, error, now)
                break
            ticket = {**_settled(ticket), "last_comment_event": event["id"]}
            noted = Event(ledger.EV_TICKET_COMMENTED, ACTOR, event.get("run_id"), {"about": event["event"]})
            if not book.update(opportunity_id, {"ticket": ticket}, noted, expected_status=row["status"]):
                break
            posted += 1
    return posted


def _owners_with_untold(book: ledger.Ledger, untold: Dict[str, List[Dict[str, Any]]]) -> List[str]:
    owners = []
    for opportunity_id, events in untold.items():
        row = book.get(opportunity_id)
        if row is not None and row.get("ticket_key"):
            if events[-1]["id"] > int((row.get("ticket") or {}).get("last_comment_event") or 0):
                owners.append(row["owner"])
    return owners


def run_station(
    book: ledger.Ledger, client: Optional[TicketClient], settings: TicketSettings, policy: Policy, now: datetime
) -> Dict[str, int]:
    """File a ticket for every accepted row, and pass on what ticketed rows have to tell their ticket.

    One owner at a time, under a lease: two workers running this at once cannot file the same ticket
    twice or take an owner past the weekly cap.
    """
    counts = {"filed": 0, "updated": 0, "waiting": 0, "failed": 0, "commented": 0}
    accepted = book.list([ledger.ACCEPTED])
    if client is None:
        counts["waiting"] = len(accepted)
        return counts
    untold = _untold(book, now)
    for owner in sorted({row["owner"] for row in accepted} | set(_owners_with_untold(book, untold))):
        lease = f"tickets:{owner}"
        token = book.acquire(lease, LEASE_SECONDS)
        if token is None:
            continue
        try:
            for name, n in _file_accepted(book, client, settings, policy, owner, now).items():
                counts[name] += n
            counts["commented"] += _post_comments(book, client, untold, owner, now)
        finally:
            book.release(lease, token)
    return counts


def sync(book: ledger.Ledger, client: TicketClient, settings: TicketSettings, now: datetime) -> Dict[str, int]:
    """Copy each open ticket's state onto its ledger row, so the fix check knows when a ticket closed."""
    counts = {"synced": 0, "closed": 0, "reopened": 0, "declined": 0, "failed": 0}
    for owner in sorted({row["owner"] for row in book.list([ledger.TICKETED])}):
        lease = f"tickets:{owner}"
        token = book.acquire(lease, LEASE_SECONDS)
        if token is None:
            continue
        try:
            for row in book.list([ledger.TICKETED], owner=owner):
                try:
                    state = client.state(row["ticket_key"])
                except TicketError:
                    counts["failed"] += 1
                    continue
                ticket: Dict[str, Any] = {**(row.get("ticket") or {}), "state": state.name, "synced_at": iso(now)}
                fields: Dict[str, Any] = {"ticket": ticket}
                event: Optional[Event] = None
                if state.closed and not ticket.get("closed"):
                    # Never later than now, whatever the ticket system's clock says.
                    closed_at = min(state.closed_at or now, now)
                    ticket.update(closed=True, closed_at=iso(closed_at), resolution=state.resolution)
                    detail = {"key": row["ticket_key"], "state": state.name, "resolution": state.resolution}
                    event = Event(ledger.EV_TICKET_CLOSED, ACTOR, None, detail)
                    counts["closed"] += 1
                    if state.resolution in settings.declined_resolutions:
                        reason = f"the ticket was closed as {state.resolution}"
                        fields["status"] = ledger.DECLINED
                        fields["owner_response"] = {
                            "response": "declined",
                            "reason": reason,
                            "by": f"ticket:{row['ticket_key']}",
                            "at": iso(now),
                        }
                        event = Event(
                            ledger.EV_OWNER_DECLINED,
                            ACTOR,
                            None,
                            {**detail, "reason": reason, "size": row["finding"]["size"], **ledger.rule_detail(row)},
                        )
                        counts["declined"] += 1
                elif not state.closed and ticket.get("closed"):
                    ticket.update(closed=False, closed_at=None, resolution=None)
                    event = Event(ledger.EV_TICKET_REOPENED, ACTOR, None, {"key": row["ticket_key"]})
                    counts["reopened"] += 1
                if book.update(row["opportunity_id"], fields, event, expected_status=ledger.TICKETED):
                    counts["synced"] += 1
        finally:
            book.release(lease, token)
    return counts
