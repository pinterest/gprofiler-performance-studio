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
"""The analyzer contract: one evidence file in, labelled findings out.

Every analyzer, whether a skill run by an agent or plain code, reads the same evidence file (the
bundle) and returns findings in one shape. This module says what a well-formed bundle and a
well-formed finding look like. It checks shape only. Whether the numbers are right is the recompute
check's job (``recompute.py``).

The evidence and the findings are data written by agents from traces and profiles, which carry text
chosen by the services themselves. Nothing here, or downstream, treats that text as instructions.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, TypeGuard

# Ids end up in URLs and in ticket text.
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")

# A cost category: what CPU is spent on, whatever the service (serde, compression, ...).
CATEGORY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,49}$")

# How sure the analyzer is of its own claim; the weakest label among the claims in a finding.
CLAIM_LABELS = ("measured", "inferred", "hypothesis")

COUNTED = "counted"  # dollars that may be added to a total
UPPER_BOUND = "upper_bound"  # the most a fix could touch; never added
NOT_COUNTED = "not_counted"  # reported for scale only; never added
TIME = "time"  # milliseconds off the request, no dollars
NOT_SIZED = "not_sized"  # no figure, with the reason in ``basis``
SIZE_KINDS = (COUNTED, UPPER_BOUND, NOT_COUNTED, TIME, NOT_SIZED)
DOLLAR_KINDS = (COUNTED, UPPER_BOUND, NOT_COUNTED)

EVIDENCE_KINDS = ("trace", "profile", "utilization", "autoscaler", "load_test")

# A factor is one more thing that has to hold before a rule applies to a cluster: disks that keep
# up with fewer hosts, CPU that is on the request path. A finding answers each factor of its rules.
FACTOR_PATTERN = CATEGORY_PATTERN
CLEAR = "clear"  # the evidence shows it holds
BLOCKS = "blocks"  # the evidence shows it does not hold, so the rule does not apply here
NOT_CHECKED = "not_checked"  # the evidence does not say
FACTOR_STATES = (CLEAR, BLOCKS, NOT_CHECKED)

# What the factors add up to. Only a finding that applies carries a size, goes to a person for
# vetting and can become a ticket.
APPLIES = "applies"  # every factor is clear
NOT_CONCLUDED = "not_concluded"  # none blocks, and at least one is not checked
DOES_NOT_APPLY = "does_not_apply"  # at least one blocks
CONCLUSIONS = (APPLIES, NOT_CONCLUDED, DOES_NOT_APPLY)
TRACED = ("server_spans", "client_spans_only", "absent")

SUPPORTED = "supported"
CONFLICTING = "conflicting"
REFUTED = "refuted"
VERDICTS = (SUPPORTED, CONFLICTING, REFUTED)

MAX_TEXT = 4000
MAX_LIST = 100


def is_number(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_whole_dollars(value: Any) -> TypeGuard[float]:
    return is_number(value) and value >= 0 and float(value).is_integer()


def _text(value: Any, limit: int = MAX_TEXT) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) and len(value) <= limit


def _text_list(value: Any) -> bool:
    return isinstance(value, list) and len(value) <= MAX_LIST and all(_text(v) for v in value)


def conclusion_of(factors: List[Dict[str, Any]]) -> str:
    """What a finding's factors add up to. One that blocks outweighs any number that are not checked."""
    states = [factor.get("state") for factor in factors]
    if BLOCKS in states:
        return DOES_NOT_APPLY
    return NOT_CONCLUDED if NOT_CHECKED in states else APPLIES


def claim(finding: Dict[str, Any]) -> Dict[str, Any]:
    """The size a finding stands for: its size, or the size it would have once its open factors are
    clear. Nothing adds the second one up; it is there to order the work of checking them."""
    size = finding["size"]
    return size.get("if_it_applies") or size


