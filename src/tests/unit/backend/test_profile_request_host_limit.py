#!/usr/bin/env python3
"""
Unit tests for the start host limit on /api/metrics/profile_request and /profile_request/bulk,
run in-process with the database and Slack stubbed out:

    PYTHONPATH=src/gprofiler:src/gprofiler-dev pytest src/tests/unit/backend/test_profile_request_host_limit.py
"""

from typing import Any, Dict, List

import pytest
from backend.routers import metrics_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient


class FakeDB:
    hosts_by_service: Dict[str, List[str]] = {}
    resolve_calls: List[str] = []
    saved_requests: List[Dict[str, Any]] = []
    start_commands: List[Dict[str, Any]] = []
    stop_commands: List[Dict[str, Any]] = []

    def resolve_workload_targets(self, service_name, target_scope, target_entities):
        self.resolve_calls.append(service_name)
        return {host: None for host in self.hosts_by_service.get(service_name, [])}

    def save_profiling_request(self, **kwargs):
        self.saved_requests.append(kwargs)
        return True

    def create_or_update_profiling_command(self, **kwargs):
        self.start_commands.append(kwargs["hostname"])

    def create_stop_command_for_host(self, **kwargs):
        self.stop_commands.append(kwargs["hostname"])


class FakeSlack:
    def send_rich_message_to_all_channels(self, blocks, text):
        pass


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(metrics_routes, "DBManager", FakeDB)
    monkeypatch.setattr(metrics_routes, "SlackNotifier", FakeSlack)
    monkeypatch.setattr(metrics_routes, "MAX_START_REQUEST_HOSTS", 5)
    monkeypatch.setattr(metrics_routes, "START_CONFIRMATION_HOSTS", 2)
    monkeypatch.setattr(metrics_routes, "PROFILING_SUPPORT_CONTACT", "the support team")
    FakeDB.hosts_by_service = {}
    FakeDB.resolve_calls = []
    FakeDB.saved_requests = []
    FakeDB.start_commands = []
    FakeDB.stop_commands = []
    app = FastAPI()
    app.include_router(metrics_routes.router, prefix="/api/metrics")
    return TestClient(app)


def _service_hosts(service, count):
    FakeDB.hosts_by_service[service] = [f"{service}-host-{i}" for i in range(count)]


def _service_start(service, **overrides):
    request = {
        "service_name": service,
        "request_type": "start",
        "target_scope": "service",
        "target_entities": [{"service_name": service}],
    }
    request.update(overrides)
    return request


def _service_stop(service):
    return {**_service_start(service), "request_type": "stop", "stop_level": "host"}


@pytest.mark.parametrize("dry_run", [True, False])
def test_start_over_the_limit_is_rejected(client, dry_run):
    _service_hosts("svc-a", 6)
    r = client.post("/api/metrics/profile_request", json=_service_start("svc-a", dry_run=dry_run))
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert "6 hosts (svc-a)" in detail
    assert "the limit is 5 hosts" in detail
    assert "contact the support team" in detail
    assert FakeDB.saved_requests == [] and FakeDB.start_commands == []


def test_start_at_the_limit_passes_and_asks_for_confirmation(client):
    _service_hosts("svc-a", 5)
    dry = client.post("/api/metrics/profile_request", json=_service_start("svc-a", dry_run=True)).json()
    assert dry["resolved_host_count"] == 5 and dry["requires_confirmation"] is True
    assert FakeDB.saved_requests == []

    real = client.post("/api/metrics/profile_request", json=_service_start("svc-a")).json()
    assert real["success"] is True and real["resolved_host_count"] == 5
    assert len(FakeDB.start_commands) == 5


def test_small_start_needs_no_confirmation(client):
    _service_hosts("svc-a", 2)
    r = client.post("/api/metrics/profile_request", json=_service_start("svc-a", dry_run=True)).json()
    assert r["resolved_host_count"] == 2 and r["requires_confirmation"] is False


def test_explicit_target_hosts_are_counted(client):
    hosts = {f"host-{i}": None for i in range(6)}
    r = client.post(
        "/api/metrics/profile_request",
        json={"service_name": "svc-a", "request_type": "start", "target_hosts": hosts, "dry_run": True},
    )
    assert r.status_code == 422
    assert "6 hosts" in r.json()["detail"]
    assert FakeDB.resolve_calls == []


def test_stop_is_never_limited(client):
    _service_hosts("svc-a", 6)
    r = client.post("/api/metrics/profile_request", json=_service_stop("svc-a"))
    assert r.status_code == 200
    assert r.json()["resolved_host_count"] == 6 and r.json()["requires_confirmation"] is False
    assert len(FakeDB.stop_commands) == 6


@pytest.mark.parametrize("dry_run", [True, False])
def test_bulk_limit_counts_all_starts_of_the_call(client, dry_run):
    _service_hosts("svc-a", 3)
    _service_hosts("svc-b", 3)
    r = client.post(
        "/api/metrics/profile_request/bulk",
        json={"requests": [_service_start("svc-a"), _service_start("svc-b")], "dry_run": dry_run},
    )
    assert r.status_code == 422
    msg = r.json()["detail"][0]["msg"]
    assert "6 hosts (svc-a, svc-b)" in msg and "the limit is 5 hosts" in msg
    assert FakeDB.saved_requests == []


def test_bulk_stops_do_not_count_towards_the_limit(client):
    _service_hosts("svc-a", 3)
    _service_hosts("svc-b", 6)
    r = client.post(
        "/api/metrics/profile_request/bulk",
        json={"requests": [_service_start("svc-a"), _service_stop("svc-b")], "dry_run": True},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["successful_count"] == 2
    assert body["total_resolved_hosts"] == 9
    assert body["requires_confirmation"] is True


def test_bulk_resolves_each_request_once_and_reports_unresolved_items(client):
    _service_hosts("svc-a", 2)
    r = client.post(
        "/api/metrics/profile_request/bulk",
        json={"requests": [_service_start("svc-a"), _service_start("svc-empty")]},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["successful_count"] == 1 and body["failed_count"] == 1
    assert "No active targets" in body["results"][1]["error"]
    assert body["total_resolved_hosts"] == 2 and body["requires_confirmation"] is False
    assert FakeDB.resolve_calls == ["svc-a", "svc-empty"]
    assert len(FakeDB.start_commands) == 2
