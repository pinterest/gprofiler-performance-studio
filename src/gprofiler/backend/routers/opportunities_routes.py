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
"""Efficiency opportunities: the ledger's API (docs/EFFICIENCY_OPPORTUNITIES.md).

    people    GET  ""                          program review, vetting queue or my services
              GET  /{id}                       one opportunity: evidence, history, other findings on its clusters
              POST /{id}/priority              leaders: pursue, or later
              POST /{id}/verdict               experts: accept or reject
              POST /{id}/decline               owners: decline, with a reason
    stations  POST /runs                       analyzers hand over a run
              GET  /pending_verification       the verifier's work list
              POST /{id}/verification          the verifier's verdict
              POST /advance, /tickets/sync     a scheduler runs the code stations and reads ticket states

The station calls take the station token when one is configured. Agents hold that token and nothing
else, so the most an agent can do is propose a finding or give a verdict on one.
"""

import hmac
import json
from functools import lru_cache
from logging import getLogger
from typing import Any, Dict, Optional

from backend import config
from backend.models.opportunities_models import (
    DeclineRequest,
    PriorityRequest,
    RunRequest,
    VerdictRequest,
    VerificationRequest,
)
from backend.opportunities import pipeline as stations
from backend.opportunities import tickets, views
from backend.opportunities.policy import Policy, PolicyError, load_policy
from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request

logger = getLogger(__name__)
router = APIRouter()