def bundle_problems(bundle: Any) -> List[str]:
    """Why this is not a usable evidence file. An empty list means the rules can read it."""
    if not isinstance(bundle, dict):
        return ["the evidence file must be a JSON object"]
    problems: List[str] = []
    if not isinstance(bundle.get("windows"), dict) or not bundle["windows"]:
        problems.append("windows: the time windows of the evidence are required")
    clusters = bundle.get("clusters")
    if not isinstance(clusters, dict) or not clusters:
        return problems + ["clusters: at least one cluster is required"]
    for name, cluster in clusters.items():
        where = f"clusters.{name}"
        if not ID_PATTERN.match(str(name)):
            problems.append(f"{where}: not a usable cluster name")
        if not isinstance(cluster, dict):
            problems.append(f"{where}: must be an object")
            continue
        if cluster.get("traced") not in TRACED:
            problems.append(f"{where}.traced: must be one of {', '.join(TRACED)}")
        shares = cluster.get("path_share_pct")
        if shares is not None and not (
            isinstance(shares, dict) and all(v is None or is_number(v) for v in shares.values())
        ):
            problems.append(f"{where}.path_share_pct: must be null or a number per surface")
        for section in ("utilization", "autoscaler", "profile", "load_test", "tradeoffs"):
            if cluster.get(section) is not None and not isinstance(cluster[section], dict):
                problems.append(f"{where}.{section}: must be null or an object")
        shares = (
            (cluster.get("profile") or {}).get("cpu_by_category_pct")
            if isinstance(cluster.get("profile"), dict)
            else None
        )
        if shares is not None and not (
            isinstance(shares, dict)
            and all(
                isinstance(k, str) and CATEGORY_PATTERN.match(k) and is_number(v) and 0 <= v <= 100
                for k, v in shares.items()
            )
        ):
            problems.append(f"{where}.profile.cpu_by_category_pct: must be null or a share of CPU per cost category")
        utilization = cluster.get("utilization") or {}
        if isinstance(utilization, dict):
            for field in (
                "cpu_avg_pct",
                "cpu_p95_pct",
                "mem_p95_pct",
                "disk_p95_pct",
                "disk_busy_p95_pct",
                "network_p95_pct",
                "spare_replica_pct",
                "hosts",
                "usd_per_year",
            ):
                value = utilization.get(field)
                if value is not None and not (is_number(value) and value >= 0):
                    problems.append(f"{where}.utilization.{field}: must be null or a number that is not negative")
            types = utilization.get("instance_types")
            if types is not None and not (isinstance(types, list) and all(isinstance(t, str) for t in types)):
                problems.append(f"{where}.utilization.instance_types: must be null or a list of names")
    calls = bundle.get("calls", [])
    if not isinstance(calls, list):
        problems.append("calls: must be a list")
    else:
        for i, call in enumerate(calls):
            if not isinstance(call, dict) or not _text(call.get("caller"), 200) or not _text(call.get("callee"), 200):
                problems.append(f"calls[{i}]: needs a caller and a callee")
    return problems


def finding_problems(finding: Any) -> List[str]:
    """Why this is not a well-formed finding. Shape only; the numbers are checked elsewhere."""
    if not isinstance(finding, dict):
        return ["a finding must be a JSON object"]
    problems: List[str] = []
    if not isinstance(finding.get("id"), str) or not ID_PATTERN.match(finding["id"]):
        problems.append("id: must be letters, digits, dot, dash, colon or underscore, 200 characters at most")
    if not _text(finding.get("group"), 50):
        problems.append("group: required")
    if not _text_list(finding.get("rules")) or not finding["rules"]:
        problems.append("rules: list every rule that contributed")
    if not _text(finding.get("owner"), 200):
        problems.append("owner: required")
    if not _text_list(finding.get("clusters")) or not finding["clusters"]:
        problems.append("clusters: name the cluster that has to act first")
    for field in ("finding", "ask"):
        if not _text(finding.get(field)):
            problems.append(f"{field}: required, {MAX_TEXT} characters at most")
    if finding.get("when") is not None and not _text(finding["when"], 50):
        problems.append("when: must be null or a timing bucket")
    category = finding.get("category")
    if category is not None and not (isinstance(category, str) and CATEGORY_PATTERN.match(category)):
        problems.append("category: must be null or the name of a cost category")
    if finding.get("confidence") not in CLAIM_LABELS:
        problems.append(f"confidence: must be one of {', '.join(CLAIM_LABELS)}")
    problems += _factor_problems(finding)
    problems += _size_problems(finding.get("size"), finding.get("conclusion"))
    evidence = finding.get("evidence")
    if not isinstance(evidence, list) or not evidence or len(evidence) > MAX_LIST:
        problems.append("evidence: carry the numbers behind the finding")
    else:
        for i, item in enumerate(evidence):
            if not isinstance(item, dict) or item.get("kind") not in EVIDENCE_KINDS or not _text(item.get("what"), 500):
                problems.append(f"evidence[{i}]: needs a kind ({', '.join(EVIDENCE_KINDS)}) and what it shows")
    for field in ("not_measured", "blocked_by", "unlocks"):
        if finding.get(field) is not None and not _text_list(finding[field]):
            problems.append(f"{field}: must be a list of short strings")
    return problems


