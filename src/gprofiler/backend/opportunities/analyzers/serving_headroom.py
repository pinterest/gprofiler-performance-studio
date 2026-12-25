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

The CPU a cost category takes gets one finding a category, for any profiled cluster, sized as an
upper bound so that serialization or compression can be added up across services. Where the response
waits on the cluster's own work it is part of the latency fix (rule G2.2). Anywhere else the same CPU
saves cost and no latency, and it is reported as cost only (rule G1.7), away from the latency figures.

The findings come from an analyzer: a skill run by an agent, or the rules as code in
``serving_headroom_findings.py``. This module recomputes, from the evidence file alone, the parts of
a finding that code can decide: which group the evidence puts a cluster in, the answer to every
factor of the rules the finding cites, what those answers add up to, the dollar size, and the limits
a size or a timing has to respect. A finding that disagrees with the recomputed value fails the
check, and so does one that leaves a factor out. Thresholds and factors come from
``serving_headroom_rules.json``; the factors are answered in ``serving_headroom_factors.py``.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Tuple

from backend.opportunities import contract
from backend.opportunities.analyzers import serving_headroom_factors as factors
from backend.opportunities.analyzers.base import Analyzer, Check, RuleIndex
from backend.opportunities.analyzers.serving_headroom_factors import (  # noqa: F401 -- part of this module's surface
    classify,
    freed_share,
    headroom_usd,
    hosts_hold_shard,
    lowest_share,
    network_optimized,
    spare_replica_share,
)

FAMILY = "serving-headroom"
_INDEX_PATH = os.path.join(os.path.dirname(__file__), "serving_headroom_rules.json")


def load_index(path: str = _INDEX_PATH) -> RuleIndex:
    with open(path, "r") as f:
        return RuleIndex(json.load(f))