VIEWS = ("program_review", "vetting", "my_services")
# Names the stations write into the history. A person cannot take one.
RESERVED_ACTORS = ("station:", "analyzer:", "ticket:")
ID_PATH = Path(..., regex=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")


def _policy() -> Policy:
    return load_policy(config.OPPORTUNITY_POLICY_PATH or None)


def _ticket_settings() -> tickets.TicketSettings:
    try:
        projects = json.loads(config.OPPORTUNITY_TICKET_PROJECTS or "{}")
    except ValueError:
        projects = None
    if not isinstance(projects, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and tickets.PROJECT_KEY.match(v) for k, v in projects.items()
    ):
        # A mapping that cannot be read files nothing, rather than filing everything in the default project.
        logger.error("OPPORTUNITY_TICKET_PROJECTS is not a JSON object of owner -> project key; no tickets are filed")
        return tickets.TicketSettings(ui_base_url=config.OPPORTUNITY_UI_BASE_URL)
    return tickets.TicketSettings(
        default_project=config.OPPORTUNITY_TICKET_DEFAULT_PROJECT or None,
        owner_projects=projects,
        ui_base_url=config.OPPORTUNITY_UI_BASE_URL,
        declined_resolutions=tuple(config.OPPORTUNITY_DECLINED_RESOLUTIONS),
    )


@lru_cache(maxsize=1)
def get_pipeline() -> stations.Pipeline:
    from gprofiler_dev.postgres.opportunity_ledger import PostgresOpportunityLedger

    client = None
    if config.OPPORTUNITY_JIRA_BASE_URL and config.OPPORTUNITY_JIRA_TOKEN:
        client = tickets.JiraClient(
            config.OPPORTUNITY_JIRA_BASE_URL,
            config.OPPORTUNITY_JIRA_TOKEN,
            user=config.OPPORTUNITY_JIRA_USER or None,
            issue_type=config.OPPORTUNITY_JIRA_ISSUE_TYPE,
        )
    return stations.Pipeline(PostgresOpportunityLedger(), _policy, client, _ticket_settings())


def _user(request: Request) -> Optional[str]:
    """The signed-in user, when a proxy names them in a header this backend is told to trust."""
    if not config.OPPORTUNITY_USER_HEADER:
        return None
    return request.headers.get(config.OPPORTUNITY_USER_HEADER, "").strip()[: stations.MAX_ACTOR] or None


def _person(request: Request, declared: Optional[str]) -> str:
    if config.OPPORTUNITY_USER_HEADER:
        name = _user(request)
        if not name:
            raise HTTPException(401, detail="sign in to do this")
    else:
        name = (declared or "").strip()[: stations.MAX_ACTOR]
        if not name:
            raise HTTPException(400, detail="actor: say who is doing this")
    if name.startswith(RESERVED_ACTORS):
        raise HTTPException(400, detail="actor: that name is kept for the stations")
    return name


def station(
    x_opportunity_station_token: Optional[str] = Header(None),
    x_opportunity_station: Optional[str] = Header(None),
) -> str:
    """Who is writing for a station: an agent runner or a scheduler, named ``station:<name>`` in the history."""
    expected = config.OPPORTUNITY_STATION_TOKEN
    if expected and not hmac.compare_digest((x_opportunity_station_token or "").encode(), expected.encode()):
        raise HTTPException(401, detail="a station token is required")
    name = "".join(c for c in (x_opportunity_station or "unnamed") if c.isalnum() or c in "-_.")[:100]
    return f"station:{name or 'unnamed'}"


def _run(action):
    """Carry out a pipeline call and turn what it refuses into the matching HTTP answer."""
    try:
        return action()
    except stations.Invalid as e:
        raise HTTPException(400, detail=str(e))
    except stations.Forbidden as e:
        raise HTTPException(403, detail=str(e))
    except stations.NotFound as e:
        raise HTTPException(404, detail=str(e))
    except stations.Conflict as e:
        raise HTTPException(409, detail=str(e))
    except PolicyError as e:
        # Nothing moves while the policy file cannot be read. The reason goes to whoever can fix it.
        logger.error("opportunity policy file cannot be used: %s", e)
        raise HTTPException(503, detail=f"the policy file cannot be used, so nothing moves until it is fixed: {e}")


# ------------------------------------------------------------------ reads


@router.get("", response_model=Dict[str, Any])
def list_opportunities(
    view: str = Query("program_review", description=" | ".join(VIEWS)),
    owner: Optional[str] = Query(None, max_length=200, description="my_services: the owning team"),
    pipeline: stations.Pipeline = Depends(get_pipeline),
):
    if view == "program_review":
        return views.program_review(pipeline.book)
    if view == "vetting":
        return views.vetting(pipeline.book)
    if view == "my_services":
        return views.my_services(pipeline.book, owner or None)
    raise HTTPException(400, detail=f"view: must be one of {', '.join(VIEWS)}")


@router.get("/settings", response_model=Dict[str, Any])
def get_settings(request: Request, pipeline: stations.Pipeline = Depends(get_pipeline)):
    """What the pages need to know about this deployment: who the reader is and what they may do."""
    user = _user(request)
    out: Dict[str, Any] = {
        "identity": "header" if config.OPPORTUNITY_USER_HEADER else "self_declared",
        "user": user,
        "tickets_configured": pipeline.ticket_client is not None,
        "policy_error": None,
    }
    try:
        policy = pipeline.load_policy()
    except PolicyError as e:
        out["policy_error"] = str(e)
        return out
    out.update(
        # With a trusted user header the answer is for this reader. Without one the lists only say
        # whether the action is open to everyone.
        may_vet=not policy.experts or (user in policy.experts if user else None),
        may_prioritize=not policy.leaders or (user in policy.leaders if user else None),
        min_confidence_for_ticket=policy.min_confidence_for_ticket,
        reraise_size_change_pct=policy.reraise_size_change_pct,
        weekly_ticket_cap_per_owner=policy.weekly_ticket_cap_per_owner,
        l1={
            "min_verdicts": policy.l1_min_verdicts,
            "min_accept_rate": policy.l1_min_accept_rate,
            "expert_sample_pct": policy.l1_expert_sample_pct,
        },
    )
    return out


@router.get("/rules", response_model=Dict[str, Any])
def list_rules(pipeline: stations.Pipeline = Depends(get_pipeline)):
    """The scorecard: each rule's level and its record."""
    return {"rules": _run(lambda: views.rules(pipeline.book, pipeline.load_policy()))}


@router.get("/runs", response_model=Dict[str, Any])
def list_runs(limit: int = Query(20, ge=1, le=100), pipeline: stations.Pipeline = Depends(get_pipeline)):
    return {"runs": views.runs(pipeline.book, limit)}


@router.get("/pending_verification", response_model=Dict[str, Any])
def pending_verification(limit: int = Query(20, ge=1, le=100), pipeline: stations.Pipeline = Depends(get_pipeline)):
    """The verifier's work list: checked findings with their evidence and the other findings on their clusters."""
    return _run(lambda: views.pending_verification(pipeline.book, pipeline.load_policy(), limit))


@router.get("/{opportunity_id}", response_model=Dict[str, Any], responses={404: {"description": "no such opportunity"}})
def get_opportunity(opportunity_id: str = ID_PATH, pipeline: stations.Pipeline = Depends(get_pipeline)):
    try:
        policy: Optional[Policy] = pipeline.load_policy()
    except PolicyError:
        policy = None  # the evidence and the history can still be read
    found = views.detail(pipeline.book, policy, opportunity_id)
    if found is None:
        raise HTTPException(404, detail="no such opportunity")
    return found


# ------------------------------------------------------------------ stations


@router.post("/runs", response_model=Dict[str, Any])
def post_run(body: RunRequest, actor: str = Depends(station), pipeline: stations.Pipeline = Depends(get_pipeline)):
    """Take one analysis run. The proxy in front of the backend limits how large a run can be."""
    return _run(lambda: pipeline.ingest_run(body.dict(exclude={"actor"}), actor))


@router.post("/advance", response_model=Dict[str, Any])
def post_advance(actor: str = Depends(station), pipeline: stations.Pipeline = Depends(get_pipeline)):
    """Run the code stations on whatever is ready. Safe to call at any time; a scheduler calls it."""
    return {"stations": _run(pipeline.advance)}


@router.post("/tickets/sync", response_model=Dict[str, Any])
def post_ticket_sync(actor: str = Depends(station), pipeline: stations.Pipeline = Depends(get_pipeline)):
    """Read the state of every open ticket, so the fix check knows which ones closed."""
    return _run(pipeline.sync_tickets)


@router.post("/{opportunity_id}/verification", response_model=Dict[str, Any])
def post_verification(
    body: VerificationRequest,
    opportunity_id: str = ID_PATH,
    actor: str = Depends(station),
    pipeline: stations.Pipeline = Depends(get_pipeline),
):
    row = _run(
        lambda: pipeline.record_verification(
            opportunity_id, body.run_id, body.verdict, body.confidence, body.note, body.conflicts_with, actor
        )
    )
    return {"opportunity": views.public(row)}


# ------------------------------------------------------------------ people


@router.post("/{opportunity_id}/priority", response_model=Dict[str, Any])
def post_priority(
    request: Request,
    body: PriorityRequest,
    opportunity_id: str = ID_PATH,
    pipeline: stations.Pipeline = Depends(get_pipeline),
):
    actor = _person(request, body.actor)
    row = _run(lambda: pipeline.set_priority(opportunity_id, body.priority, body.note, actor))
    return {"opportunity": views.public(row)}


@router.post("/{opportunity_id}/verdict", response_model=Dict[str, Any])
def post_verdict(
    request: Request,
    body: VerdictRequest,
    opportunity_id: str = ID_PATH,
    pipeline: stations.Pipeline = Depends(get_pipeline),
):
    actor = _person(request, body.actor)
    row = _run(lambda: pipeline.record_verdict(opportunity_id, body.run_id, body.verdict, body.reason, actor))
    return {"opportunity": views.public(row)}


@router.post("/{opportunity_id}/decline", response_model=Dict[str, Any])
def post_decline(
    request: Request,
    body: DeclineRequest,
    opportunity_id: str = ID_PATH,
    pipeline: stations.Pipeline = Depends(get_pipeline),
):
    actor = _person(request, body.actor)
    row = _run(lambda: pipeline.decline(opportunity_id, body.reason, actor))
    return {"opportunity": views.public(row)}
