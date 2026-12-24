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
"""Postgres storage for the efficiency opportunity ledger.

Tables: EfficiencyRuns, EfficiencyOpportunities, EfficiencyOpportunityEvents, EfficiencyLeases
(scripts/setup/postgres/migrations/add_efficiency_opportunities.sql).

This class stores and returns plain state. What a status means, and who may move a row from one
status to the next, is decided by the stations in ``backend.opportunities``.
"""

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, NamedTuple, Optional

import psycopg2.extras
from gprofiler_dev.postgres import get_postgres_db

RUN_FIELDS = ("run_id", "scope", "analyzers", "bundle", "findings", "result_meta", "submitted_by")

CREATE_FIELDS = (
    "opportunity_id",
    "analyzer",
    "analyzer_version",
    "group_name",
    "rules",
    "rule_status",
    "owner",
    "clusters",
    "finding",
    "size_kind",
    "usd_per_year",
    "status",
    "first_run_id",
    "last_run_id",
    "first_seen_at",
    "last_seen_at",
)

# Columns that may change once a row exists. UPDATE statements are built from these names only, so
# a field name from a caller never reaches the SQL text.
MUTABLE_FIELDS = (
    "analyzer",
    "analyzer_version",
    "group_name",
    "rules",
    "rule_status",
    "owner",
    "clusters",
    "finding",
    "size_kind",
    "usd_per_year",
    "status",
    "last_run_id",
    "last_seen_at",
    "check_result",
    "verification",
    "gate",
    "priority",
    "priority_detail",
    "expert",
    "ticket",
    "ticket_key",
    "owner_response",
    "fix",
    "outcome",
)

JSON_FIELDS = (
    "finding",
    "check_result",
    "verification",
    "gate",
    "priority_detail",
    "expert",
    "ticket",
    "owner_response",
    "fix",
    "outcome",
)

_ROW_COLUMNS = """
    opportunity_id, analyzer, analyzer_version, group_name, rules, rule_status, owner, clusters, finding,
    size_kind, usd_per_year, status, first_run_id::text AS first_run_id, last_run_id::text AS last_run_id,
    first_seen_at, last_seen_at, check_result, verification, gate, priority, priority_detail, expert, ticket,
    ticket_key, owner_response, fix, outcome, created_at, updated_at
"""


class Event(NamedTuple):
    """One line of an opportunity's history: which station or person did what."""

    event: str
    actor: str
    run_id: Optional[str] = None
    detail: Optional[Dict[str, Any]] = None


def utcnow() -> datetime:
    """Naive UTC, matching the ``timestamp`` columns the rest of the schema uses."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _adapt(name: str, value: Any) -> Any:
    if name in JSON_FIELDS and value is not None:
        return psycopg2.extras.Json(value)
    return value


_INSERT_EVENT = """
    INSERT INTO EfficiencyOpportunityEvents (opportunity_id, event, actor, run_id, detail, created_at)
    VALUES (%s, %s, %s, %s, %s, %s)
