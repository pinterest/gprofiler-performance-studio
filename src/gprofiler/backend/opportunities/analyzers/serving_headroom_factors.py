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
"""What the evidence file says about a cluster, and the factors that decide whether a rule applies to it.

A rule's thresholds pick the candidates: a cluster that runs cold, a profile with CPU in
serialization. That is not yet a finding. Each rule in the index also names its factors, the other
things that have to hold before it applies: disks that keep up with fewer hosts, CPU that is on the
request path, compression that costs more in CPU than it saves in data transfer. Every finding
answers every factor of the rules it cites:

    clear        the evidence shows it holds
    blocks       the evidence shows it does not, so the rule does not apply to this cluster
    not_checked  the evidence does not say, so nothing is concluded until a deep dive fetches it

The answers are read off the evidence file and nothing else. The analyzer that reports a finding and
the recompute check that tests it both get them here, so a factor cannot be waved through: the way
to clear one is to put the evidence that answers it into the evidence file.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, NamedTuple, Optional

from backend.opportunities import contract
from backend.opportunities.analyzers.base import RuleIndex

# --------------------------------------------------------------------------- what the evidence says


def lowest_share(value: Any) -> Optional[float]:
    """A share given as one number, or as a number per surface (then the lowest counts)."""
    if contract.is_number(value):
        return value
    if isinstance(value, dict):
        numbers = [v for v in value.values() if contract.is_number(v)]
        return min(numbers) if numbers else None
    return None


def classify(cluster: Dict[str, Any], index: RuleIndex) -> Optional[str]:
    """The group the evidence puts a cluster in, or None when the traces cannot tell.

    G3 is not a bucket for clusters: it is about caller and callee pairs, whatever group they are in.
    """
    traced = cluster.get("traced")
    if traced == "client_spans_only":
        return "G4"
    if traced != "server_spans":
        return None  # absent from the traces is not the same as off the path
    if not any(contract.is_number(v) for v in (cluster.get("path_share_pct") or {}).values()):
        return None
    outside_wait = lowest_share(cluster.get("outside_wait_pct"))
    waits_outside = outside_wait is not None and outside_wait >= index.threshold("G1.2", "min_outside_wait_pct")
    return "G2" if on_path(cluster, index) and not waits_outside else "G1"


def on_path(cluster: Dict[str, Any], index: RuleIndex) -> bool:
    """The request passes through the cluster: it takes enough of some request path to count (G1.1)."""
    shares = [v for v in (cluster.get("path_share_pct") or {}).values() if contract.is_number(v)]
    return bool(shares) and max(shares) >= index.threshold("G1.1", "max_path_share_pct")


def freed_share(utilization: Dict[str, Any], index: RuleIndex) -> Optional[float]:
    """Share of hosts freed by running until average CPU or p95 CPU reaches its target, whichever is first."""
    avg, p95 = utilization.get("cpu_avg_pct"), utilization.get("cpu_p95_pct")
    if not contract.is_number(avg) or not contract.is_number(p95):
        return None
    return 1 - max(
        avg / index.threshold("G1.6", "target_cpu_avg_pct"), p95 / index.threshold("G1.6", "target_cpu_p95_pct")
    )


def spare_replica_share(cluster: Dict[str, Any]) -> Optional[float]:
    """For hosts that hold a shard: the share of them the evidence says are replicas the data does not need."""
    spare = (cluster.get("utilization") or {}).get("spare_replica_pct")
    if hosts_hold_shard(cluster) and contract.is_number(spare) and spare > 0:
        return min(spare, 100) / 100
    return None


def headroom_usd(utilization: Dict[str, Any], index: RuleIndex) -> Optional[float]:
    share, cost = freed_share(utilization, index), utilization.get("usd_per_year")
    if share is None or not contract.is_number(cost):
        return None
    return cost * share


def shard_fact(cluster: Dict[str, Any]) -> Optional[bool]:
    """Whether each host keeps a shard of an index, a cache or a data store, as far as the evidence says."""
    for value in ((cluster.get("utilization") or {}).get("holds_shard"), cluster.get("holds_shard")):
        if isinstance(value, bool):
            return value
    return None


def hosts_hold_shard(cluster: Dict[str, Any]) -> bool:
    """Each host keeps a shard, so removing a host removes data."""
    return (cluster.get("utilization") or {}).get("holds_shard") is True or cluster.get("holds_shard") is True


def network_optimized(instance_types: Any) -> bool:
    """Families whose name ends in ``n`` before the dot, such as c7gn or m6in."""
    return any(str(t).split(".", 1)[0].endswith("n") for t in (instance_types or []))


def serial_calls(index: RuleIndex, rule_ids: List[str], clusters: List[str], calls: List[Dict[str, Any]]) -> List:
    """The call entries a finding about serial rounds rests on: between its two clusters (G3.1), or
    from its cluster to storage (G3.3)."""

    def at_least(call: Dict[str, Any], field: str, floor: float) -> bool:
        return contract.is_number(call.get(field)) and call[field] >= floor

    found = []
    for call in calls:
        if call.get("caller") != clusters[0]:
            continue
        if (
            "G3.1" in rule_ids
            and len(clusters) > 1
            and call.get("callee") == clusters[1]
            and not call.get("storage_read")
            and at_least(call, "rounds", index.threshold("G3.1", "min_serial_rounds"))
            and at_least(call, "path_share_pct", index.threshold("G3.1", "min_path_share_pct"))
        ):
            found.append(call)
        elif (
            "G3.3" in rule_ids
            and call.get("storage_read")
            and at_least(call, "rounds", index.threshold("G3.3", "min_serial_rounds"))
        ):
            found.append(call)
    return found


# --------------------------------------------------------------------------- factors


class Answer(NamedTuple):
    state: str
    basis: str  # the number or the fact the answer rests on, in words


class Subject(NamedTuple):
    """What a finding is about, as far as its factors go."""

    name: str
    cluster: Dict[str, Any]
    # The share of its hosts a counted size takes out. Load that follows the traffic (disk I/O, the
    # network) rises on the hosts that stay. Zero for an upper bound, which stands as long as one host can go.
    fewer_hosts: float
    category_usd: Optional[float]  # what the CPU of the finding's cost category costs a year
    calls: List[Dict[str, Any]]  # the serial rounds a finding about calls rests on


def _number(value: float) -> str:
    return f"{value:,.1f}".rstrip("0").rstrip(".")


def _cpu_under_target(index: RuleIndex, subject: Subject) -> Answer:
    utilization = subject.cluster.get("utilization") or {}
    share = freed_share(utilization, index)
    if share is None:
        return Answer(contract.NOT_CHECKED, "the evidence has no average and p95 CPU for it")
    avg, p95 = index.threshold("G1.6", "target_cpu_avg_pct"), index.threshold("G1.6", "target_cpu_p95_pct")
    basis = (
        f"CPU at {_number(utilization['cpu_avg_pct'])}% average and {_number(utilization['cpu_p95_pct'])}% p95,"
        f" against targets of {_number(avg)}% and {_number(p95)}%"
    )
    return Answer(contract.CLEAR if share > 0 else contract.BLOCKS, basis)


def _full(field: str, label: str, threshold: str) -> Callable[[RuleIndex, Subject], Answer]:
    """Something that fills up whatever the traffic: memory, disk space. At the limit, no host can go."""

    def answer(index: RuleIndex, subject: Subject) -> Answer:
        value = (subject.cluster.get("utilization") or {}).get(field)
        if not contract.is_number(value):
            return Answer(contract.NOT_CHECKED, f"the evidence has no {label} use for it")
        limit = index.threshold("G1.4", threshold)
        basis = f"{label} at {_number(value)}% p95, limit {_number(limit)}%"
        return Answer(contract.BLOCKS if value >= limit else contract.CLEAR, basis)

    return answer


def _busy(
    field: str, label: str, threshold: str, unless: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None
) -> Callable[[RuleIndex, Subject], Answer]:
    """Something that follows the traffic: disk I/O, the network. With fewer hosts each one carries more of it."""

    def answer(index: RuleIndex, subject: Subject) -> Answer:
        value = (subject.cluster.get("utilization") or {}).get(field)
        if not contract.is_number(value):
            not_needed = unless(subject.cluster) if unless else None
            if not_needed:
                return Answer(contract.CLEAR, not_needed)
            return Answer(contract.NOT_CHECKED, f"the evidence has no {label} use for it")
        limit = index.threshold("G1.4", threshold)
        fewer = subject.fewer_hosts if 0 < subject.fewer_hosts < 1 else 0.0
        after = value / (1 - fewer)
        basis = f"{label} at {_number(value)}% p95"
        if fewer:
            basis += f", {_number(after)}% with {fewer:.0%} fewer hosts"
        return Answer(contract.BLOCKS if after >= limit else contract.CLEAR, f"{basis}, limit {_number(limit)}%")

    return answer


def _network_not_the_limit(cluster: Dict[str, Any]) -> Optional[str]:
    """Without a number, the network is looked at only where it tends to be the limit."""
    types = (cluster.get("utilization") or {}).get("instance_types")
    if cluster.get("tier_role") == "fan_out_root" and network_optimized(types):
        return None
    return "not a fan-out root on network-optimized hosts, so the network is not what holds its hosts"


def _shard(index: RuleIndex, subject: Subject) -> Answer:
    """A host that holds a shard can go only if it is a replica the data does not need."""
    held = shard_fact(subject.cluster)
    if held is None:
        return Answer(contract.NOT_CHECKED, "the evidence does not say whether its hosts hold a shard")
    if not held:
        # A source that worked this out, and did not read it off a config, says how under holds_shard_basis.
        how = (subject.cluster.get("utilization") or {}).get("holds_shard_basis")
        how = f": {' '.join(how.split())[:200]}" if isinstance(how, str) and how.strip() else ""
        return Answer(contract.CLEAR, f"its hosts hold no shard{how}")
    spare = (subject.cluster.get("utilization") or {}).get("spare_replica_pct")
    if not contract.is_number(spare):
        basis = "each host holds a shard, so hosts can go only as replicas, and the evidence does not say how many"
        return Answer(contract.NOT_CHECKED, basis)
    if spare <= 0:
        return Answer(contract.BLOCKS, "each host holds a shard, and the data needs every replica")
    basis = f"each host holds a shard, and {_number(spare)}% of the hosts are replicas the data does not need"
    return Answer(contract.CLEAR, basis)


def _own_work(index: RuleIndex, subject: Subject) -> Answer:
    profile = subject.cluster.get("profile") or {}
    loop, own = profile.get("event_loop_cpu_pct"), profile.get("event_loop_app_cpu_pct")
    if contract.is_number(loop) and loop <= 0:
        return Answer(contract.CLEAR, "its profile shows no event loop for its own work to hold up")
    if not contract.is_number(own):
        if profile.get("status") != "ok":
            return Answer(contract.NOT_CHECKED, "the evidence has no profile of it")
        return Answer(contract.NOT_CHECKED, "its profile does not say how much of the event loop CPU is its own work")
    limit = index.threshold("G1.3", "min_event_loop_app_cpu_pct")
    basis = f"{_number(own)}% of the CPU on its event loops is its own work, limit {_number(limit)}%"
    if own >= limit:
        return Answer(contract.BLOCKS, basis)
    # What the profile source left out of the loop's samples can be the service's own work too.
    left_out = profile.get("event_loop_unresolved_pct")
    if contract.is_number(left_out) and left_out > 0:
        if own + left_out >= limit:
            basis = (
                f"{_number(own)}% of the CPU on its event loops is its own work, and the profile source left"
                f" out another {_number(left_out)}% of it, which can take it over the {_number(limit)}% limit"
            )
            return Answer(contract.NOT_CHECKED, basis)
        basis += f", with the {_number(left_out)}% the profile source left out counted as its own"
    return Answer(contract.CLEAR, basis)


def _callers_latency(index: RuleIndex, subject: Subject) -> Answer:
    held = (subject.cluster.get("load_test") or {}).get("cpu_pct_held")
    if not contract.is_number(held):
        return Answer(contract.NOT_CHECKED, "it is seen only through its callers, and the evidence has no load test")
    target = index.threshold("G1.6", "target_cpu_avg_pct")
    basis = f"a load test held latency up to {_number(held)}% CPU, and the size assumes {_number(target)}%"
    return Answer(contract.CLEAR if held >= target else contract.BLOCKS, basis)


def path_position(index: RuleIndex, cluster: Dict[str, Any]) -> Answer:
    """Whether the response waits on a cluster's CPU, and what in the traces says so.

    Clear: it does, so CPU cut there is part of the latency fix (G2.2). Anything else, and the same
    CPU is a cost saving only (G1.7): the response does not wait on it, or the traces cannot tell.
    """
    group = classify(cluster, index)
    if group is None:
        return Answer(contract.NOT_CHECKED, "the traces do not show where it sits on a request")
    if group == "G4":
        return Answer(contract.NOT_CHECKED, "it is seen only through its callers' spans")
    shares = {s: v for s, v in (cluster.get("path_share_pct") or {}).items() if contract.is_number(v)}
    surface, share = max(shares.items(), key=lambda pair: (pair[1], pair[0]))
    words = f"it takes {_number(share)}% of the {surface} request"
    if group == "G2":
        return Answer(contract.CLEAR, f"{words}, and the response waits on its own work")
    floor = index.threshold("G1.1", "max_path_share_pct")
    if share < floor:
        most = "under 0.1%" if share < 0.05 else f"{_number(share)}%"
        basis = f"its largest share of a request is {most} ({surface}), under {_number(floor)}%"
        return Answer(contract.BLOCKS, f"{basis}: the response does not wait on it")
    outside = lowest_share(cluster.get("outside_wait_pct")) or 0
    basis = f"{words}, and {_number(outside)}% of that is waiting on an outside party, not on its CPU"
    return Answer(contract.BLOCKS, basis)


def _critical_path(index: RuleIndex, subject: Subject) -> Answer:
    return path_position(index, subject.cluster)


def _transfer_cost(index: RuleIndex, subject: Subject) -> Answer:
    """Less compression means more bytes to move and to store. It is worth it only while the CPU it
    takes costs more than sending the same data uncompressed would add."""
    facts = (subject.cluster.get("tradeoffs") or {}).get("compression")
    facts = facts if isinstance(facts, dict) else {}
    gb, ratio, price = facts.get("compressed_gb_per_day"), facts.get("ratio"), facts.get("usd_per_gb")
    if (
        not (contract.is_number(gb) and contract.is_number(ratio) and contract.is_number(price))
        or gb < 0
        or ratio < 1
        or price < 0
    ):
        return Answer(
            contract.NOT_CHECKED,
            "the evidence does not say how much data it compresses, by how much, and what a gigabyte costs to move",
        )
    if subject.category_usd is None:
        return Answer(contract.NOT_CHECKED, "the evidence has no cost for the CPU it spends on compression")
    added = gb * (ratio - 1) * 365 * price
    basis = (
        f"uncompressed, its data would cost ${added:,.0f} a year more to move ({_number(gb)} GB a day at"
        f" {_number(ratio)}x, ${price:g} a GB), against ${subject.category_usd:,.0f} of CPU"
    )
    return Answer(contract.BLOCKS if added >= subject.category_usd else contract.CLEAR, basis)


def _rounds_independent(index: RuleIndex, subject: Subject) -> Answer:
    said = [call.get("rounds_depend") for call in subject.calls]
    if any(flag is True for flag in said):
        return Answer(contract.BLOCKS, "a later round uses what an earlier one returned")
    if said and all(flag is False for flag in said):
        return Answer(contract.CLEAR, "no round uses what an earlier one returned")
    return Answer(contract.NOT_CHECKED, "the evidence does not say whether a later round uses an earlier one's result")


_ANSWERS: Dict[str, Callable[[RuleIndex, Subject], Answer]] = {
    "cpu_under_target": _cpu_under_target,
    "memory": _full("mem_p95_pct", "memory", "max_mem_p95_pct"),
    "disk_space": _full("disk_p95_pct", "disk space", "max_disk_p95_pct"),
    "disk_io": _busy("disk_busy_p95_pct", "disk I/O", "max_disk_busy_p95_pct"),
    "network": _busy("network_p95_pct", "network", "max_network_p95_pct", unless=_network_not_the_limit),
    "shard": _shard,
    "own_work": _own_work,
    "callers_latency": _callers_latency,
    "critical_path": _critical_path,
    "transfer_cost": _transfer_cost,
    "rounds_independent": _rounds_independent,
}


def subject_of(index: RuleIndex, finding: Dict[str, Any], bundle: Dict[str, Any]) -> Subject:
    """Read what a finding is about from its group, its clusters, its cost category and the rules it cites."""
    clusters = finding["clusters"]
    name = clusters[0]
    cluster = (bundle.get("clusters") or {}).get(name) or {}
    utilization = cluster.get("utilization") or {}
    fewer, category_usd = 0.0, None
    category = finding.get("category")
    if category is not None:
        share = ((cluster.get("profile") or {}).get("cpu_by_category_pct") or {}).get(category)
        cost = utilization.get("usd_per_year")
        if contract.is_number(share) and contract.is_number(cost):
            category_usd = cost * share / 100
    elif finding.get("group") in ("G1", "G2") and not hosts_hold_shard(cluster):
        fewer = freed_share(utilization, index) or 0.0
    calls = serial_calls(index, finding["rules"], clusters, bundle.get("calls") or [])
    return Subject(name, cluster, fewer, category_usd, calls)


def answers(index: RuleIndex, finding: Dict[str, Any], bundle: Dict[str, Any]) -> Dict[str, Answer]:
    """The evidence's answer to every factor the finding has to answer, in the order the rule index gives them."""
    subject = subject_of(index, finding, bundle)
    out = {}
    for name in index.factors_of(finding["rules"], finding.get("category")):
        decide = _ANSWERS.get(name)
        # A factor the index names and no code answers stays open: it cannot be cleared by saying so.
        out[name] = decide(index, subject) if decide else Answer(contract.NOT_CHECKED, "no code answers this factor")
    return out


def open_needs(index: RuleIndex, finding: Dict[str, Any]) -> List[str]:
    """What a deep dive has to fetch to answer the factors a finding leaves not checked."""
    needs = [
        (index.factors.get(factor["factor"]) or {}).get("needs") or factor["factor"]
        for factor in finding.get("factors") or []
        if factor.get("state") == contract.NOT_CHECKED
    ]
    return list(dict.fromkeys(needs))
