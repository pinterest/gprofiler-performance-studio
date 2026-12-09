#!/usr/bin/env python3
"""
Integration tests for ``DBManager.resolve_workload_targets``: which hosts and PIDs a profiling request selects,
for each status-page scope, over the inventory of test_refresh_workload_snapshot.py. A status row selected in the
UI must resolve to that row's targets only. Needs Postgres with the schema loaded and the backend's Python
dependencies (skipped otherwise):

    cd src && python -m pytest tests/integration/backend_db/test_resolve_workload_targets.py -v
"""

import pytest
from test_refresh_workload_snapshot import _add_inventory, manager, snapshot_db  # noqa: F401


@pytest.fixture
def resolve(snapshot_db, manager):  # noqa: F811
    _add_inventory(snapshot_db)

    def _resolve(service, scope, **entity):
        return manager.resolve_workload_targets(service, scope, [{"service_name": service, **entity}])

    return _resolve


def test_container_row_resolves_to_its_own_host(resolve):
    # svc-b's containers have no pod or namespace (plain Docker), and "web" runs on b1 and b2.
    assert resolve("svc-b", "container", hostname="b1", container_name="web") == {"b1": [100]}
    assert resolve("svc-b", "container", hostname="b2", container_name="web") == {"b2": [500]}
    assert resolve("svc-a", "container", hostname="a2", namespace="ns1", pod_name="pod-s", container_name="db") == {
        "a2": [200]
    }


def test_process_row_resolves_to_its_own_pid_on_its_own_host(resolve):
    # pid 100 / java also runs on a2 (svc-a) and on b1 (svc-b, another service).
    row = dict(namespace="ns1", pod_name="pod-x", container_name="app", process_name="java")
    assert resolve("svc-a", "process", hostname="a1", pid=100, **row) == {"a1": [100]}
    assert resolve("svc-b", "process", hostname="b2", pid=500, container_name="web", process_name="java") == {
        "b2": [500]
    }


def test_process_row_leaves_out_same_named_processes_of_its_container(snapshot_db, resolve):  # noqa: F811
    with snapshot_db.cursor() as cur:  # a second python worker next to b1's pid 400
        cur.execute(
            "INSERT INTO HeartbeatProcesses (container_row_id, pid, process_name) "
            "SELECT id, 401, 'python' FROM HeartbeatContainers WHERE container_name = 'worker'"
        )
    assert resolve("svc-b", "process", hostname="b1", pid=400, container_name="worker", process_name="python") == {
        "b1": [400]
    }
    assert resolve("svc-b", "process", container_name="worker", process_name="python") == {"b1": [400, 401]}


def test_namespace_and_pod_rows_span_hosts_whatever_hostname_they_carry(resolve):
    # The UI sends a namespace or pod row's latest-beating host; the selection is still every host of the group.
    assert resolve("svc-a", "pod", hostname="a1", namespace="ns1", pod_name="pod-s") == {
        "a1": [200],
        "a2": [200, 201],
    }
    assert resolve("svc-a", "namespace", hostname="a1", namespace="ns1") == {
        "a1": [100, 101, 102, 200],
        "a2": [200, 201],
    }


def test_selectors_without_a_hostname_still_match_across_hosts(resolve):
    assert resolve("svc-b", "container", container_name="web") == {"b1": [100], "b2": [500]}
    assert resolve("svc-b", "process", process_name="java") == {"b1": [100], "b2": [500]}


def test_host_and_service_scopes_are_unchanged(resolve):
    assert resolve("svc-a", "host", hostname="a2") == {"a2": None}
    assert resolve("svc-a", "service") == {"a1": None, "a2": None, "a3": None}