"""


def _event_args(opportunity_id: str, event: Event, now: datetime) -> tuple:
    detail = psycopg2.extras.Json(event.detail) if event.detail is not None else None
    return (opportunity_id, event.event, event.actor, event.run_id, detail, now)


class PostgresOpportunityLedger:
    @property
    def db(self):
        # Resolved per call, like DBManager.db: each request thread may own its connection.
        return get_postgres_db()

    def create_run(self, run: Dict[str, Any]) -> None:
        self.db.execute(
            """
            INSERT INTO EfficiencyRuns
                (run_id, scope, analyzers, bundle, findings, result_meta, submitted_by, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                run["run_id"],
                run["scope"],
                psycopg2.extras.Json(run["analyzers"]),
                psycopg2.extras.Json(run["bundle"]),
                psycopg2.extras.Json(run["findings"]),
                psycopg2.extras.Json(run["result_meta"]),
                run["submitted_by"],
                utcnow(),
            ),
            has_value=False,
        )

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        return self.db.execute(
            """
            SELECT run_id::text AS run_id, scope, analyzers, bundle, findings, result_meta, submitted_by, created_at
            FROM EfficiencyRuns WHERE run_id = %s
            """,
            (run_id,),
            return_dict=True,
        )

    def update_run_meta(self, run_id: str, result_meta: Dict[str, Any]) -> None:
        self.db.execute(
            "UPDATE EfficiencyRuns SET result_meta = %s WHERE run_id = %s",
            (psycopg2.extras.Json(result_meta), run_id),
            has_value=False,
        )

    def list_runs(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Newest first, without the evidence file and the findings."""
        return self.db.execute(
            """
            SELECT run_id::text AS run_id, scope, analyzers, result_meta, submitted_by, created_at
            FROM EfficiencyRuns ORDER BY ID DESC LIMIT %s
            """,
            (limit,),
            return_dict=True,
            fetch_all=True,
        )

    def get(self, opportunity_id: str) -> Optional[Dict[str, Any]]:
        return self.db.execute(
            f"SELECT {_ROW_COLUMNS} FROM EfficiencyOpportunities WHERE opportunity_id = %s",
            (opportunity_id,),
            return_dict=True,
        )

    def list(self, statuses: Optional[Iterable[str]] = None, owner: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.db.execute(
            f"""
            SELECT {_ROW_COLUMNS} FROM EfficiencyOpportunities
            WHERE (%(statuses)s::text[] IS NULL OR status = ANY(%(statuses)s::text[]))
              AND (%(owner)s::text IS NULL OR owner = %(owner)s::text)
            ORDER BY opportunity_id
            """,
            {"statuses": list(statuses) if statuses is not None else None, "owner": owner},
            return_dict=True,
            fetch_all=True,
        )

    def insert(self, row: Dict[str, Any], event: Event) -> None:
        now = utcnow()
        columns = ", ".join(CREATE_FIELDS)
        placeholders = ", ".join(["%s"] * len(CREATE_FIELDS))
        with self.db.transaction() as cursor:
            cursor.execute(
                f"""
                INSERT INTO EfficiencyOpportunities ({columns}, created_at, updated_at)
                VALUES ({placeholders}, %s, %s)
                """,
                tuple(_adapt(name, row[name]) for name in CREATE_FIELDS) + (now, now),
            )
            cursor.execute(_INSERT_EVENT, _event_args(row["opportunity_id"], event, now))

    def update(
        self,
        opportunity_id: str,
        fields: Dict[str, Any],
        event: Optional[Event] = None,
        expected_status: Optional[str] = None,
        expected_run_id: Optional[str] = None,
    ) -> bool:
        """Write ``fields`` and the event in one transaction. With ``expected_status`` or
        ``expected_run_id``, write only if the row still has them, and return False otherwise."""
        unknown = set(fields) - set(MUTABLE_FIELDS)
        if unknown:
            raise ValueError(f"not a writable ledger field: {sorted(unknown)}")
        now = utcnow()
        names = [name for name in MUTABLE_FIELDS if name in fields]
        assignments = ", ".join([f"{name} = %s" for name in names] + ["updated_at = %s"])
        args: List[Any] = [_adapt(name, fields[name]) for name in names] + [now, opportunity_id]
        expected = ""
        if expected_status is not None:
            expected += " AND status = %s"
            args.append(expected_status)
        if expected_run_id is not None:
            expected += " AND last_run_id = %s"
            args.append(expected_run_id)
        with self.db.transaction() as cursor:
            cursor.execute(
                f"UPDATE EfficiencyOpportunities SET {assignments} WHERE opportunity_id = %s{expected} RETURNING ID",
                tuple(args),
            )
            if cursor.fetchone() is None:
                return False
            if event is not None:
                cursor.execute(_INSERT_EVENT, _event_args(opportunity_id, event, now))
        return True

    def events(self, opportunity_id: str) -> List[Dict[str, Any]]:
        return self.db.execute(
            """
            SELECT ID AS id, opportunity_id, event, actor, run_id::text AS run_id, detail, created_at
            FROM EfficiencyOpportunityEvents WHERE opportunity_id = %s ORDER BY ID
            """,
            (opportunity_id,),
            return_dict=True,
            fetch_all=True,
        )

    def find_events(
        self, names: Iterable[str], run_id: Optional[str] = None, since: Optional[datetime] = None
    ) -> List[Dict[str, Any]]:
        """Events of the given kinds across all opportunities, oldest first."""
        return self.db.execute(
            """
            SELECT ID AS id, opportunity_id, event, actor, run_id::text AS run_id, detail, created_at
            FROM EfficiencyOpportunityEvents
            WHERE event = ANY(%(names)s::text[])
              AND (%(run_id)s::uuid IS NULL OR run_id = %(run_id)s::uuid)
              AND (%(since)s::timestamp IS NULL OR created_at >= %(since)s::timestamp)
            ORDER BY ID
            """,
            {"names": list(names), "run_id": run_id, "since": since},
            return_dict=True,
            fetch_all=True,
        )

    def acquire(self, name: str, ttl_seconds: int) -> Optional[str]:
        """Take a lease, or return None while someone else holds it. The database clock decides when a
        lease has run out, so backend hosts with different clocks agree."""
        token = uuid.uuid4().hex
        taken = self.db.execute(
            """
            INSERT INTO EfficiencyLeases (name, token, expires_at)
            VALUES (%(name)s, %(token)s, (now() AT TIME ZONE 'utc') + make_interval(secs => %(ttl)s))
            ON CONFLICT (name) DO UPDATE SET token = EXCLUDED.token, expires_at = EXCLUDED.expires_at
            WHERE EfficiencyLeases.expires_at < (now() AT TIME ZONE 'utc')
            RETURNING token
            """,
            {"name": name, "token": token, "ttl": ttl_seconds},
        )
        return token if taken == token else None

    def release(self, name: str, token: str) -> None:
        self.db.execute("DELETE FROM EfficiencyLeases WHERE name = %s AND token = %s", (name, token), has_value=False)
