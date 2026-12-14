#!/usr/bin/env python3
"""Brian's DCGM cut: which pods are an nsys attach, and which are only a label."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_SRC_ROOT = Path(__file__).resolve().parents[3]
_pkg = _SRC_ROOT / "gprofiler"
if str(_pkg) not in sys.path:
    sys.path.insert(0, str(_pkg))

from backend.utils.gpu_worklist import (
    NCU_BLOCK_REASON,
    activity_gap,
    align_followup,
    assemble_worklist,
    classify_means,
    classify_pods,
    current_pod_host,
    drop_stale_pods,
    followup_start,
    metric_target,
    pick_snapshot,
    pod_metric_means,
    read_followup,
    recent_metric_target,
    recent_pod_keys,
)


def _series(metric, cluster, pod, points):
    return {
        "target": metric_target(metric, cluster=cluster, pod=pod),
        "tags": {"cluster": cluster, "pod": pod},
        "datapoints": points,
    }


def _hour(start, metric_values):
    """Six hourly points. metric_values is the constant value for every hour."""
    return [[start + i * 3600, metric_values] for i in range(6)]


def test_target_is_the_hourly_average_brian_named():
    assert metric_target("k8s.dcgm_fi_dev_gpu_util") == (
        "avg:1h-avg:k8s.dcgm_fi_dev_gpu_util{cluster=*,pod=*}"
    )
    assert recent_metric_target() == (
        "avg:1m-avg:k8s.dcgm_fi_dev_gpu_util{cluster=*,pod=*}"
    )


def test_mean_of_hourly_points_and_the_two_buckets():
    start = 1_700_000_000
    util = "k8s.dcgm_fi_dev_gpu_util"
    sm = "k8s.dcgm_fi_prof_sm_active"
    dram = "k8s.dcgm_fi_prof_dram_active"
    payload = {
        "data": [
            # nsys: high util, low SM, low DRAM. Hours 90 and 100 mean to 95.
            _series(util, "c", "decode", [[start, 90], [start + 3600, 100], [start + 7200, None]]),
            _series(sm, "c", "decode", [[start, 0.10], [start + 3600, 0.30]]),
            _series(dram, "c", "decode", [[start, 0.10], [start + 3600, 0.20]]),
            # ncu: same gate, DRAM at 0.3.
            _series(util, "c", "ranker", _hour(start, 86)),
            _series(sm, "c", "ranker", _hour(start, 0.33)),
            _series(dram, "c", "ranker", _hour(start, 0.30)),
            # glitch
            _series(util, "c", "ghost", _hour(start, 99)),
            _series(sm, "c", "ghost", _hour(start, 0.01)),
            _series(dram, "c", "ghost", _hour(start, 0.01)),
            # busy for real: SM activity too high to be on either list
            _series(util, "c", "full", _hour(start, 95)),
            _series(sm, "c", "full", _hour(start, 0.80)),
            _series(dram, "c", "full", _hour(start, 0.10)),
        ]
    }
    means = pod_metric_means(payload)
    assert means[("c", "decode")][util] == 95
    assert means[("c", "decode")][sm] == 0.20
    assert means[("c", "decode")]["hours"] == 2

    classified = classify_pods(means)
    assert [row["pod"] for row in classified["nsys"]] == ["decode"]
    assert [row["pod"] for row in classified["ncu"]] == ["ranker"]
    assert len(classified["glitch"]) == 1
    assert len(classified["below_gate"]) == 1


def test_two_series_for_one_pod_average_within_the_hour():
    start = 1_700_000_000
    metric = "k8s.dcgm_fi_prof_sm_active"
    payload = {
        "data": [
            _series(metric, "c", "pod", [[start, 0.10]]),
            _series(metric, "c", "pod", [[start, 0.30]]),
        ]
    }
    assert pod_metric_means(payload)[("c", "pod")][metric] == 0.20


def test_a_statsboard_v1_list_is_a_payload():
    metric = "k8s.dcgm_fi_prof_sm_active"
    payload = [
        {
            "metric": metric,
            "target": f"avg:1h-avg:{metric}",
            "tags": {"cluster": "c", "pod": "p"},
            "datapoints": [[1, 0.2], [2, 0.4]],
        }
    ]
    assert round(pod_metric_means(payload)[("c", "p")][metric], 2) == 0.3


def test_tags_can_come_from_the_target_string():
    metric = "k8s.dcgm_fi_dev_gpu_util"
    payload = {
        "data": [
            {
                "target": "avg:1h-avg:k8s.dcgm_fi_dev_gpu_util{cluster=gpu-a,pod=qwen-0}",
                "datapoints": [[1, 80]],
            }
        ]
    }
    assert pod_metric_means(payload)[("gpu-a", "qwen-0")][metric] == 80


def test_boundary_values():
    assert classify_means(80, 0.02, 0.29) == "nsys"
    assert classify_means(80, 0.39, 0.30) == "ncu"
    assert classify_means(79.9, 0.2, 0.1) == "below_gate"
    assert classify_means(100, 0.4, 0.1) == "below_gate"
    assert classify_means(100, 0.019, 0.0) == "glitch"


def test_a_pod_quiet_for_the_last_15_minutes_is_dropped_and_the_host_tag_is_not_a_pod():
    util = "k8s.dcgm_fi_dev_gpu_util"
    recent = {
        "data": [
            _series(util, "c", "live", [[1, 90]]),
            {
                "target": metric_target(util, cluster="c", pod="live"),
                "tags": {"cluster": "c", "pod": "live", "host": "old-host"},
                "datapoints": [[2, 10]],
            },
        ]
    }
    assert recent_pod_keys(recent) == {("c", "live")}
    kept, stale = drop_stale_pods(
        {("c", "live"): {util: 90}, ("c", "gone"): {util: 99}},
        recent_pod_keys(recent),
    )
    assert set(kept) == {("c", "live")}
    assert stale == 1


def test_assemble_ranks_by_the_util_sm_gap_and_collapses_replicas():
    classified = {
        "nsys": [
            # Lower SM, smaller gap. The old SM sort would have put this first.
            {"cluster": "c", "pod": "search-1", "gpu_util": 82, "sm_active": 0.05, "dram_active": 0.1, "hours": 6, "bucket": "nsys"},
            {"cluster": "c", "pod": "qwen-aaa", "gpu_util": 80, "sm_active": 0.10, "dram_active": 0.1, "hours": 6, "bucket": "nsys"},
            # Same workload, wider gap, so this pod represents the replicas.
            {"cluster": "c", "pod": "qwen-bbb", "gpu_util": 99, "sm_active": 0.20, "dram_active": 0.1, "hours": 6, "bucket": "nsys"},
        ],
        "ncu": [],
        "glitch": [],
        "below_gate": [],
        "incomplete": [],
    }
    inventory = {
        "search-1": {"hostname": "host-s", "service_name": "svc", "namespace": "ns", "workload_name": "search-quality", "nsys_sessions": []},
        "qwen-aaa": {"hostname": "host-a", "service_name": "svc", "namespace": "ns", "workload_name": "qwen3-vl-decode", "nsys_sessions": []},
        "qwen-bbb": {"hostname": "host-b", "service_name": "svc", "namespace": "ns", "workload_name": "qwen3-vl-decode", "nsys_sessions": [{"name": "gprofiler-cuda"}]},
    }
    body = assemble_worklist(classified, inventory)
    assert [row["pod"] for row in body["nsys"]] == ["qwen-bbb", "search-1"]
    assert body["nsys"][0]["replica_count"] == 2
    assert body["nsys"][0]["workload_name"] == "qwen3-vl-decode"
    assert body["nsys"][0]["gap"] == activity_gap(99, 0.20)
    assert body["counts"]["nsys"] == 2
    assert body["counts"]["nsys_pods"] == 3


def test_assemble_ranks_by_sm_and_writes_the_hint():
    classified = {
        "nsys": [
            {"cluster": "c", "pod": "b", "gpu_util": 90, "sm_active": 0.3, "dram_active": 0.1, "hours": 6, "bucket": "nsys"},
            {"cluster": "c", "pod": "a", "gpu_util": 99, "sm_active": 0.1, "dram_active": 0.1, "hours": 6, "bucket": "nsys"},
        ],
        "ncu": [
            {"cluster": "c", "pod": "m", "gpu_util": 90, "sm_active": 0.2, "dram_active": 0.5, "hours": 6, "bucket": "ncu"},
        ],
        "glitch": [{}],
        "below_gate": [],
        "incomplete": [],
    }
    inventory = {
        "a": {
            "hostname": "host-a",
            "service_name": "svc",
            "namespace": "ns",
            "workload_name": "qwen",
            "nsys_sessions": [{"name": "gprofiler-cuda", "state": "Collection"}],
        },
        "b": {"hostname": "host-b", "service_name": "svc", "namespace": "ns", "workload_name": "search", "nsys_sessions": []},
    }
    body = assemble_worklist(classified, inventory)
    assert [row["pod"] for row in body["nsys"]] == ["a", "b"]
    assert body["nsys"][0]["replica_count"] == 1
    assert body["nsys"][0]["has_session"] is True
    assert body["nsys"][0]["hint"].startswith("Low SM activity and low DRAM. Look at timeline")
    assert "no nsys launch" in body["nsys"][1]["hint"]
    assert body["ncu"][0]["hostname"] is None
    assert body["ncu"][0]["hint"] == NCU_BLOCK_REASON
    assert body["ncu"][0]["block_reason"] == NCU_BLOCK_REASON
    assert body["ncu"][0]["bucket"] == "ncu"
    assert body["counts"]["glitch"] == 1
    assert current_pod_host("missing", None)["hostname"] is None
    assert current_pod_host("a", inventory["a"])["hostname"] == "host-a"


def test_snapshot_picks_the_request_just_before_the_profile():
    at = datetime(2026, 12, 11, 18, 0, tzinfo=timezone.utc)
    rows = [
        {
            "created_at": at - timedelta(hours=7),
            "additional_args": {"gpu_dcgm": {"cluster": "c", "pod": "old", "bucket": "nsys"}},
        },
        {
            "created_at": at - timedelta(minutes=2),
            "hostname": "host-a",
            "additional_args": {
                "gpu_dcgm": {
                    "cluster": "c",
                    "pod": "decode",
                    "bucket": "nsys",
                    "gpu_util": 99.6,
                    "sm_active": 0.2,
                    "dram_active": 0.1,
                }
            },
        },
    ]
    snap = pick_snapshot(rows, at.isoformat())
    assert snap["pod"] == "decode"
    assert snap["gpu_util"] == 99.6
    assert snap["captured_at"].startswith("2026-12-11T17:58")
    assert pick_snapshot([], at) is None


def test_followup_reading_does_not_call_idle_a_fix():
    assert "going idle" in read_followup([{"t": 1, "gpu_util": 10, "sm_active": 0.9}])
    assert "still under 0.4" in read_followup([{"t": 1, "gpu_util": 90, "sm_active": 0.2}])
    assert "at least 0.4" in read_followup([{"t": 1, "gpu_util": 90, "sm_active": 0.5}])
    assert read_followup([{"t": 1, "gpu_util": None, "sm_active": 0.2}]) == "No DCGM hours since this profile."

    aligned = align_followup([[1, 80], [2, None]], [[1, 0.2], [3, 0.4]])
    assert aligned == [
        {"t": 1, "gpu_util": 80.0, "sm_active": 0.2},
        {"t": 3, "gpu_util": None, "sm_active": 0.4},
    ]


def test_followup_window_is_capped_at_seven_days():
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    old = followup_start(now - timedelta(days=30), now=now)
    assert old == now - timedelta(days=7)
    recent = now - timedelta(hours=2)
    assert followup_start(recent, now=now) == recent
