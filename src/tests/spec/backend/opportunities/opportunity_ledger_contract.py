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
"""What the stations rely on from any ledger. Each case takes a ledger and a way to let time pass.

The same cases run against the in-memory ledger (tests/spec) and the Postgres ledger
(tests/integration/backend_db), so the fast tests that use the first say something about the second.
"""

import uuid
from typing import Any, Callable, Dict

import pytest
from backend.opportunities import ledger
from backend.opportunities.ledger import Event

Wait = Callable[[float], None]


def _run(book: ledger.Ledger, **fields: Any) -> str:
    run_id = str(uuid.uuid4())
    book.create_run(
        {
            "run_id": run_id,
            "scope": "demo",
            "analyzers": {"family": "serving-headroom", "version": "0.1.0"},
            "bundle": {"windows": {"traces": "a week"}, "clusters": {"svc": {"traced": "server_spans"}}},
            "findings": {},
            "result_meta": {"received": 0},
            "submitted_by": "test",
            **fields,
        }
    )
    return run_id


def _row(book: ledger.Ledger, run_id: str, owner: str = "team-a", status: str = ledger.PROPOSED) -> Dict[str, Any]:
    opportunity_id = f"g1-{uuid.uuid4().hex[:10]}"
    now = ledger.utcnow()
    row = {
        "opportunity_id": opportunity_id,
        "analyzer": "serving-headroom/G1",
        "analyzer_version": "0.1.0",
        "group_name": "G1",
        "rules": ["G1.1", "G1.6"],
        "rule_status": "draft",
        "owner": owner,
        "clusters": ["svc"],
        "finding": {"id": opportunity_id, "size": {"kind": "counted", "usd_per_year": 1200}, "nested": {"a": [1, 2]}},
        "size_kind": "counted",
        "usd_per_year": 1200,
        "status": status,
        "first_run_id": run_id,
        "last_run_id": run_id,
        "first_seen_at": now,
        "last_seen_at": now,
    }
    book.insert(row, Event(ledger.EV_PROPOSED, "analyzer:test", run_id))
    return row


def a_row_comes_back_as_it_was_written(book: ledger.Ledger, wait: Wait) -> None:
    run_id = _run(book)
    written = _row(book, run_id)

    read = book.get(written["opportunity_id"])

    assert read is not None
    for field in ("analyzer", "rules", "clusters", "finding", "usd_per_year", "status", "first_run_id", "last_run_id"):
        assert read[field] == written[field], field
    assert read["check_result"] is None and read["ticket_key"] is None
    assert [e["event"] for e in book.events(written["opportunity_id"])] == [ledger.EV_PROPOSED]
    assert book.get("g1-no-such-row") is None


def an_opportunity_id_is_used_once(book: ledger.Ledger, wait: Wait) -> None:
    run_id = _run(book)
    row = _row(book, run_id)

    with pytest.raises(Exception):
        book.insert({**row, "owner": "someone-else"}, Event(ledger.EV_PROPOSED, "analyzer:test", run_id))

    read = book.get(row["opportunity_id"])
    assert read is not None and read["owner"] == "team-a"
    assert len(book.events(row["opportunity_id"])) == 1


def a_write_that_expects_another_status_changes_nothing(book: ledger.Ledger, wait: Wait) -> None:
    run_id = _run(book)
    opportunity_id = _row(book, run_id)["opportunity_id"]
    move = {"status": ledger.CHECKED, "check_result": {"passed": True}}

    assert book.update(opportunity_id, move, Event("checked", "station", run_id), expected_status=ledger.GATED) is False

    read = book.get(opportunity_id)
    assert read is not None
    assert (read["status"], read["check_result"]) == (ledger.PROPOSED, None)
    assert [e["event"] for e in book.events(opportunity_id)] == [ledger.EV_PROPOSED]

    # Of two writers that both saw it proposed, one moves it.
    assert book.update(opportunity_id, move, Event("checked", "station", run_id), expected_status=ledger.PROPOSED)
    assert not book.update(opportunity_id, move, Event("checked", "station", run_id), expected_status=ledger.PROPOSED)
    assert [e["event"] for e in book.events(opportunity_id)] == [ledger.EV_PROPOSED, "checked"]


def a_write_that_expects_another_run_changes_nothing(book: ledger.Ledger, wait: Wait) -> None:
    older, newer = _run(book), _run(book)
    opportunity_id = _row(book, newer)["opportunity_id"]

    assert (
        book.update(opportunity_id, {"status": ledger.CHECKED}, None, ledger.PROPOSED, expected_run_id=older) is False
    )
    read = book.get(opportunity_id)
    assert read is not None and read["status"] == ledger.PROPOSED

    assert book.update(opportunity_id, {"status": ledger.CHECKED}, None, ledger.PROPOSED, expected_run_id=newer) is True


