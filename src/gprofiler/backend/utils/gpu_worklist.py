"""Rank PinCompute GPU pods for an nsys attach, from Statsboard DCGM.

Brian's cut, applied to the mean of the hourly averages over a rolling 6h,
grouped by cluster and pod:

* ``k8s.dcgm_fi_dev_gpu_util`` is 0–100
* ``k8s.dcgm_fi_prof_sm_active`` and ``k8s.dcgm_fi_prof_dram_active`` are 0–1
* drop ``sm_active`` < 0.02 (attribution glitches)
* keep ``gpu_util`` >= 80 and ``sm_active`` < 0.4
* within that, ``dram_active`` < 0.3 is the nsys list; ``>= 0.3`` is memory-bound
* drop a pod with no gpu_util sample in the last 15 minutes
* collapse replicas of one workload to one row, ranked by the util − SM gap

The memory-bound pods are still under 0.4 SM activity. They stay in the list
with a reason, and they are not an nsys start.

The DCGM host tag is not where nsys runs. Pods move inside the 6h window, so
the host is the newest heartbeat that still lists the pod, read when the row
is picked.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

GPU_UTIL_METRIC = "k8s.dcgm_fi_dev_gpu_util"
SM_ACTIVE_METRIC = "k8s.dcgm_fi_prof_sm_active"
DRAM_ACTIVE_METRIC = "k8s.dcgm_fi_prof_dram_active"
WORKLIST_METRICS = (GPU_UTIL_METRIC, SM_ACTIVE_METRIC, DRAM_ACTIVE_METRIC)

GPU_UTIL_MIN = 80.0
SM_ACTIVE_MAX = 0.4
SM_ACTIVE_GLITCH = 0.02
DRAM_LOW_MAX = 0.3
WINDOW_HOURS = 6
# A pod quiet for this long has moved or gone idle. The 6h mean would still
# include it, and the host tag on those hours can name the machine it left.
RECENT_MINUTES = 15
RECENT_START = "-15m"
NCU_BLOCK_REASON = "memory-bound: use Nsight Compute"
# Follow-up chart stays short even when the profile is old.
FOLLOWUP_MAX_AGE = timedelta(days=7)
# A start request is stamped before the flamegraph file. Allow the request
# to land up to this long before the file, and a little after for clock skew.
SNAPSHOT_LOOKBACK = timedelta(hours=6)
SNAPSHOT_SKEW = timedelta(minutes=10)

_TAG_RE = re.compile(r"\{([^}]*)\}")
_SAFE_TAG = re.compile(r"^[A-Za-z0-9_.:-]+$")

PodKey = Tuple[str, str]


def metric_target(metric: str, cluster: str = "*", pod: str = "*") -> str:
    """Statsboard target: hourly average, one series per cluster and pod.

    The host tag is left off on purpose. It is not a stable place to start nsys.
    """
    return f"avg:1h-avg:{metric}{{{_tag('cluster', cluster)},{_tag('pod', pod)}}}"


def recent_metric_target(metric: str = GPU_UTIL_METRIC) -> str:
    """One-minute averages. A pod with no point in this window is not started."""
    return f"avg:1m-avg:{metric}{{cluster=*,pod=*}}"


def _tag(key: str, value: str) -> str:
    if value == "*" or _SAFE_TAG.match(value):
        return f"{key}={value}"
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"{key}='{escaped}'"


def _mean(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return sum(values) / len(values)


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _tags_of(series: Mapping[str, Any]) -> Dict[str, str]:
    raw = series.get("tags")
    tags: Dict[str, str] = {}
    if isinstance(raw, dict):
        tags = {str(key): str(val) for key, val in raw.items() if val is not None}
    if tags.get("cluster") and tags.get("pod"):
        return tags
    target = str(series.get("target") or "")
    match = _TAG_RE.search(target)
    if not match:
        return tags
    for part in match.group(1).split(","):
        if "=" not in part:
            continue
        key, val = part.split("=", 1)
        tags.setdefault(key.strip(), val.strip().strip("'\""))
    return tags


def _metric_of(series: Mapping[str, Any]) -> Optional[str]:
    target = str(series.get("target") or series.get("metric") or "")
    for metric in WORKLIST_METRICS:
        if metric in target:
            return metric
    metric = series.get("metric")
    if metric in WORKLIST_METRICS:
        return str(metric)
    return None


def _hourly_values(datapoints: Any) -> Dict[int, List[float]]:
    buckets: Dict[int, List[float]] = {}
    if not isinstance(datapoints, list):
        return buckets
    for point in datapoints:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            continue
        try:
            ts = int(float(point[0]))
        except (TypeError, ValueError):
            continue
        value = _as_float(point[1])
        if value is None:
            continue
        buckets.setdefault(ts, []).append(value)
    return buckets


def _series_list(payload: Any) -> List[Any]:
    """Statsboard v1 returns a list. A ``{"data": [...]}`` body is accepted too."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, Mapping):
        data = payload.get("data")
        if isinstance(data, list):
            return data
    return []


