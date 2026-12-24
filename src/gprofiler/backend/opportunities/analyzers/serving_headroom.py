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
"""The serving headroom analyzers: four kinds of bottleneck that decide how hot a serving cluster can run.

    G1  Can run hotter            the response does not wait on this cluster's CPU
    G2  Latency first             the response waits on this cluster's own work
    G3  Downstream calls          many small or serial calls into another service
    G4  ML scoring and retrieval  seen only through callers; memory holds the hosts

The findings come from an analyzer: a skill run by an agent, or the rules as code in
``serving_headroom_findings.py``. This module recomputes, from the evidence file alone, the parts of
a finding that are arithmetic: which group the evidence puts a cluster in, the dollar size, and the
limits a size or a timing has to respect. A finding that disagrees with the recomputed value fails
the check. Thresholds come from ``serving_headroom_rules.json``.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Tuple

from backend.opportunities import contract
from backend.opportunities.analyzers.base import Analyzer, Check, RuleIndex

FAMILY = "serving-headroom"
_INDEX_PATH = os.path.join(os.path.dirname(__file__), "serving_headroom_rules.json")


def load_index(path: str = _INDEX_PATH) -> RuleIndex:
    with open(path, "r") as f:
        return RuleIndex(json.load(f))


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
    shares = [v for v in (cluster.get("path_share_pct") or {}).values() if contract.is_number(v)]
    if not shares:
        return None
    outside_wait = lowest_share(cluster.get("outside_wait_pct"))
    on_path = max(shares) >= index.threshold("G1.1", "max_path_share_pct")
    waits_outside = outside_wait is not None and outside_wait >= index.threshold("G1.2", "min_outside_wait_pct")
    return "G2" if on_path and not waits_outside else "G1"


def freed_share(utilization: Dict[str, Any], index: RuleIndex) -> Optional[float]:
    """Share of hosts freed by running until average CPU or p95 CPU reaches its target, whichever is first."""
    avg, p95 = utilization.get("cpu_avg_pct"), utilization.get("cpu_p95_pct")
    if not contract.is_number(avg) or not contract.is_number(p95):
        return None
    return 1 - max(
        avg / index.threshold("G1.6", "target_cpu_avg_pct"), p95 / index.threshold("G1.6", "target_cpu_p95_pct")
    )


def headroom_usd(utilization: Dict[str, Any], index: RuleIndex) -> Optional[float]:
    share, cost = freed_share(utilization, index), utilization.get("usd_per_year")
    if share is None or not contract.is_number(cost):
        return None
    return cost * share


def hosts_hold_shard(cluster: Dict[str, Any]) -> bool:
    """Each host keeps a shard of an index, a cache or a data store, so removing a host removes data."""
    return (cluster.get("utilization") or {}).get("holds_shard") is True or cluster.get("holds_shard") is True


def _profile_env(cluster: Optional[Dict[str, Any]]) -> Optional[str]:
    return ((cluster or {}).get("profile") or {}).get("env")


def network_optimized(instance_types: Any) -> bool:
    """Families whose name ends in ``n`` before the dot, such as c7gn or m6in."""
    return any(str(t).split(".", 1)[0].endswith("n") for t in (instance_types or []))


def call_saving_ms(call: Dict[str, Any]) -> Optional[float]:
    """The most a call group could shed by merging its rounds."""
    if contract.is_number(call.get("group_ms")) and contract.is_number(call.get("longest_round_ms")):
        return call["group_ms"] - call["longest_round_ms"]
    if contract.is_number(call.get("rounds")) and contract.is_number(call.get("client_ms")):
        return (call["rounds"] - 1) * call["client_ms"]
    return None


class ServingAnalyzer(Analyzer):
    allowed_when: Tuple[Optional[str], ...] = (None,)
    allowed_kinds: Tuple[str, ...] = contract.SIZE_KINDS

    def expected_ids(self, finding: Dict[str, Any]) -> List[str]:
        raise NotImplementedError

    def check_group(self, finding: Dict[str, Any], bundle: Dict[str, Any], check: Check) -> None:
        raise NotImplementedError

    def check(self, finding: Dict[str, Any], bundle: Dict[str, Any]) -> Check:
        check = Check([], {})
        self._check_common(finding, bundle, check)
        if not check.problems:
            self.check_group(finding, bundle, check)
        return check

    def _check_common(self, finding: Dict[str, Any], bundle: Dict[str, Any], check: Check) -> None:
        problems = check.problems
        clusters, calls = bundle.get("clusters") or {}, bundle.get("calls") or []
        in_calls = {c.get("caller") for c in calls} | {c.get("callee") for c in calls}
        unknown = [c for c in finding["clusters"] if c not in clusters and c not in in_calls]
        if unknown:
            problems.append(f"clusters not in the evidence file: {', '.join(unknown)}")
            return
        if finding["id"] not in self.expected_ids(finding):
            problems.append(f"id: expected {' or '.join(self.expected_ids(finding))}")

        acting = clusters.get(contract.acting_cluster(finding)) or {}
        expected_owner = acting.get("owner") or contract.acting_cluster(finding)
        if finding["owner"] != expected_owner:
            problems.append(f"owner: the evidence file says {expected_owner}")

        unknown_rules = [r for r in finding["rules"] if r not in self.index.rules]
        if unknown_rules:
            problems.append(f"rules not in the rule index: {', '.join(unknown_rules)}")
        elif not any(self.index.group_of(r) == self.group for r in finding["rules"]):
            problems.append(f"rules: none of them belongs to {self.group}")

        category = finding.get("category")
        if category is not None and category not in self.index.cost_categories:
            known = ", ".join(sorted(self.index.cost_categories))
            problems.append(f"category: {category} is not a cost category in the rule index ({known})")

        if finding.get("when") not in self.allowed_when:
            allowed = ", ".join(str(w) if w else "null" for w in self.allowed_when)
            problems.append(f"when: {self.group} allows {allowed}")
        size = finding["size"]
        if size["kind"] not in self.allowed_kinds:
            problems.append(f"size.kind: {self.group} allows {', '.join(self.allowed_kinds)}")

        utilization = acting.get("utilization") or {}
        cost = utilization.get("usd_per_year")
        # Every dollar size is a share of the cluster's cost, so a reader with their own prices can
        # reprice it from the cost, the host count and the instance types.
        check.recomputed["cluster_usd_per_year"] = cost
        check.recomputed["hosts"] = utilization.get("hosts")
        check.recomputed["instance_types"] = [str(t)[:50] for t in (utilization.get("instance_types") or [])][:20]
        if size["kind"] in contract.DOLLAR_KINDS:
            if not contract.is_number(cost):
                problems.append("size: dollars need the cluster's cost, and the evidence file has none")
            elif size["kind"] == contract.UPPER_BOUND and size["usd_per_year"] > cost + self.index.usd_tolerance:
                problems.append(f"size: an upper bound of ${size['usd_per_year']:,} is more than the cluster costs")

        # A profile from canary, staging or dev stands in for prod, and the finding has to say so.
        envs = {_profile_env(clusters.get(c)) for c in finding["clusters"]}
        stand_in_envs = sorted(env for env in envs if env and env != "prod")
        profile_evidence = [e for e in finding["evidence"] if e["kind"] == "profile"]
        check.recomputed["stand_in_profile"] = bool(stand_in_envs and profile_evidence)
        if stand_in_envs and any(not e.get("env") for e in profile_evidence):
            problems.append(f"evidence: the profile is from {', '.join(stand_in_envs)}; each profile entry must say so")

    def _check_headroom(self, finding: Dict[str, Any], utilization: Dict[str, Any], check: Check) -> Optional[float]:
        """Compare a dollar size with the headroom formula. Returns the freed share when it can be computed."""
        share = freed_share(utilization, self.index)
        if share is None:
            check.problems.append(
                "size: the headroom formula needs average and p95 CPU, and the evidence file has none"
            )
            return None
        expected = utilization["usd_per_year"] * share
        check.recomputed["freed_share"] = round(share, 6)
        check.recomputed["usd_per_year"] = int(round(expected))
        reported = finding["size"]["usd_per_year"]
        if abs(reported - expected) > self.index.usd_tolerance:
            check.problems.append(
                f"size: reported ${reported:,} a year, the evidence gives ${int(round(expected)):,} "
                f"(freed share {share:.1%} of ${utilization['usd_per_year']:,})"
            )
        return share

    def measure(
        self, finding: Dict[str, Any], before: Dict[str, Any], after: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Hosts freed and cost removed on the acting cluster, between two evidence files."""
        name = contract.acting_cluster(finding)
        old = ((before.get("clusters") or {}).get(name) or {}).get("utilization") or {}
        new = ((after.get("clusters") or {}).get(name) or {}).get("utilization") or {}
        if not contract.is_number(old.get("usd_per_year")) or not contract.is_number(new.get("usd_per_year")):
            return None
        outcome: Dict[str, Any] = {
            "realized_usd_per_year": int(round(old["usd_per_year"] - new["usd_per_year"])),
            "basis": f"cost of {name} a year, before the ticket and after the fix",
        }
        if contract.is_number(old.get("hosts")) and contract.is_number(new.get("hosts")):
            outcome["hosts_freed"] = old["hosts"] - new["hosts"]
        return outcome


