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
"""The Jira client over real HTTP, against the stand-in in scripts/opportunities/dev_ticket_server.py.

The stand-in follows the documented shape of Jira's REST API v2. It is not a Jira, so these tests
show the client speaks that shape; they do not show a given Jira accepts it.

    cd src && python -m pytest tests/unit/backend/test_opportunity_jira_client.py -q
"""

import sys
from datetime import datetime
from pathlib import Path

import pytest

_SRC_ROOT = Path(__file__).resolve().parents[3]
for _path in (_SRC_ROOT / "gprofiler", _SRC_ROOT.parent / "scripts" / "opportunities"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

pytest.importorskip("requests", reason="requests is required for the Jira client")

import dev_ticket_server  # noqa: E402
from backend.opportunities import tickets  # noqa: E402


@pytest.fixture
def jira():
    server, store = dev_ticket_server.serve()
    yield f"http://127.0.0.1:{server.server_address[1]}", store
    server.shutdown()
    server.server_close()


def test_a_ticket_is_created_found_by_its_label_commented_on_and_read_back(jira):
    url, store = jira
    client = tickets.JiraClient(url, "secret-token", issue_type="Story")

    assert client.find("opp-g1-ranker") is None
    ticket = client.create(
        "RANK", "Raise the CPU target", "the description", ["efficiency-opportunity", "opp-g1-ranker"]
    )
    assert (ticket.key, ticket.url) == ("RANK-1", f"{url}/browse/RANK-1")
    assert client.find("opp-g1-ranker") == ticket
    assert client.find("opp-g1-other") is None

    sent = store.issues["RANK-1"]["fields"]
    assert sent == {
        "project": {"key": "RANK"},
        "summary": "Raise the CPU target",
        "description": "the description",
        "issuetype": {"name": "Story"},
        "labels": ["efficiency-opportunity", "opp-g1-ranker"],
    }

    client.comment("RANK-1", "the saving is now larger")
    assert store.issues["RANK-1"]["comments"] == ["the saving is now larger"]

    assert client.state("RANK-1") == tickets.TicketState("Open", False, None, None)
    store.close("RANK-1", "Won't Do")
    state = client.state("RANK-1")
    assert (state.name, state.closed, state.resolution) == ("Closed", True, "Won't Do")
    assert isinstance(state.closed_at, datetime) and state.closed_at.tzinfo is None


def test_the_token_goes_as_a_bearer_token_or_as_basic_auth_with_a_user(jira):
    url, store = jira

    tickets.JiraClient(url, "secret-token").find("opp-x")
    tickets.JiraClient(url, "secret-token", user="bot@example.com").find("opp-x")

    bearer, basic = (request["headers"]["Authorization"] for request in store.requests)
    assert bearer == "Bearer secret-token"
    assert basic.startswith("Basic ") and "secret-token" not in basic


def test_a_failure_is_reported_without_the_ticket_text_or_the_token(jira):
    url, store = jira
    client = tickets.JiraClient(url, "secret-token")
    store.fail_with = 500

    with pytest.raises(tickets.TicketError) as refused:
        client.create("RANK", "a summary nobody should log", "a description nobody should log", [])

    assert str(refused.value) == "the ticket system answered 500 to POST /rest/api/2/issue"

    unreachable = tickets.JiraClient("http://127.0.0.1:1", "secret-token", timeout=2)
    with pytest.raises(tickets.TicketError) as down:
        unreachable.find("opp-x")
    assert "secret-token" not in str(down.value) and "could not reach" in str(down.value)


def test_an_answer_that_is_not_a_ticket_key_is_refused(jira, monkeypatch):
    url, store = jira
    client = tickets.JiraClient(url, "secret-token")
    monkeypatch.setattr(store, "create", lambda fields: "javascript:alert(1)")

    with pytest.raises(tickets.TicketError):
        client.create("RANK", "summary", "description", [])