def pod_metric_means(payload: Any) -> Dict[PodKey, Dict[str, float]]:
    """Mean of the hourly points for each metric, per (cluster, pod).

    Several series can share a pod (one per GPU or host). Each hour is the
    average of those series, then the pod value is the mean of the hours.
    """
    data = _series_list(payload)

    # (cluster, pod, metric) -> timestamp -> values
    grouped: Dict[Tuple[str, str, str], Dict[int, List[float]]] = {}
    for series in data:
        if not isinstance(series, Mapping):
            continue
        metric = _metric_of(series)
        tags = _tags_of(series)
        cluster = tags.get("cluster")
        pod = tags.get("pod")
        if not metric or not cluster or not pod:
            continue
        key = (cluster, pod, metric)
        buckets = grouped.setdefault(key, {})
        for ts, values in _hourly_values(series.get("datapoints")).items():
            buckets.setdefault(ts, []).extend(values)

    means: Dict[PodKey, Dict[str, float]] = {}
    hours: Dict[PodKey, Dict[str, int]] = {}
    for (cluster, pod, metric), buckets in grouped.items():
        hourly = [sum(values) / len(values) for _, values in sorted(buckets.items()) if values]
        value = _mean(hourly)
        if value is None:
            continue
        pod_key = (cluster, pod)
        means.setdefault(pod_key, {})[metric] = value
        hours.setdefault(pod_key, {})[metric] = len(hourly)

    for pod_key, metrics in means.items():
        present = [hours[pod_key].get(metric, 0) for metric in WORKLIST_METRICS if metric in metrics]
        if present:
            metrics["hours"] = min(present)
    return means


def recent_pod_keys(payload: Any) -> set:
    """(cluster, pod) pairs that have at least one finite point.

    Several series can share a pod (one per GPU or per host tag). Any one of
    them keeps the pod. The host tag is not returned.
    """
    keys = set()
    for series in _series_list(payload):
        if not isinstance(series, Mapping):
            continue
        tags = _tags_of(series)
        cluster = tags.get("cluster")
        pod = tags.get("pod")
        if not cluster or not pod:
            continue
        if _hourly_values(series.get("datapoints")):
            keys.add((cluster, pod))
    return keys


def drop_stale_pods(
    means: Mapping[PodKey, Dict[str, float]],
    recent: Iterable[PodKey],
) -> Tuple[Dict[PodKey, Dict[str, float]], int]:
    """Keep pods that reported in the recent window. The count is the rest."""
    fresh = set(recent)
    kept: Dict[PodKey, Dict[str, float]] = {}
    stale = 0
    for key, metrics in means.items():
        if key in fresh:
            kept[key] = dict(metrics)
        else:
            stale += 1
    return kept, stale


def activity_gap(gpu_util: float, sm_active: float) -> float:
    """util (0–100) minus SM activity (0–1), on one scale. Larger is ranked first."""
    return gpu_util / 100.0 - sm_active


def classify_means(gpu_util: float, sm_active: float, dram_active: float) -> str:
    """Return ``glitch``, ``nsys``, ``ncu``, or ``below_gate``."""
    if sm_active < SM_ACTIVE_GLITCH:
        return "glitch"
    if gpu_util >= GPU_UTIL_MIN and sm_active < SM_ACTIVE_MAX:
        if dram_active < DRAM_LOW_MAX:
            return "nsys"
        return "ncu"
    return "below_gate"


def classify_pods(means: Mapping[PodKey, Mapping[str, float]]) -> Dict[str, List[Dict[str, Any]]]:
    """Split complete pods into the two lists and the drop counts."""
    buckets: Dict[str, List[Dict[str, Any]]] = {
        "nsys": [],
        "ncu": [],
        "glitch": [],
        "below_gate": [],
        "incomplete": [],
    }
    for (cluster, pod), metrics in means.items():
        gpu = metrics.get(GPU_UTIL_METRIC)
        sm = metrics.get(SM_ACTIVE_METRIC)
        dram = metrics.get(DRAM_ACTIVE_METRIC)
        if gpu is None or sm is None or dram is None:
            buckets["incomplete"].append({"cluster": cluster, "pod": pod})
            continue
        kind = classify_means(gpu, sm, dram)
        if kind in ("glitch", "below_gate"):
            buckets[kind].append({"cluster": cluster, "pod": pod})
            continue
        buckets[kind].append(
            {
                "cluster": cluster,
                "pod": pod,
                "gpu_util": gpu,
                "sm_active": sm,
                "dram_active": dram,
                "hours": int(metrics.get("hours") or 0),
                "bucket": kind,
            }
        )
    for kind in ("nsys", "ncu"):
        buckets[kind].sort(key=lambda row: (row["sm_active"], row["cluster"], row["pod"]))
    return buckets


