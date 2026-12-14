#!/usr/bin/env python3
"""
Fast acceptance tests for the PMU event validation guardrail
(WORKLOAD_LEVEL_PROFILING_SPEC.md AT-S9).

These exercise the pure decision logic in
``backend.utils.dynamic_profiling_utils`` with an in-memory fake DBManager, so
they run in-process with no database or HTTP server (fast).

Run:
    cd src && python -m pytest tests/spec/backend/test_pmu_events_spec.py -v
"""

import pytest

pytest.importorskip("pydantic", reason="pydantic is required for these spec tests")
pytest.importorskip("humps", reason="pyhumps is required for these spec tests")

try:
    from backend.models.metrics_models import BulkProfilingRequest, ProfilingRequest
    from backend.utils.dynamic_profiling_utils import validate_pmu_events
except Exception as exc:  # pragma: no cover - environment guard
    pytest.skip(f"backend modules not importable: {exc}", allow_module_level=True)


class FakeDBManager:
    """Minimal stand-in for DBManager covering only the method the PMU guardrail calls."""

    def __init__(self, *, unsupported_events=None):
        self._unsupported_events = set(unsupported_events or [])

    def validate_perf_events_support(self, service_name, requested_events, target_hostnames=None):
        bad = sorted(self._unsupported_events.intersection(requested_events))
        if bad:
            return {"valid": False, "error_message": f"Unsupported perf events: {', '.join(bad)}"}
        return {"valid": True, "error_message": None}


def _start_request(**overrides) -> ProfilingRequest:
    data = {
        "service_name": "svc-a",
        "request_type": "start",
        "target_scope": "host",
        "target_hosts": {"host-a": None},
    }
    data.update(overrides)
    return ProfilingRequest(**data)


def _bulk(*requests) -> BulkProfilingRequest:
    return BulkProfilingRequest(requests=list(requests))


def _perf_args(events, mode="enabled_restricted"):
    return {"profiler_configs": {"perf": {"mode": mode, "events": events}}}


# ---------------------------------------------------------------------------
# AT-S9 — PMU validation
# ---------------------------------------------------------------------------


class TestPmuValidationSpec:
    def test_supported_events_pass(self):
        db = FakeDBManager(unsupported_events=[])
        req = _start_request(additional_args=_perf_args(["cycles", "instructions"]))
        ok, err = validate_pmu_events(_bulk(req), db)
        assert ok is True
        assert err is None

    def test_unsupported_event_is_rejected_with_clear_error(self):
        db = FakeDBManager(unsupported_events=["cache-misses"])
        req = _start_request(additional_args=_perf_args(["cycles", "cache-misses"]))
        ok, err = validate_pmu_events(_bulk(req), db)
        assert ok is False
        assert "svc-a" in err
        assert "cache-misses" in err

    def test_perf_disabled_skips_pmu_validation(self):
        db = FakeDBManager(unsupported_events=["cache-misses"])
        req = _start_request(additional_args=_perf_args(["cache-misses"], mode="disabled"))
        ok, err = validate_pmu_events(_bulk(req), db)
        assert ok is True and err is None

    def test_stop_requests_are_not_pmu_validated(self):
        db = FakeDBManager(unsupported_events=["cache-misses"])
        req = ProfilingRequest(
            service_name="svc-a",
            request_type="stop",
            target_scope="host",
            stop_level="host",
            target_hosts={"host-a": None},
            additional_args=_perf_args(["cache-misses"]),
        )
        ok, err = validate_pmu_events(_bulk(req), db)
        assert ok is True and err is None

    def test_workload_scope_without_target_hosts_does_not_crash(self):
        # AT-S9 for non-host scopes: target_hosts is None; events are validated
        # against the whole service instead of blowing up on None.keys().
        db = FakeDBManager(unsupported_events=[])
        req = _start_request(
            target_scope="service",
            target_hosts=None,
            target_entities=[{"service_name": "svc-a"}],
            additional_args=_perf_args(["cycles"]),
        )
        ok, err = validate_pmu_events(_bulk(req), db)
        assert ok is True and err is None