def only_ledger_fields_can_be_written(book: ledger.Ledger, wait: Wait) -> None:
    opportunity_id = _row(book, _run(book))["opportunity_id"]

    for field in ("opportunity_id", "created_at", "status = 'ticketed' --", "first_run_id"):
        with pytest.raises(ValueError):
            book.update(opportunity_id, {field: "x"})


def rows_are_listed_by_status_and_owner(book: ledger.Ledger, wait: Wait) -> None:
    run_id = _run(book)
    owner = f"team-{uuid.uuid4().hex[:8]}"
    proposed = _row(book, run_id, owner)["opportunity_id"]
    gated = _row(book, run_id, owner, ledger.GATED)["opportunity_id"]
    _row(book, run_id, f"{owner}-other", ledger.GATED)

    assert {r["opportunity_id"] for r in book.list(owner=owner)} == {proposed, gated}
    assert [r["opportunity_id"] for r in book.list([ledger.GATED], owner=owner)] == [gated]
    assert book.list([], owner=owner) == []


def a_row_can_hold_every_status_the_stations_use(book: ledger.Ledger, wait: Wait) -> None:
    run_id = _run(book)
    opportunity_id = _row(book, run_id)["opportunity_id"]

    # The database keeps its own list of statuses. A status the code has and the database lacks fails here.
    for status in ledger.STATUSES:
        assert book.update(opportunity_id, {"status": status}), status
        read = book.get(opportunity_id)
        assert read is not None and read["status"] == status

    assert {ledger.NOT_CONCLUDED, ledger.DOES_NOT_APPLY} <= set(ledger.STATUSES)


def events_are_found_by_kind_run_and_time_oldest_first(book: ledger.Ledger, wait: Wait) -> None:
    first_run, second_run = _run(book), _run(book)
    opportunity_id = _row(book, first_run)["opportunity_id"]
    kind = f"test_{uuid.uuid4().hex[:8]}"
    book.update(opportunity_id, {}, Event(kind, "a", first_run, {"n": 1}))
    book.update(opportunity_id, {}, Event(kind, "b", second_run, {"n": 2}))
    book.update(opportunity_id, {}, Event("another_kind", "c", second_run))

    found = book.find_events([kind])
    assert [e["detail"]["n"] for e in found] == [1, 2]
    assert found[0]["id"] < found[1]["id"]
    assert [e["actor"] for e in book.find_events([kind], run_id=second_run)] == ["b"]
    assert book.find_events([kind], since=found[1]["created_at"])[-1]["detail"] == {"n": 2}
    assert book.find_events([kind], since=ledger.utcnow().replace(year=2999)) == []


def runs_are_listed_newest_first_without_their_evidence(book: ledger.Ledger, wait: Wait) -> None:
    older = _run(book, scope="older")
    newer = _run(book, scope="newer", findings={"g1-svc": {"id": "g1-svc"}})

    listed = book.list_runs(2)

    assert [run["run_id"] for run in listed] == [newer, older]
    assert "bundle" not in listed[0] and "findings" not in listed[0]
    full = book.get_run(newer)
    assert full is not None
    assert full["findings"] == {"g1-svc": {"id": "g1-svc"}}
    assert full["bundle"]["clusters"] == {"svc": {"traced": "server_spans"}}
    book.update_run_meta(newer, {"received": 7})
    again = book.get_run(newer)
    assert again is not None and again["result_meta"] == {"received": 7}
    with pytest.raises(Exception):
        _run(book, run_id=newer)


def a_lease_has_one_holder_until_it_is_released_or_runs_out(book: ledger.Ledger, wait: Wait) -> None:
    name = f"tickets:{uuid.uuid4().hex[:8]}"
    token = book.acquire(name, 60)
    assert token
    assert book.acquire(name, 60) is None

    book.release(name, "not-the-token")  # someone else's release does not free it
    assert book.acquire(name, 60) is None

    book.release(name, token)
    short = book.acquire(name, 1)
    assert short
    wait(2.1)  # a holder that died never releases; the lease ends on its own
    assert book.acquire(name, 60)


CASES = [
    a_row_comes_back_as_it_was_written,
    an_opportunity_id_is_used_once,
    a_write_that_expects_another_status_changes_nothing,
    a_write_that_expects_another_run_changes_nothing,
    only_ledger_fields_can_be_written,
    rows_are_listed_by_status_and_owner,
    a_row_can_hold_every_status_the_stations_use,
    events_are_found_by_kind_run_and_time_oldest_first,
    runs_are_listed_newest_first_without_their_evidence,
    a_lease_has_one_holder_until_it_is_released_or_runs_out,
]