class CanRunHotter(ServingAnalyzer):
    group = "G1"
    allowed_when = ("now", "after_check", "after_code_fix")
    allowed_kinds = (contract.COUNTED, contract.UPPER_BOUND, contract.NOT_SIZED)

    def expected_ids(self, finding: Dict[str, Any]) -> List[str]:
        return [f"g1-{contract.acting_cluster(finding)}"]

    def check_group(self, finding: Dict[str, Any], bundle: Dict[str, Any], check: Check) -> None:
        problems = check.problems
        name = contract.acting_cluster(finding)
        cluster = bundle["clusters"].get(name)
        if cluster is None:
            problems.append(f"{name} has no entry in the evidence file")
            return
        group = classify(cluster, self.index)
        check.recomputed["group"] = group
        # A tier seen only through its callers can be handed over when its hosts hold no shard.
        holds_shard = hosts_hold_shard(cluster)
        handed_over = "G4.3" in finding["rules"] and group == "G4" and not holds_shard
        if group != "G1" and not handed_over:
            problems.append(f"group: the evidence puts {name} in {group or 'no group'}, not G1")

        utilization = cluster.get("utilization") or {}
        for field, rule_threshold in (("mem_p95_pct", "max_mem_p95_pct"), ("disk_p95_pct", "max_disk_p95_pct")):
            limit = self.index.threshold("G1.4", rule_threshold)
            if contract.is_number(utilization.get(field)) and utilization[field] >= limit:
                problems.append(f"{field} is {utilization[field]}, at or over {limit}: removing hosts does not work")

        size = finding["size"]
        if size["kind"] in (contract.COUNTED, contract.UPPER_BOUND):
            share = self._check_headroom(finding, utilization, check)
            if share is not None and share <= 0:
                problems.append(f"size: {name} already runs over target, so it is short of hosts, not G1")
            if holds_shard and size["kind"] == contract.COUNTED:
                problems.append("size: hosts that hold a shard can go only as replicas; the size must be upper_bound")

        needs_check = [
            reason
            for reason, applies in (
                ("each host holds a shard", holds_shard),
                ("it is seen only through its callers", cluster.get("traced") == "client_spans_only"),
                (
                    "the network may be the limit",
                    cluster.get("tier_role") == "fan_out_root" and network_optimized(utilization.get("instance_types")),
                ),
            )
            if applies
        ]
        if finding.get("when") == "now" and needs_check:
            problems.append(f"when: cannot be now, {' and '.join(needs_check)}")


