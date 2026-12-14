"""Read DCGM series from Statsboard for the GPU worklist.

The worklist query is Brian's: ``avg:1h-avg:k8s.<metric>{cluster=*,pod=*}``
over the last 6 hours. Callers turn the hourly points into a per-pod mean.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, Optional

import requests

from backend.utils.gpu_worklist import (
    GPU_UTIL_METRIC,
    RECENT_START,
    WORKLIST_METRICS,
    metric_target,
    recent_metric_target,
)

STATSBOARD_BASE_URL = os.getenv("STATSBOARD_BASE_URL", "https://statsboard.pinadmin.com").rstrip("/")
STATSBOARD_TIMEOUT_SECONDS = float(os.getenv("STATSBOARD_TIMEOUT_SECONDS", "90"))
WORKLIST_CACHE_SECONDS = float(os.getenv("GPU_WORKLIST_CACHE_SECONDS", "300"))

_cache_lock = threading.Lock()
_cache: Dict[str, Any] = {"at": 0.0, "payload": None}


class StatsboardError(RuntimeError):
    """Statsboard did not return a usable payload."""


def fetch_query(targets: list, start: str, end: Optional[str] = None) -> Dict[str, Any]:
    """GET ``/api/v2/query``. ``start`` is a Statsboard window (``-6h``) or unix time."""
    params = [("target", target) for target in targets]
    params.append(("start", start))
    if end is not None:
        params.append(("end", end))
    # v1 returns a list of series. v2 requires an alias parameter and is not
    # what this query uses.
    url = f"{STATSBOARD_BASE_URL}/api/v1/query"
    try:
        response = requests.get(url, params=params, timeout=STATSBOARD_TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        raise StatsboardError(f"Statsboard request failed: {exc}") from exc
    if not response.ok:
        body = (response.text or "")[:300]
        raise StatsboardError(f"Statsboard returned {response.status_code}: {body}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise StatsboardError("Statsboard returned a body that is not JSON") from exc
    if isinstance(payload, list):
        return {"data": payload}
    if not isinstance(payload, dict):
        raise StatsboardError("Statsboard returned a JSON value that is not an object or a list")
    return payload


def fetch_worklist_metrics(refresh: bool = False) -> Dict[str, Any]:
    """The 6h DCGM means, plus which pods reported gpu_util in the last 15 minutes.

    Cached together so a refresh cannot pair a new 6h window with a stale
    liveness set. The host tag is not part of either query.
    """
    now = time.monotonic()
    if not refresh:
        with _cache_lock:
            cached = _cache.get("payload")
            if cached is not None and now - float(_cache.get("at") or 0) < WORKLIST_CACHE_SECONDS:
                return cached
    series = fetch_query([metric_target(metric) for metric in WORKLIST_METRICS], start="-6h")
    recent = fetch_query([recent_metric_target(GPU_UTIL_METRIC)], start=RECENT_START)
    payload = {"series": series, "recent": recent}
    with _cache_lock:
        _cache["at"] = time.monotonic()
        _cache["payload"] = payload
    return payload


def fetch_pod_metric(metric: str, cluster: str, pod: str, start: str) -> Dict[str, Any]:
    """One pod's hourly series from ``start`` (unix seconds, as a string) until now."""
    return fetch_query([metric_target(metric, cluster=cluster, pod=pod)], start=start)


def clear_worklist_cache() -> None:
    with _cache_lock:
        _cache["at"] = 0.0
        _cache["payload"] = None
