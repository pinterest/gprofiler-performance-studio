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
"""The opportunity API over HTTP: who may call what, and how a refusal reaches the caller.

What the stations do with a request is covered in tests/spec/backend/opportunities; these tests
cover only what the HTTP layer adds. The ledger is the in-memory one, behind the same dependency
the real app resolves to Postgres.

    cd src && python -m pytest tests/unit/backend/test_opportunities_routes.py -q
"""

import sys
from pathlib import Path

import pytest

_SRC_ROOT = Path(__file__).resolve().parents[3]
for _path in (
    _SRC_ROOT / "gprofiler",
    _SRC_ROOT / "gprofiler-dev",
    _SRC_ROOT / "tests" / "spec" / "backend" / "opportunities",
):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

pytest.importorskip("fastapi", reason="fastapi is required for the route tests")

from backend import config  # noqa: E402
from backend.opportunities import ledger  # noqa: E402
from backend.opportunities.policy import PolicyError  # noqa: E402
from backend.routers import opportunities_routes  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from opportunity_support import finding, make_pipeline, policy_data, run_payload  # noqa: E402

API = "/api/opportunities"
STATION = {"X-Opportunity-Station-Token": "station-secret", "X-Opportunity-Station": "weekly-run"}


@pytest.fixture
def pipeline():
    return make_pipeline(ledger.InMemoryLedger(), policy=policy_data(experts=["expert-a"]))


@pytest.fixture
def client(pipeline, monkeypatch):
    monkeypatch.setattr(config, "OPPORTUNITY_STATION_TOKEN", "station-secret")
    monkeypatch.setattr(config, "OPPORTUNITY_USER_HEADER", "")
    app = FastAPI()
    app.include_router(opportunities_routes.router, prefix=API)
    app.dependency_overrides[opportunities_routes.get_pipeline] = lambda: pipeline
    return TestClient(app)


def _gated_ranker(client):
    """g1-ranker, reported and verified through the API, waiting for an expert. Returns its run id."""
    run_id = client.post(f"{API}/runs", json=run_payload([finding("g1-ranker")]), headers=STATION).json()["run_id"]
    verdict = {"run_id": run_id, "verdict": "supported", "confidence": 0.9, "note": "holds"}
    assert client.post(f"{API}/g1-ranker/verification", json=verdict, headers=STATION).status_code == 200
    return run_id


def test_a_run_goes_in_through_the_station_calls_and_comes_out_in_the_views(client):
    run_id = _gated_ranker(client)

    queue = client.get(API, params={"view": "vetting"}).json()["queue"]
    assert [row["id"] for row in queue] == ["g1-ranker"]
    assert queue[0]["verification"]["by"] == "station:weekly-run"

    accepted = client.post(
        f"{API}/g1-ranker/verdict", json={"run_id": run_id, "verdict": "accepted", "actor": "expert-a"}
    )
    assert accepted.status_code == 200
    assert accepted.json()["opportunity"]["status"] == "accepted"

    detail = client.get(f"{API}/g1-ranker").json()
    assert [event["event"] for event in detail["events"]][-1] == "expert_accepted"
    assert [
        row["id"] for row in client.get(API, params={"view": "my_services", "owner": "ranking-team"}).json()["rows"]
    ] == ["g1-ranker"]
    assert client.get(API).json()["totals"]["vetted"]["usd_per_year"] == 900_000


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("post", "/runs", run_payload([finding("g1-ranker")])),
        ("post", "/g1-ranker/verification", {"run_id": "x", "verdict": "supported", "confidence": 1, "note": "n"}),
        ("post", "/advance", None),
        ("post", "/tickets/sync", None),
    ],
)
@pytest.mark.parametrize("headers", [{}, {"X-Opportunity-Station-Token": "wrong"}])
def test_station_calls_need_the_station_token(client, pipeline, method, path, body, headers):
    response = getattr(client, method)(f"{API}{path}", json=body, headers=headers)

    assert response.status_code == 401
    assert pipeline.book.list() == [] and pipeline.book.list_runs() == []


def test_a_person_cannot_act_under_a_stations_name_or_without_a_name(client):
    run_id = _gated_ranker(client)

    for actor in ("station:gate", "analyzer:serving-headroom", "", None):
        response = client.post(
            f"{API}/g1-ranker/verdict", json={"run_id": run_id, "verdict": "accepted", "actor": actor}
        )
        assert response.status_code == 400, actor

    assert client.get(f"{API}/g1-ranker").json()["opportunity"]["status"] == "gated"


def test_with_a_user_header_configured_the_name_in_the_request_body_is_ignored(client, monkeypatch):
    monkeypatch.setattr(config, "OPPORTUNITY_USER_HEADER", "X-Remote-User")
    run_id = _gated_ranker(client)
    verdict = {"run_id": run_id, "verdict": "accepted", "actor": "expert-a"}

    assert client.post(f"{API}/g1-ranker/verdict", json=verdict).status_code == 401
    # Signed in as someone the policy file does not list as an expert, claiming to be one in the body.
    assert (
        client.post(f"{API}/g1-ranker/verdict", json=verdict, headers={"X-Remote-User": "visitor"}).status_code == 403
    )
    assert client.get(f"{API}/settings", headers={"X-Remote-User": "visitor"}).json()["may_vet"] is False

    done = client.post(
        f"{API}/g1-ranker/verdict", json={**verdict, "actor": "visitor"}, headers={"X-Remote-User": "expert-a"}
    )
    assert done.status_code == 200
    assert done.json()["opportunity"]["expert"]["by"] == "expert-a"


def test_refusals_reach_the_caller_with_the_reason(client):
    run_id = _gated_ranker(client)

    def verdict(**body):
        return client.post(f"{API}/g1-ranker/verdict", json={"run_id": run_id, "actor": "expert-a", **body})

    assert verdict(verdict="rejected").status_code == 400  # a rejection needs a reason
    assert client.post(f"{API}/g1-nothing/decline", json={"reason": "no", "actor": "owner"}).status_code == 404
    assert client.get(f"{API}/g1-nothing").status_code == 404
    not_expert = client.post(f"{API}/g1-ranker/verdict", json={"run_id": run_id, "verdict": "accepted", "actor": "x"})
    assert not_expert.status_code == 403
    stale = client.post(
        f"{API}/g1-ranker/verdict",
        json={"run_id": "00000000-0000-0000-0000-000000000000", "verdict": "accepted", "actor": "expert-a"},
    )
    assert stale.status_code == 409 and "newer evidence" in stale.json()["detail"]
    assert client.get(API, params={"view": "everything"}).status_code == 400
    assert client.get(f"{API}/..%2F..%2Fetc").status_code in (404, 422)
    assert (
        client.post(
            f"{API}/runs", json={**run_payload(), "analyzer": {"family": "made-up"}}, headers=STATION
        ).status_code
        == 400
    )


def test_a_policy_file_that_cannot_be_read_stops_writes_and_still_lets_people_read(client, pipeline):
    run_id = _gated_ranker(client)

    def broken():
        raise PolicyError("the policy file is not valid JSON")

    pipeline.load_policy = broken

    verdict = {"run_id": run_id, "verdict": "accepted", "actor": "expert-a"}
    assert client.post(f"{API}/g1-ranker/verdict", json=verdict).status_code == 503
    assert client.post(f"{API}/advance", headers=STATION).status_code == 503
    assert client.get(f"{API}/g1-ranker").json()["opportunity"]["status"] == "gated"
    assert client.get(API, params={"view": "vetting"}).status_code == 200
    assert "not valid JSON" in client.get(f"{API}/settings").json()["policy_error"]