class LatencyFirst(ServingAnalyzer):
    group = "G2"
    allowed_when = ("after_latency_fix", "after_check")
    allowed_kinds = (contract.COUNTED, contract.NOT_SIZED)

    def expected_ids(self, finding: Dict[str, Any]) -> List[str]:
        return [f"g2-{contract.acting_cluster(finding)}"]

    def check_group(self, finding: Dict[str, Any], bundle: Dict[str, Any], check: Check) -> None:
        problems = check.problems
        name = contract.acting_cluster(finding)
        cluster = bundle["clusters"].get(name)
        if cluster is None:
            problems.append(f"{name} has no entry in the evidence file")
            return
        group = classify(cluster, self.index)
        check.recomputed["group"] = group
        if group != "G2":
            problems.append(f"group: the evidence puts {name} in {group or 'no group'}, not G2")
        if "G2.2" in finding["rules"]:
            self._check_cost_category(finding, name, cluster, check)
        # Only a scale-down ask may come before the latency fixes.
        if finding.get("when") == "after_check" and "G2.5" not in finding["rules"]:
            problems.append("when: after_check is for a scale-down threshold ask only")
        if finding["size"]["kind"] == contract.COUNTED:
            share = self._check_headroom(finding, cluster.get("utilization") or {}, check)
            if share is not None and share <= 0:
                problems.append(f"size: {name} runs over target, so nothing can be counted until the fixes land")

    def _check_cost_category(self, finding: Dict[str, Any], name: str, cluster: Dict[str, Any], check: Check) -> None:
        """G2.2 says which cost category the CPU goes to, and the profile in the evidence has to show it."""
        category = finding.get("category")
        if category is None:
            check.problems.append("category: a finding from G2.2 names the cost category it is about")
            return
        share = ((cluster.get("profile") or {}).get("cpu_by_category_pct") or {}).get(category)
        floor = self.index.threshold("G2.2", "min_category_cpu_pct")
        if not contract.is_number(share):
            check.problems.append(f"G2.2: the profile of {name} in the evidence has no CPU share for {category}")
            return
        check.recomputed["category_cpu_pct"] = share
        if share < floor:
            check.problems.append(f"G2.2: {category} is {share}% of the CPU of {name}, under {floor}%")