def _factor_problems(finding: Dict[str, Any]) -> List[str]:
    factors = finding.get("factors")
    if not isinstance(factors, list) or len(factors) > MAX_LIST:
        return ["factors: answer every factor of the rules the finding cites, in a list (empty when they have none)"]
    problems: List[str] = []
    seen = set()
    for i, factor in enumerate(factors):
        name = factor.get("factor") if isinstance(factor, dict) else None
        if not isinstance(name, str) or not FACTOR_PATTERN.match(name) or factor.get("state") not in FACTOR_STATES:
            problems.append(f"factors[{i}]: needs the factor's name and a state ({', '.join(FACTOR_STATES)})")
            continue
        if not _text(factor.get("basis"), 500):
            problems.append(f"factors[{i}].basis: say what the answer rests on, 500 characters at most")
        if name in seen:
            problems.append(f"factors[{i}]: {name} is answered twice")
        seen.add(name)
    if problems:
        return problems
    if finding.get("conclusion") not in CONCLUSIONS:
        return [f"conclusion: must be one of {', '.join(CONCLUSIONS)}"]
    if finding["conclusion"] != conclusion_of(factors):
        problems.append(f"conclusion: the factors add up to {conclusion_of(factors)}")
    return problems


def _size_problems(size: Any, conclusion: Any = APPLIES) -> List[str]:
    if not isinstance(size, dict) or size.get("kind") not in SIZE_KINDS:
        return [f"size.kind: must be one of {', '.join(SIZE_KINDS)}"]
    problems: List[str] = []
    kind, usd = size["kind"], size.get("usd_per_year")
    # A finding that does not apply, or is not concluded, carries no size: nothing may add it up.
    if conclusion in (NOT_CONCLUDED, DOES_NOT_APPLY) and kind != NOT_SIZED:
        problems.append(f"size.kind: must be {NOT_SIZED} for a finding that is {conclusion}")
    would_be = size.get("if_it_applies")
    if would_be is not None:
        if conclusion != NOT_CONCLUDED:
            problems.append("size.if_it_applies: only a finding that is not concluded says what its size would be")
        elif not isinstance(would_be, dict) or would_be.get("kind") in (NOT_SIZED, None) or "if_it_applies" in would_be:
            problems.append("size.if_it_applies: must be a size with a figure")
        else:
            problems += [f"size.if_it_applies: {p}" for p in _size_problems(would_be)]
    if kind in DOLLAR_KINDS and not is_whole_dollars(usd):
        problems.append(f"size.usd_per_year: a {kind} size needs whole dollars")
    if kind not in DOLLAR_KINDS and usd is not None:
        problems.append(f"size.usd_per_year: must be null for a {kind} size")
    if kind == TIME and not (is_number(size.get("ms_off_path")) and size["ms_off_path"] > 0):
        problems.append("size.ms_off_path: a time size needs the milliseconds off the request")
    if kind == NOT_SIZED and not _text(size.get("basis")):
        problems.append("size.basis: say why there is no figure")
    for field in ("fixes_touch_usd_per_year", "short_usd_per_year", "by_cpu_alone_usd_per_year"):
        if size.get(field) is not None and not is_whole_dollars(size[field]):
            problems.append(f"size.{field}: must be whole dollars")
    return problems


def acting_cluster(finding: Dict[str, Any]) -> str:
    """The cluster that has to act first."""
    return finding["clusters"][0]