def _profile_env(cluster: Optional[Dict[str, Any]]) -> Optional[str]:
    return ((cluster or {}).get("profile") or {}).get("env")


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
    category_rule: Optional[str] = None  # the rule a finding of the group rests on when it is about one cost category

    def expected_ids(self, finding: Dict[str, Any]) -> List[str]:
        raise NotImplementedError

    def required_rules(self, finding: Dict[str, Any], bundle: Dict[str, Any]) -> List[str]:
        """The rules a finding of this kind always rests on, so it cannot leave their factors out by not citing them."""
        return []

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

        # A finding that names a cost category is counted under that category across services, so
        # only the rules about cost categories may name one.
        category = finding.get("category")
        if category is not None and self.category_rule is None:
            problems.append(
                f"category: a {self.group} finding is not about a cost category; only G1.7 and G2.2 name one"
            )
        elif category is not None and category not in self.index.cost_categories:
            known = ", ".join(sorted(self.index.cost_categories))
            problems.append(f"category: {category} is not a cost category in the rule index ({known})")

        if not unknown_rules:
            self._check_factors(finding, bundle, check)

        if finding["conclusion"] != contract.APPLIES:
            # Timing is for what can be acted on. A finding that is open, or does not apply, has none.
            if finding.get("when") is not None:
                problems.append(f"when: must be null for a finding that is {finding['conclusion']}")
        elif category is not None:
            if finding.get("when") is not None:
                problems.append("when: must be null; CPU in a cost category has no timing bucket")
        elif finding.get("when") not in self.allowed_when:
            allowed = ", ".join(str(w) if w else "null" for w in self.allowed_when)
            problems.append(f"when: {self.group} allows {allowed}")
        # The size it has, or the size it says it would have once its open factors are clear.
        size = contract.claim(finding)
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

    def _check_factors(self, finding: Dict[str, Any], bundle: Dict[str, Any], check: Check) -> None:
        """Answer every factor of the finding's rules from the evidence, and compare.

        A finding fails when it leaves a factor out, when its answer is not the evidence's, or when
        its conclusion is not what the answers add up to. So a rule cannot be said to apply while
        something that would stop it has not been looked at.
        """
        problems = check.problems
        uncited = [r for r in self.required_rules(finding, bundle) if r not in finding["rules"]]
        if uncited:
            problems.append(f"rules: a finding of this kind rests on {', '.join(uncited)} too, and answers its factors")
            return
        expected = factors.answers(self.index, finding, bundle)
        given = {f["factor"]: f["state"] for f in finding["factors"]}
        skipped = [name for name in expected if name not in given]
        if skipped:
            problems.append(f"factors: not answered: {', '.join(skipped)}")
        unknown = [name for name in given if name not in expected]
        if unknown:
            problems.append(f"factors: not a factor of the rules it cites: {', '.join(unknown)}")
        for name, answer in expected.items():
            if name in given and given[name] != answer.state:
                problems.append(
                    f"factors.{name}: says {given[name]}, the evidence gives {answer.state}: {answer.basis}"
                )
        conclusion = contract.conclusion_of([{"state": answer.state} for answer in expected.values()])
        check.recomputed["factors"] = {name: answer.state for name, answer in expected.items()}
        check.recomputed["conclusion"] = conclusion
        if finding["conclusion"] != conclusion and not (skipped or unknown):
            problems.append(f"conclusion: says {finding['conclusion']}, the factors add up to {conclusion}")

    def _check_cost_category(self, finding: Dict[str, Any], name: str, cluster: Dict[str, Any], check: Check) -> None:
        """The CPU one cost category takes. The profile in the evidence has to show the share, and the
        dollars are the cluster's cost times that share.

        Which rule it rests on follows from where the cluster sits: G2.2 where the response waits on
        its own work, G1.7 (cost only) anywhere else. So CPU off the request path cannot be filed
        under the latency fixes, and CPU on it cannot be filed as cost only.
        """
        rule = str(self.category_rule)
        problems, category, size = check.problems, finding["category"], contract.claim(finding)
        group = check.recomputed["group"]
        if rule == "G2.2" and group != "G2":
            problems.append(
                f"group: the evidence puts {name} in {group or 'no group'}, not G2; CPU in a cost category there"
                " is cost only (G1.7)"
            )
        if rule == "G1.7" and group == "G2":
            problems.append(f"group: the response waits on {name} (G2), so CPU in a cost category there is G2.2")
        if size["kind"] == contract.COUNTED:
            problems.append(
                "size.kind: CPU in a cost category overlaps with the cluster's headroom; it is upper_bound, never counted"
            )
        profile = cluster.get("profile") or {}
        share = (profile.get("cpu_by_category_pct") or {}).get(category)
        floor = self.index.threshold(rule, "min_category_cpu_pct")
        if not contract.is_number(share):
            problems.append(f"{rule}: the profile of {name} in the evidence has no CPU share for {category}")
            return
        check.recomputed["category_cpu_pct"] = share
        if share < floor:
            problems.append(f"{rule}: {category} is {share}% of the CPU of {name}, under {floor}%")
        if finding["confidence"] == "measured" and profile.get("env") != "prod":
            problems.append("confidence: a share read off a stand-in profile is inferred for prod, not measured")
        if size["kind"] != contract.UPPER_BOUND:
            return
        # Whether hosts can come out at all is a factor: the common check has answered it.
        cost = (cluster.get("utilization") or {})[
            "usd_per_year"
        ]  # the common check has made sure dollars come with a cost
        expected = cost * share / 100
        check.recomputed["usd_per_year"] = int(round(expected))
        if abs(size["usd_per_year"] - expected) > self.index.usd_tolerance:
            problems.append(
                f"size: reported ${size['usd_per_year']:,} a year, the evidence gives ${int(round(expected)):,} "
                f"({share}% of the CPU of a cluster that costs ${cost:,})"
            )

    def _check_headroom(
        self, finding: Dict[str, Any], utilization: Dict[str, Any], check: Check, at_most: Optional[float] = None
    ) -> Optional[float]:
        """Compare a dollar size with the headroom formula. Returns the share CPU frees when it can be computed.

        ``at_most`` is a share of the hosts the size cannot go past, whatever CPU frees: the replicas
        the data does not need, for hosts that hold a shard.
        """
        share = freed_share(utilization, self.index)
        if share is None:
            check.problems.append(
                "size: the headroom formula needs average and p95 CPU, and the evidence file has none"
            )
            return None
        sized = share if at_most is None else min(share, at_most)
        expected = utilization["usd_per_year"] * sized
        check.recomputed["freed_share"] = round(sized, 6)
        check.recomputed["usd_per_year"] = int(round(expected))
        reported = contract.claim(finding)["usd_per_year"]
        if abs(reported - expected) > self.index.usd_tolerance:
            what = "freed share" if sized == share else "spare replicas, fewer than CPU frees:"
            check.problems.append(
                f"size: reported ${reported:,} a year, the evidence gives ${int(round(expected)):,} "
                f"({what} {sized:.1%} of ${utilization['usd_per_year']:,})"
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
    """G1 holds two kinds of finding, told apart by whether the finding names a cost category.

    Without one it is the headroom of a cluster the response does not wait on: ``g1-<cluster>``.
    With one it is the CPU that cost category takes where the response does not wait on it (G1.7):
    ``g1-<cluster>-<category>``, a cost saving only, and always an upper bound.
    """

    group = "G1"
    allowed_when = ("now", "after_check", "after_code_fix")
    allowed_kinds = (contract.COUNTED, contract.UPPER_BOUND, contract.NOT_SIZED)
    category_rule = "G1.7"

    def expected_ids(self, finding: Dict[str, Any]) -> List[str]:
        name, category = contract.acting_cluster(finding), finding.get("category")
        return [f"g1-{name}-{category}" if category is not None else f"g1-{name}"]

    def required_rules(self, finding: Dict[str, Any], bundle: Dict[str, Any]) -> List[str]:
        if finding.get("category") is not None:
            return ["G1.7", "G1.4"]  # sized in hosts that come out, so it answers whether hosts can
        cluster = (bundle.get("clusters") or {}).get(contract.acting_cluster(finding)) or {}
        # Where the request passes through the cluster, it is G1 only because it waits on an outside
        # party, and then its own work must not queue (G1.3). Off the path, nothing waits on that.
        return (["G1.3"] if factors.on_path(cluster, self.index) else []) + ["G1.4", "G1.6"]

    def check_group(self, finding: Dict[str, Any], bundle: Dict[str, Any], check: Check) -> None:
        problems = check.problems
        name = contract.acting_cluster(finding)
        cluster = bundle["clusters"].get(name)
        if cluster is None:
            problems.append(f"{name} has no entry in the evidence file")
            return
        group = classify(cluster, self.index)
        check.recomputed["group"] = group
        if finding.get("category") is not None:
            self._check_cost_category(finding, name, cluster, check)
            return
        if "G1.7" in finding["rules"]:
            problems.append("category: a finding from G1.7 names the cost category it is about")
        # A tier seen only through its callers can be handed over when its hosts hold no shard.
        holds_shard = hosts_hold_shard(cluster)
        handed_over = "G4.3" in finding["rules"] and group == "G4" and not holds_shard
        if group != "G1" and not handed_over:
            problems.append(f"group: the evidence puts {name} in {group or 'no group'}, not G1")

        # Memory, disks, the network, shards and its own work are factors: the common check has answered them.
        utilization = cluster.get("utilization") or {}
        size = contract.claim(finding)
        if size["kind"] in (contract.COUNTED, contract.UPPER_BOUND):
            share = self._check_headroom(finding, utilization, check, at_most=spare_replica_share(cluster))
            if share is not None and share <= 0:
                problems.append(f"size: {name} already runs over target, so it is short of hosts, not G1")
            if holds_shard and size["kind"] == contract.COUNTED:
                problems.append("size: hosts that hold a shard can go only as replicas; the size must be upper_bound")


class LatencyFirst(ServingAnalyzer):
    """G2 holds two kinds of finding, told apart by whether the finding names a cost category.

    Without one it is the headroom of a cluster the response waits on: ``g2-<cluster>``, counted once
    the latency fixes land. With one it is the CPU that cost category takes on the request path (G2.2):
    ``g2-<cluster>-<category>``, for a cluster the response waits on, and always an upper bound.
    """

    group = "G2"
    allowed_when = ("after_latency_fix", "after_check", None)
    allowed_kinds = (contract.COUNTED, contract.UPPER_BOUND, contract.NOT_SIZED)
    category_rule = "G2.2"

    def expected_ids(self, finding: Dict[str, Any]) -> List[str]:
        name, category = contract.acting_cluster(finding), finding.get("category")
        return [f"g2-{name}-{category}" if category is not None else f"g2-{name}"]

    def required_rules(self, finding: Dict[str, Any], bundle: Dict[str, Any]) -> List[str]:
        # Either kind is sized in hosts that come out, so both answer whether hosts can (G1.4).
        return ["G2.2", "G1.4"] if finding.get("category") is not None else ["G2.7", "G1.4"]

    def check_group(self, finding: Dict[str, Any], bundle: Dict[str, Any], check: Check) -> None:
        name = contract.acting_cluster(finding)
        cluster = bundle["clusters"].get(name)
        if cluster is None:
            check.problems.append(f"{name} has no entry in the evidence file")
            return
        check.recomputed["group"] = classify(cluster, self.index)
        if finding.get("category") is not None:
            self._check_cost_category(finding, name, cluster, check)
        else:
            self._check_headroom_after_latency(finding, name, cluster, check)

    def _check_headroom_after_latency(
        self, finding: Dict[str, Any], name: str, cluster: Dict[str, Any], check: Check
    ) -> None:
        """The headroom of a cluster the response waits on."""
        problems, group = check.problems, check.recomputed["group"]
        if group != "G2":
            problems.append(f"group: the evidence puts {name} in {group or 'no group'}, not G2")
        if "G2.2" in finding["rules"]:
            problems.append("category: a finding from G2.2 names the cost category it is about")
        if finding.get("when") is None and finding["conclusion"] == contract.APPLIES:
            problems.append("when: the headroom of a cluster the response waits on comes after_latency_fix")
        # Only a scale-down ask may come before the latency fixes.
        if finding.get("when") == "after_check" and "G2.5" not in finding["rules"]:
            problems.append("when: after_check is for a scale-down threshold ask only")
        size = contract.claim(finding)
        if size["kind"] == contract.UPPER_BOUND:
            problems.append("size.kind: the headroom of a cluster the response waits on is counted or not_sized")
        if size["kind"] == contract.COUNTED:
            share = self._check_headroom(finding, cluster.get("utilization") or {}, check)
            if share is not None and share <= 0:
                problems.append(f"size: {name} runs over target, so nothing can be counted until the fixes land")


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

        size = contract.claim(finding)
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
        size = contract.claim(finding)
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


# Where the upper bounds of the cost category findings of a group are added up, one figure a category.
_BY_CATEGORY = {"G2": "upper_bound_by_cost_category", "G1": "cost_only_upper_bound_by_cost_category"}


def totals(findings: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    """Group totals, from counted sizes only. Upper bounds and G4 figures are never added to them.

    CPU by cost category is summed across clusters on its own, one figure a category: how much the
    clusters in the run spend on it. Those are upper bounds and overlap with the group totals. What
    is on the request path (G2.2) and what saves cost only (G1.7) are kept apart.
    """
    out: Dict[str, Dict[str, int]] = {
        "G1": {"now": 0, "after_check": 0, "after_code_fix": 0},
        "G2": {"after_latency_fix": 0},
        "not_counted": {"G4_fleet_cost": 0, "G4_by_cpu_alone": 0},
        "upper_bound_by_cost_category": {},
        "cost_only_upper_bound_by_cost_category": {},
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
        elif (
            group in _BY_CATEGORY
            and size.get("kind") == contract.UPPER_BOUND
            and isinstance(finding.get("category"), str)
        ):
            by_category = out[_BY_CATEGORY[group]]
            by_category[finding["category"]] = by_category.get(finding["category"], 0) + int(usd)
        elif group == "G4" and size.get("kind") == contract.NOT_COUNTED:
            out["not_counted"]["G4_fleet_cost"] += int(usd)
            if contract.is_number(size.get("by_cpu_alone_usd_per_year")):
                out["not_counted"]["G4_by_cpu_alone"] += int(size["by_cpu_alone_usd_per_year"])
    for key in _BY_CATEGORY.values():
        out[key] = dict(sorted(out[key].items(), key=lambda pair: (-pair[1], pair[0])))
    return out


def analyzers(index: Optional[RuleIndex] = None) -> Dict[str, Analyzer]:
    index = index or load_index()
    group_analyzers = (CanRunHotter(index), LatencyFirst(index), DownstreamCalls(index), MlScoringAndRetrieval(index))
    return {a.group: a for a in group_analyzers}