class DownstreamCalls(ServingAnalyzer):
    group = "G3"
    allowed_kinds = (contract.TIME, contract.UPPER_BOUND, contract.NOT_SIZED)

    def expected_ids(self, finding: Dict[str, Any]) -> List[str]:
        clusters = finding["clusters"]
        return [f"g3-{clusters[0]}-{clusters[1]}"] if len(clusters) > 1 else [f"g3-{clusters[0]}-callee"]

    def check_group(self, finding: Dict[str, Any], bundle: Dict[str, Any], check: Check) -> None:
        problems, rules, clusters = check.problems, finding["rules"], finding["clusters"]
        calls = bundle.get("calls") or []
        if len(clusters) > 1:
            entries = [c for c in calls if c.get("caller") == clusters[0] and c.get("callee") == clusters[1]]
            pattern = [c for c in entries if not c.get("storage_read")]
            if not entries:
                problems.append(f"calls: the evidence has no calls from {clusters[0]} to {clusters[1]}")
                return
        else:
            # A service in the middle: a callee on the request path, and the caller of its own storage reads.
            entries = [c for c in calls if c.get("caller") == clusters[0] and c.get("storage_read")]
            pattern = []

        def any_entry(candidates: List[Dict[str, Any]], field: str, at_least: float) -> bool:
            return any(contract.is_number(c.get(field)) and c[field] >= at_least for c in candidates)

        if "G3.1" in rules and not any(
            contract.is_number(c.get("rounds"))
            and c["rounds"] >= self.index.threshold("G3.1", "min_serial_rounds")
            and contract.is_number(c.get("path_share_pct"))
            and c["path_share_pct"] >= self.index.threshold("G3.1", "min_path_share_pct")
            for c in pattern
        ):
            problems.append("G3.1: no call between the two has enough serial rounds and enough of the path")
        if "G3.2" in rules and not any_entry(
            pattern, "parallel_per_round", self.index.threshold("G3.2", "min_calls_per_request")
        ):
            problems.append("G3.2: no call between the two has that many calls side by side")
        storage = [c for c in calls if c.get("caller") == clusters[0] and c.get("storage_read")]
        if "G3.3" in rules and not any_entry(storage, "rounds", self.index.threshold("G3.3", "min_serial_rounds")):
            problems.append(f"G3.3: the evidence has no serial storage rounds inside {clusters[0]}")

        size = finding["size"]
        if size["kind"] == contract.TIME:
            if finding["confidence"] == "measured":
                problems.append("confidence: time a fix would save is inferred, not measured")
            savings = [s for s in (call_saving_ms(c) for c in (pattern or entries)) if s is not None]
            check.recomputed["max_ms_off_path"] = round(sum(savings), 3) if savings else None
            if not savings:
                problems.append("size: the evidence has no round timings to size the saving from")
            elif size["ms_off_path"] > sum(savings) + self.index.ms_tolerance:
                problems.append(
                    f"size: {size['ms_off_path']} ms off the request, and merging every round saves "
                    f"{sum(savings):.1f} ms at most"
                )

    def measure(
        self, finding: Dict[str, Any], before: Dict[str, Any], after: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Time the call group takes, before and after, for a finding sized in milliseconds."""
        if finding["size"]["kind"] != contract.TIME:
            return None
        clusters = finding["clusters"]

        def group_ms(bundle: Dict[str, Any]) -> Optional[float]:
            values = [
                c["group_ms"]
                for c in bundle.get("calls") or []
                if c.get("caller") == clusters[0]
                and (c.get("callee") == clusters[1] if len(clusters) > 1 else c.get("storage_read"))
                and contract.is_number(c.get("group_ms"))
            ]
            return sum(values) if values else None

        old, new = group_ms(before), group_ms(after)
        if old is None or new is None:
            return None
        return {
            "realized_ms_off_path": round(old - new, 3),
            "basis": "time from the first call of the group to the end of its last, before the ticket and after the fix",
        }


class MlScoringAndRetrieval(ServingAnalyzer):
    group = "G4"
    allowed_kinds = (contract.NOT_COUNTED, contract.NOT_SIZED)

    def expected_ids(self, finding: Dict[str, Any]) -> List[str]:
        name = contract.acting_cluster(finding)
        return [f"g4-{name}-tracing", f"g4-{name}-memory"]

    def check_group(self, finding: Dict[str, Any], bundle: Dict[str, Any], check: Check) -> None:
        problems = check.problems
        name = contract.acting_cluster(finding)
        cluster = bundle["clusters"].get(name)
        if cluster is None:
            problems.append(f"{name} has no entry in the evidence file")
            return
        group = classify(cluster, self.index)
        check.recomputed["group"] = group
        if group != "G4":
            problems.append(f"group: the evidence puts {name} in {group or 'no group'}, not G4")
        if not finding["id"].endswith("-memory"):
            return

        # Memory holds the hosts only when each host keeps a shard and CPU alone would have room.
        utilization = cluster.get("utilization") or {}
        if not hosts_hold_shard(cluster):
            problems.append(f"{name} holds no shard, so memory does not hold its hosts; it belongs to G1")
        expected = headroom_usd(utilization, self.index)
        if expected is not None and expected <= 0:
            problems.append(f"{name} has no room on CPU either, so there is nothing for memory to hold back")
        size = finding["size"]
        if size["kind"] != contract.NOT_COUNTED:
            return
        cost = utilization.get("usd_per_year")
        if contract.is_number(cost) and abs(size["usd_per_year"] - cost) > self.index.usd_tolerance:
            problems.append(f"size: the figure is the cluster's cost a year, ${cost:,}, and is never counted")
        by_cpu = size.get("by_cpu_alone_usd_per_year")
        if by_cpu is not None:
            if expected is None:
                problems.append("size: the by-CPU figure needs average and p95 CPU, and the evidence file has none")
            elif abs(by_cpu - expected) > self.index.usd_tolerance:
                problems.append(f"size: by CPU alone is ${by_cpu:,}, the evidence gives ${int(round(expected)):,}")
            else:
                check.recomputed["by_cpu_alone_usd_per_year"] = int(round(expected))

    def measure(
        self, finding: Dict[str, Any], before: Dict[str, Any], after: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        return None  # nothing was counted, so there is no prediction to compare with


def totals(findings: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    """Group totals, from counted sizes only. Upper bounds and G4 figures are never added to them."""
    out: Dict[str, Dict[str, int]] = {
        "G1": {"now": 0, "after_check": 0, "after_code_fix": 0},
        "G2": {"after_latency_fix": 0},
        "not_counted": {"G4_fleet_cost": 0, "G4_by_cpu_alone": 0},
    }
    for finding in findings:
        group, size = finding.get("group"), finding.get("size") or {}
        usd = size.get("usd_per_year")
        if not contract.is_number(usd):
            continue
        if group == "G1" and size.get("kind") == contract.COUNTED and finding.get("when") in out["G1"]:
            out["G1"][finding["when"]] += int(usd)
        elif group == "G2" and size.get("kind") == contract.COUNTED:
            out["G2"]["after_latency_fix"] += int(usd)
        elif group == "G4" and size.get("kind") == contract.NOT_COUNTED:
            out["not_counted"]["G4_fleet_cost"] += int(usd)
            if contract.is_number(size.get("by_cpu_alone_usd_per_year")):
                out["not_counted"]["G4_by_cpu_alone"] += int(size["by_cpu_alone_usd_per_year"])
    return out


def analyzers(index: Optional[RuleIndex] = None) -> Dict[str, Analyzer]:
    index = index or load_index()
    group_analyzers = (CanRunHotter(index), LatencyFirst(index), DownstreamCalls(index), MlScoringAndRetrieval(index))
    return {a.group: a for a in group_analyzers}