def _session_names(raw: Any) -> List[str]:
    if isinstance(raw, str):
        import json

        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw, list):
        return []
    names = []
    for item in raw:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            names.append(name)
    return names


def worklist_hint(bucket: str, hostname: Optional[str], has_session: bool) -> str:
    if bucket == "ncu":
        return NCU_BLOCK_REASON
    if not hostname:
        return (
            "Low SM activity and low DRAM. This pod is not on a host the console "
            "inventory knows, so it cannot be selected."
        )
    if not has_session:
        return (
            "Low SM activity and low DRAM. This host has no nsys launch. "
            "Start Profiling cannot attach until the workload is wrapped with nsys launch."
        )
    return "Low SM activity and low DRAM. Look at timeline gaps and kernel launches."


def assemble_worklist(
    classified: Mapping[str, Sequence[Mapping[str, Any]]],
    inventory_by_pod: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Any]:
    """Attach console inventory to the ranked pods and write each row's hint."""

    def attach(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        attached: List[Dict[str, Any]] = []
        for row in rows:
            info = inventory_by_pod.get(row["pod"]) or {}
            names = _session_names(info.get("nsys_sessions"))
            hostname = info.get("hostname") or None
            item = {
                "cluster": row["cluster"],
                "pod": row["pod"],
                "gpu_util": row["gpu_util"],
                "sm_active": row["sm_active"],
                "dram_active": row["dram_active"],
                "hours": row.get("hours") or 0,
                "bucket": row["bucket"],
                "workload_name": info.get("workload_name"),
                "namespace": info.get("namespace"),
                "hostname": hostname,
                "service_name": info.get("service_name"),
                "has_session": bool(names),
                "session_names": names,
                "block_reason": NCU_BLOCK_REASON if row["bucket"] == "ncu" else None,
                "hint": worklist_hint(row["bucket"], hostname, bool(names)),
            }
            attached.append(item)
        return attached

    nsys = group_by_workload(attach(classified.get("nsys") or []))
    ncu = group_by_workload(attach(classified.get("ncu") or []))
    return {
        "window_hours": WINDOW_HOURS,
        "recent_minutes": RECENT_MINUTES,
        "gpu_util_min": GPU_UTIL_MIN,
        "sm_active_max": SM_ACTIVE_MAX,
        "sm_active_glitch": SM_ACTIVE_GLITCH,
        "dram_low_max": DRAM_LOW_MAX,
        "nsys": nsys,
        "ncu": ncu,
        "counts": {
            "nsys": len(nsys),
            "nsys_pods": sum(row["replica_count"] for row in nsys),
            "ncu": len(ncu),
            "ncu_pods": sum(row["replica_count"] for row in ncu),
            "glitch": len(classified.get("glitch") or []),
            "below_gate": len(classified.get("below_gate") or []),
            "incomplete": len(classified.get("incomplete") or []),
        },
    }


def _workload_key(row: Mapping[str, Any]) -> Tuple[str, str, str]:
    """Replicas share a workload. A pod with no inventory name stays its own row."""
    workload = str(row.get("workload_name") or "").strip()
    if not workload:
        return (str(row.get("cluster") or ""), str(row.get("namespace") or ""), f"pod:{row.get('pod')}")
    return (str(row.get("cluster") or ""), str(row.get("namespace") or ""), workload)


def group_by_workload(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """One row per workload. The representative is the widest util − SM gap.

    Rank is that same gap, descending, so a busy GPU with idle SMs is first.
    """
    groups: Dict[Tuple[str, str, str], List[Mapping[str, Any]]] = {}
    for row in rows:
        groups.setdefault(_workload_key(row), []).append(row)
    collapsed: List[Dict[str, Any]] = []
    for members in groups.values():
        ordered = sorted(
            members,
            key=lambda row: (
                -activity_gap(float(row["gpu_util"]), float(row["sm_active"])),
                row.get("pod") or "",
            ),
        )
        rep = dict(ordered[0])
        rep["replica_count"] = len(ordered)
        rep["gap"] = activity_gap(float(rep["gpu_util"]), float(rep["sm_active"]))
        collapsed.append(rep)
    collapsed.sort(
        key=lambda row: (
            -float(row["gap"]),
            row.get("cluster") or "",
            row.get("workload_name") or "",
            row.get("pod") or "",
        )
    )
    return collapsed


def current_pod_host(pod: str, inventory_row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Host to start on, from the fresh inventory row. Never a DCGM host tag."""
    info = inventory_row or {}
    names = _session_names(info.get("nsys_sessions"))
    return {
        "pod": pod,
        "hostname": info.get("hostname") or None,
        "service_name": info.get("service_name"),
        "namespace": info.get("namespace"),
        "workload_name": info.get("workload_name"),
        "has_session": bool(names),
        "session_names": names,
    }


def snapshot_from_row(row: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The ``gpu_dcgm`` object stored on a profiling request, or None."""
    raw = row.get("gpu_dcgm")
    if not isinstance(raw, dict):
        args = row.get("additional_args")
        if isinstance(args, str):
            import json

            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = None
        if isinstance(args, dict):
            raw = args.get("gpu_dcgm")
    if not isinstance(raw, dict):
        return None
    cluster = raw.get("cluster")
    pod = raw.get("pod")
    if not cluster or not pod:
        return None
    bucket = raw.get("bucket")
    if bucket not in ("nsys", "ncu"):
        return None
    return {
        "cluster": str(cluster),
        "pod": str(pod),
        "gpu_util": _as_float(raw.get("gpu_util")),
        "sm_active": _as_float(raw.get("sm_active")),
        "dram_active": _as_float(raw.get("dram_active")),
        "bucket": bucket,
        "hint": worklist_hint(bucket, row.get("hostname") or "snapshot", bucket == "nsys"),
    }


def _as_utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def pick_snapshot(rows: Iterable[Mapping[str, Any]], at: Optional[Any]) -> Optional[Dict[str, Any]]:
    """Choose the start request whose ``gpu_dcgm`` snapshot matches a profile time.

    The request is written before the flamegraph file. Keep a request from up
    to six hours before ``at`` through ten minutes after it, and take the latest.
    """
    moment = _as_utc(at)
    candidates = []
    for row in rows:
        snap = snapshot_from_row(row)
        if snap is None:
            continue
        created = _as_utc(row.get("created_at"))
        if moment is not None and created is not None:
            if created < moment - SNAPSHOT_LOOKBACK or created > moment + SNAPSHOT_SKEW:
                continue
        candidates.append((created or datetime.min.replace(tzinfo=timezone.utc), snap, created))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, snap, created = candidates[-1]
    if created is not None:
        snap = dict(snap)
        snap["captured_at"] = created.astimezone(timezone.utc).isoformat()
    return snap


def align_followup(
    gpu_points: Sequence[Sequence[Any]],
    sm_points: Sequence[Sequence[Any]],
) -> List[Dict[str, Any]]:
    """Hourly gpu_util and sm_active on one timeline. Missing side stays null."""
    gpu = {ts: value for ts, value in _pairs(gpu_points)}
    sm = {ts: value for ts, value in _pairs(sm_points)}
    rows = []
    for ts in sorted(set(gpu) | set(sm)):
        rows.append({"t": ts, "gpu_util": gpu.get(ts), "sm_active": sm.get(ts)})
    return rows


def _pairs(points: Sequence[Sequence[Any]]) -> List[Tuple[int, float]]:
    parsed = _hourly_values(points)
    return [(ts, sum(values) / len(values)) for ts, values in sorted(parsed.items())]


def followup_start(profile_at: Optional[Any], now: Optional[datetime] = None) -> Optional[datetime]:
    """Start of the follow-up window: the profile time, but no further back than 7 days."""
    moment = _as_utc(profile_at)
    if moment is None:
        return None
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    earliest = current - FOLLOWUP_MAX_AGE
    if moment < earliest:
        return earliest
    if moment > current:
        return current
    return moment


def read_followup(points: Sequence[Mapping[str, Any]]) -> str:
    """Say what the latest hour did. A fallen gpu_util is the pod going idle."""
    latest = None
    for point in points:
        if point.get("gpu_util") is None or point.get("sm_active") is None:
            continue
        latest = point
    if latest is None:
        return "No DCGM hours since this profile."
    gpu = float(latest["gpu_util"])
    sm = float(latest["sm_active"])
    if gpu < GPU_UTIL_MIN:
        return (
            f"gpu_util is {gpu:.0f}, under {GPU_UTIL_MIN:.0f}. "
            "The pod left the busy-GPU gate. That is the pod going idle, not a fix."
        )
    if sm < SM_ACTIVE_MAX:
        return (
            f"gpu_util is {gpu:.0f} and sm_active is {sm:.2f}. "
            "The GPU is still busy and SM activity is still under 0.4."
        )
    return (
        f"gpu_util is {gpu:.0f} and sm_active is {sm:.2f}. "
        "SM activity is at least 0.4 while the GPU is still busy."
    )
