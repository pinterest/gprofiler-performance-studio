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
"""The serving headroom rules as code: what the evidence file alone decides, in two steps.

An analyzer is a skill run by an agent, or code. This is the code one. It is one analyzer for the
whole rule index, not one a rule, and it works in two steps.

Step 1 picks candidates: wherever the numbers in the evidence file meet a rule's thresholds.

    G1  a cluster the response does not wait on, sized by the headroom formula
    G2  a cluster the response waits on, sized the same way once its latency holds
        and, for every profiled cluster, the cost categories that take enough of its CPU, each an
        upper bound: under G2 where the response waits on that CPU (G2.2), under G1 as a cost saving
        only where it does not (G1.7)
    G3  serial rounds, many calls side by side, and storage rounds, from the call groups
    G4  a tier seen only through its callers: the tracing gap, and the memory that holds its hosts

Step 2 is the deep dive, rule by rule. A candidate is not a finding yet: a cluster that runs cold
may be held by its disks, its hosts may hold a shard, and less compression may cost more in data
transfer than it saves in CPU. Each rule names such factors in the rule index,
and every candidate answers each factor of the rules it cites from the evidence file
(``serving_headroom_factors.py``). The answers decide what is reported:

    applies          every factor is clear: the finding carries its size and goes on to be vetted
    not_concluded    a factor is not checked: no size is counted anywhere, and the result lists under
                     ``deep_dive`` what to fetch, and for which clusters, to answer it
    does_not_apply   a factor blocks: it is reported with the reason, so it is known to have been looked at

It reads no flame graph and no autoscaler history. What takes judgement (why a cluster runs cold,
which frames to fix) is left to an agent or a person, and a finding says in ``not_measured`` what
was not looked at. Its claim is ``inferred`` unless the finding only states what was measured.

The result goes through the same ingest and recompute check as any analyzer's. The names and
operations in a finding's text come from traces; they are written out as data and never acted on.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, NamedTuple, Optional, Pattern, Tuple

from backend.opportunities import contract
from backend.opportunities.analyzers import serving_headroom as rules
from backend.opportunities.analyzers import serving_headroom_factors as factors
from backend.opportunities.analyzers.base import RuleIndex

NAME = "rules as code"
MAX_NAMED = 8  # names written out in a note before "and N more"
MAX_CALL_EVIDENCE = 10
MIN_MS = 0.1  # a time size is written to one decimal

# What a cluster waits on while it holds the request path, when the evidence file splits that time.
WAITS = (
    ("outside_wait_pct", "waiting on an outside party"),
    ("storage_wait_pct", "waiting on storage"),
    ("untraced_wait_pct", "waiting on calls that have no server spans"),
    ("call_gap_pct", "between a call leaving and its server span"),
)

Finding = Dict[str, Any]
Surfaces = Dict[str, Dict[str, Any]]


class Scope(NamedTuple):
    """What one run leaves out. Left as it is, a run leaves nothing out."""

    skip_clusters: Optional[Pattern[str]] = None  # clusters the run is not about, such as canary twins
    min_usd_per_year: float = 0  # dollar findings under this are left out
    min_ms_off_path: float = 0  # time findings under this are left out


class Candidate(NamedTuple):
    """A cluster, or a caller and a callee, that meets a rule's thresholds: what step 1 hands to step 2."""

    finding: Finding  # everything but the factors and what follows from them
    size: Dict[str, Any]  # the size it has if the rule applies
    when: Optional[str]  # and its timing


class LeftOut:
    """What got no finding, by reason, for the notes of the run."""

    def __init__(self) -> None:
        self.reasons: Dict[str, List[str]] = {}

    def add(self, reason: str, name: str) -> None:
        self.reasons.setdefault(reason, []).append(name)

    def notes(self) -> List[str]:
        out = []
        for reason, names in self.reasons.items():
            named = ", ".join(sorted(names)[:MAX_NAMED])
            more = f" and {len(names) - MAX_NAMED} more" if len(names) > MAX_NAMED else ""
            out.append(f"{reason} ({len(names)}): {named}{more}"[: contract.MAX_TEXT])
        return out


# ------------------------------------------------------------------ words


def _number(value: float) -> str:
    return f"{round(value, 1):,g}"


def _count(value: float, word: str) -> str:
    return f"{_number(value)} {word}" + ("" if _number(value) == "1" else "s")


def _pct(value: float) -> str:
    return "under 0.1%" if 0 <= value < 0.05 else f"{_number(value)}%"


def _short(value: Any, limit: int = 80) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 4] + " ..."


def _category(index: RuleIndex, category: str) -> str:
    """A cost category's title inside a sentence: "serialization", "RPC framework"."""
    title = index.cost_categories[category]
    return title if title.split(" ", 1)[0].isupper() else title[:1].lower() + title[1:]


def _facts(section: Dict[str, Any]) -> str:
    """The plain values of a section a source filled, as one line."""
    plain = [(k, v) for k, v in sorted(section.items()) if contract.is_number(v) or isinstance(v, str)]
    return _short(", ".join(f"{k} {v}" for k, v in plain), 400)


def _surfaces(bundle: Dict[str, Any]) -> Surfaces:
    """What the evidence file says about each surface, when it says more than the name."""
    surfaces = bundle.get("surfaces")
    return {k: v for k, v in surfaces.items() if isinstance(v, dict)} if isinstance(surfaces, dict) else {}


def _shares(cluster: Dict[str, Any]) -> List[Tuple[str, float]]:
    """A cluster's share of each request path, largest first."""
    shares = cluster.get("path_share_pct") or {}
    return sorted(((s, v) for s, v in shares.items() if contract.is_number(v)), key=lambda p: (-p[1], p[0]))


def _share_words(cluster: Dict[str, Any]) -> str:
    return " and ".join(f"{_pct(share)} of the {surface} request" for surface, share in _shares(cluster)[:3])


def _cpu_words(utilization: Dict[str, Any]) -> str:
    hosts = f" on {_count(utilization['hosts'], 'host')}" if contract.is_number(utilization.get("hosts")) else ""
    return f"{_pct(utilization['cpu_avg_pct'])} average CPU ({_pct(utilization['cpu_p95_pct'])} p95){hosts}"


def _profile_words(profile: Dict[str, Any], end: str = ",") -> str:
    """Whose profile it is: one from canary, or from another cluster, stands in for prod.

    ``end`` closes the aside about a stand-in: a comma inside a sentence, nothing at the end of one.
    """
    env = profile.get("env")
    if env == "prod":
        return "its own prod profile"
    if profile.get("stands_in") and profile.get("service"):
        return f"the profile of {_short(profile['service'])}, which stands in for it{end}"
    return f"a {_short(env, 30)} profile, which stands in for prod{end}" if env else "a profile of unknown origin"


def _categories(profile: Dict[str, Any], index: RuleIndex, rule: str = "G2.2") -> List[Tuple[str, float]]:
    """The cost categories that take enough of a cluster's CPU for a finding of the rule, largest first."""
    floor = index.threshold(rule, "min_category_cpu_pct")
    return sorted(
        (
            (category, share)
            for category, share in (profile.get("cpu_by_category_pct") or {}).items()
            if category in index.cost_categories and contract.is_number(share) and share >= floor
        ),
        key=lambda pair: (-pair[1], pair[0]),
    )


def _profile_gaps(profile: Dict[str, Any], shares: str) -> List[str]:
    """What a profile leaves open about the CPU shares read from it."""
    gaps = []
    if profile.get("env") != "prod":
        gaps.append("What the prod cluster's own profile shows: the profile here stands in for it.")
    if contract.is_number(profile.get("unresolved_pct")) and profile["unresolved_pct"] > 0:
        gaps.append(f"The profile source left out {_pct(profile['unresolved_pct'])} of the samples, so {shares}.")
    return gaps


# ------------------------------------------------------------------ evidence


def _path_evidence(cluster: Dict[str, Any], surfaces: Surfaces) -> List[Dict[str, Any]]:
    out = []
    for surface, share in _shares(cluster):
        entry: Dict[str, Any] = {
            "kind": "trace",
            "what": f"share of the {surface} request path",
            "value": _pct(share),
        }
        if contract.is_number((surfaces.get(surface) or {}).get("traces")):
            entry["n"] = surfaces[surface]["traces"]
        out.append(entry)
    for field, what in WAITS:
        wait = rules.lowest_share(cluster.get(field))
        if wait is not None and wait > 0:
            out.append({"kind": "trace", "what": f"share of its time on the path spent {what}", "value": _pct(wait)})
    return out


def _utilization_evidence(utilization: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    avg, p95 = utilization.get("cpu_avg_pct"), utilization.get("cpu_p95_pct")
    if contract.is_number(avg) and contract.is_number(p95):
        out.append({"kind": "utilization", "what": "average and p95 CPU", "value": f"{_pct(avg)} / {_pct(p95)}"})
    held = [
        f"{label} {_pct(utilization[field])}"
        for field, label in (("mem_p95_pct", "memory"), ("disk_p95_pct", "disk"))
        if contract.is_number(utilization.get(field))
    ]
    if held:
        out.append({"kind": "utilization", "what": "p95 of what holds a host", "value": ", ".join(held)})
    return out


def _source_evidence(cluster: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for section, what in (("autoscaler", "autoscaler settings"), ("load_test", "load test")):
        if cluster.get(section) and _facts(cluster[section]):
            out.append({"kind": section, "what": what, "value": _facts(cluster[section])})
    return out


def _weak_path(names: List[str], surfaces: Surfaces, index: RuleIndex) -> Optional[str]:
    """Set when every surface the finding rests on has fewer traces than the rules ask for."""
    floor = index.thresholds.get("min_traces_per_surface")
    counts = [n for n in ((surfaces.get(name) or {}).get("traces") for name in names) if contract.is_number(n)]
    if floor is None or not names or len(counts) < len(names) or any(n >= floor for n in counts):
        return None
    seen = ", ".join(f"{_number(n)} of {name}" for name, n in zip(names, counts))
    return f"The path share rests on few traces ({seen}); the rules ask for {_number(floor)} a surface."


# ------------------------------------------------------------------ sizes


def _headroom(utilization: Dict[str, Any], index: RuleIndex) -> Tuple[Optional[float], Optional[int]]:
    """The freed share of hosts and its dollars a year, when the evidence has CPU and cost."""
    share, cost = rules.freed_share(utilization, index), utilization.get("usd_per_year")
    if share is None or not contract.is_number(cost):
        return None, None
    return share, int(round(cost * share))


def _headroom_basis(share: float, utilization: Dict[str, Any], index: RuleIndex) -> str:
    avg, p95 = index.threshold("G1.6", "target_cpu_avg_pct"), index.threshold("G1.6", "target_cpu_p95_pct")
    hosts = f" of {_count(utilization['hosts'], 'host')}" if contract.is_number(utilization.get("hosts")) else ""
    return f"{share:.1%}{hosts} freed when CPU reaches {_number(avg)}% average or {_number(p95)}% p95"


def _base(finding_id: str, group: str, cited: List[str], classified_by: str, owner: str) -> Finding:
    return {
        "id": finding_id,
        "group": group,
        "rules": cited,
        "rule_status": "draft",  # whether a rule is vetted is the policy file's to say
        "classified_by": classified_by,
        "owner": owner,
        "blocked_by": [],
        "unlocks": [],
    }


# ------------------------------------------------------------------ G1


def can_run_hotter(
    name: str, cluster: Dict[str, Any], group: str, index: RuleIndex, surfaces: Surfaces
) -> Tuple[Optional[Candidate], Optional[str]]:
    """The G1 candidate for a cluster the response does not wait on, or why there is none.

    ``group`` is where the evidence puts the cluster: G1, or G4 for a tier handed over by G4.3.
    Whether its hosts can come out (memory, disks, the network, shards) is a factor, answered in
    step 2. So is whether its own work would queue (G1.3), where the request passes through it.
    """
    utilization = cluster.get("utilization") or {}
    share, usd = _headroom(utilization, index)
    if share is None or usd is None:
        return None, "Off the request path, with no CPU utilization or cost in the evidence, so not sized"
    if share > 0 and usd < 1:
        return None, "Off the request path, with under a dollar a year of headroom"

    shares = _shares(cluster)
    off_path = not shares or shares[0][1] < index.threshold("G1.1", "max_path_share_pct")
    classified_by = "G4.3" if group == "G4" else "G1.1" if off_path else "G1.2"

    low, high = index.threshold("G1.5", "step_pct_low"), index.threshold("G1.5", "step_pct_high")
    if group == "G4":
        words = f"{name} is seen only through its callers, holds no shard, and runs at {_cpu_words(utilization)}."
    elif off_path:
        words = f"{name} takes {_share_words(cluster)} and runs at {_cpu_words(utilization)}."
    else:
        outside = rules.lowest_share(cluster.get("outside_wait_pct")) or 0
        words = (
            f"{name} takes {_share_words(cluster)}, spends {_pct(outside)} of that time waiting on an outside"
            f" party, and runs at {_cpu_words(utilization)}."
        )

    evidence = _path_evidence(cluster, surfaces)
    if group == "G4":
        evidence.append({"kind": "trace", "what": f"server spans from {name}", "value": "0"})
    evidence += _utilization_evidence(utilization) + _source_evidence(cluster)

    not_measured = []
    if not cluster.get("load_test"):
        not_measured.append("No load test past the current CPU target.")
    if not cluster.get("autoscaler"):
        not_measured.append("Autoscaler settings are not in the evidence, so why it runs cold (G1.5) is not known.")
    weak = _weak_path([s for s, _ in shares], surfaces, index)
    if weak:
        not_measured.append(weak)

    cited = [classified_by] + (["G1.3"] if factors.on_path(cluster, index) else []) + ["G1.4", "G1.6"]
    finding = _base(f"g1-{name}", "G1", cited, classified_by, cluster.get("owner") or name)
    finding.update(
        clusters=[name],
        finding=words,
        ask=(
            f"Raise the autoscaler CPU target, or lower the minimum host count, in steps of {_number(low)} to"
            f" {_number(high)} percent, and watch p99 latency and success rate at each step."
        ),
        confidence="hypothesis" if weak else "inferred",
        evidence=evidence,
        not_measured=not_measured,
    )
    size: Dict[str, Any] = {
        # Hosts that hold a shard can go only as replicas, so the figure is the most a fix could touch.
        "kind": contract.UPPER_BOUND if rules.hosts_hold_shard(cluster) else contract.COUNTED,
        "usd_per_year": usd,
        "basis": _headroom_basis(share, utilization, index),
    }
    spare = factors.spare_replica_share(cluster)
    if spare is not None and spare < share:
        # And no more of them than the replicas the data does not need, however cold they run.
        size["usd_per_year"] = int(round(utilization["usd_per_year"] * spare))
        size["basis"] = (
            f"{spare:.1%} of its hosts are replicas the data does not need; CPU alone would free {share:.1%}"
        )
    if share <= 0:
        size = {"kind": contract.NOT_SIZED, "usd_per_year": None, "basis": "runs at or over the CPU target"}
    return Candidate(finding, size, "now"), None


# ------------------------------------------------------------------ G2


def latency_first(name: str, cluster: Dict[str, Any], index: RuleIndex, surfaces: Surfaces) -> Candidate:
    """The G2 candidate for a cluster the response waits on: its headroom, once latency holds at a higher CPU target.

    It says where the profile puts the CPU, and each of those cost categories is a candidate of its
    own (``cost_categories``), so this one names none.
    """
    utilization, profile = cluster.get("utilization") or {}, cluster.get("profile") or {}
    categories = _categories(profile, index)
    env = profile.get("env")
    weak = _weak_path([s for s, _ in _shares(cluster)], surfaces, index)

    words = f"{name} takes {_share_words(cluster)}"
    evidence = _path_evidence(cluster, surfaces)
    not_measured = []
    if categories:
        spent = ", ".join(f"{_category(index, c)} {_pct(share)}" for c, share in categories[:4])
        words += f", and {_profile_words(profile)} shows where its CPU goes: {spent}."
        for category, cpu_pct in categories:
            entry = {"kind": "profile", "what": f"CPU in {_category(index, category)}", "value": _pct(cpu_pct)}
            evidence.append({**entry, "env": env} if env else entry)
        not_measured += _profile_gaps(profile, "the shares are lower bounds")
        top, top_share = categories[0]
        ask = (
            f"Cut the CPU in its largest cost category first ({_category(index, top)}, {_pct(top_share)} of CPU)."
            " Hosts can come out once p99 latency holds at a higher CPU target."
        )
    else:
        words += ", and the evidence has no profile that says where its CPU goes."
        ask = "Find where latency breaks under load before moving the CPU target: profile it in prod, or load test it."
    untraced = rules.lowest_share(cluster.get("untraced_wait_pct"))
    if untraced is not None and untraced > 0:
        not_measured.append(
            f"How much of its time on the path is its own work: {_pct(untraced)} of it is waiting on calls that"
            " have no server spans."
        )
    evidence += _utilization_evidence(utilization) + _source_evidence(cluster)
    if not cluster.get("load_test"):
        not_measured.append("No load test that shows where latency breaks.")
    if weak:
        not_measured.append(weak)

    share, usd = _headroom(utilization, index)
    size: Dict[str, Any] = {"kind": contract.NOT_SIZED, "usd_per_year": None}
    if share is None or usd is None:
        size["basis"] = "the evidence has no CPU utilization or cost for it"
    elif share <= 0 or usd < 1:
        size["basis"] = "runs at or over the CPU target"
    else:
        size = {"kind": contract.COUNTED, "usd_per_year": usd, "basis": _headroom_basis(share, utilization, index)}

    # Sized in hosts that come out, so whether they can (G1.4) is answered here as well.
    finding = _base(f"g2-{name}", "G2", ["G2.1", "G2.7", "G1.4"], "G1.1", cluster.get("owner") or name)
    finding.update(
        clusters=[name],
        finding=words,
        ask=ask,
        # Path share and CPU by category are measured. Without a prod profile the finding leans on a stand-in.
        confidence="hypothesis" if weak else "measured" if categories and env == "prod" else "inferred",
        evidence=evidence,
        not_measured=not_measured,
    )
    return Candidate(finding, size, "after_latency_fix")


def cost_categories(name: str, cluster: Dict[str, Any], index: RuleIndex, surfaces: Surfaces) -> List[Candidate]:
    """One candidate for each cost category that takes enough of a cluster's CPU, wherever the cluster sits.

    The dollars are the cluster's cost times the category's share of its CPU: what all of that CPU
    costs. A fix removes part of it, and a host it frees is a host the cluster's headroom may free
    too, so the size is an upper bound and is never added to a total. Where the profile source
    left samples out, the share is what the rest shows, and the finding says so.

    Where the response waits on the cluster's own work, that CPU is part of the latency fix (G2.2).
    Anywhere else it costs the same money and buys no latency, so it is reported as a cost saving
    only (G1.7): a kind of its own, away from the latency figures, that says why.

    Whether hosts can come out at all, and what a category trades the CPU for (compression trades
    it for bytes to move), are factors, answered in step 2.
    """
    utilization, profile = cluster.get("utilization") or {}, cluster.get("profile") or {}
    env, cost = profile.get("env"), utilization.get("usd_per_year")
    left_out = profile.get("unresolved_pct")
    seen = ""
    if contract.is_number(left_out) and left_out > 0:
        seen = f", going by the {_pct(100 - left_out)} of the samples the profile source returned"
    position = factors.path_position(index, cluster)
    on_path = position.state == contract.CLEAR
    group, rule = ("G2", "G2.2") if on_path else ("G1", "G1.7")
    cost_only = "" if on_path else " A cost saving only: it is in no latency figure."

    candidates = []
    for category, share in _categories(profile, index, rule):
        title = _category(index, category)
        size: Dict[str, Any] = {
            "kind": contract.NOT_SIZED,
            "usd_per_year": None,
            "basis": "the evidence has no cost for it",
        }
        if contract.is_number(cost):
            size = {
                "kind": contract.UPPER_BOUND,
                "usd_per_year": int(round(cost * share / 100)),
                "basis": (
                    f"{_pct(share)} of the CPU of a cluster that costs ${cost:,.0f} a year: the most a fix could"
                    f" touch{seen}.{cost_only} It overlaps with the cluster's headroom, so it is never added"
                    " to a total."
                ),
            }
        entry = {"kind": "profile", "what": f"CPU in {title}", "value": _pct(share)}
        evidence = [{**entry, "env": env} if env else entry]
        if contract.is_number(cost):
            evidence.append({"kind": "utilization", "what": "cost of the cluster a year", "value": f"${cost:,.0f}"})
        text = f"{name} spends {_pct(share)} of its CPU in {title}, going by {_profile_words(profile, end='')}."
        not_measured = [
            "Which frames hold this CPU, and how much of it a fix would remove: the rules read the shares,"
            " not the flame graph."
        ]
        if not on_path:
            text += f" Cost only: {position.basis}."
            evidence += _path_evidence(cluster, surfaces)
            if position.state == contract.NOT_CHECKED:
                not_measured.append(f"Whether the response waits on this CPU: {position.basis}.")
        finding = _base(f"{group.lower()}-{name}-{category}", group, [rule, "G1.4"], rule, cluster.get("owner") or name)
        finding.update(
            clusters=[name],
            category=category,
            finding=text,
            ask=f"Find the frames behind the {title} CPU in the profile, and cut what the service can do without.",
            # The share is read off the profile. A profile that stands in for prod makes it an inference.
            confidence="measured" if env == "prod" else "inferred",
            evidence=evidence + _utilization_evidence(utilization),
            not_measured=not_measured + _profile_gaps(profile, "the share, and the dollars with it, can be higher"),
        )
        candidates.append(Candidate(finding, size, None))
    return candidates


# ------------------------------------------------------------------ G3


def _at_least(call: Dict[str, Any], field: str, floor: float) -> bool:
    return contract.is_number(call.get(field)) and call[field] >= floor


def merge_saving_ms(call: Dict[str, Any], surfaces: Surfaces) -> Optional[float]:
    """Time off the request if the rounds of a call group became one round.

    The lowest of three readings: every round but one at the time of one call; the group's time less
    its longest round; and, when the evidence has the request time, the time the group holds on the
    request path less one round's share of it. Rounds overlap other work, so the first two overstate.
    """
    rounds, client = call.get("rounds"), call.get("client_ms")
    readings = []
    if contract.is_number(rounds) and contract.is_number(client):
        readings.append((rounds - 1) * client)
    by_group = rules.call_saving_ms(call)
    if by_group is not None:
        readings.append(by_group)
    request_ms = (surfaces.get(str(call.get("surface"))) or {}).get("request_ms_mean")
    share = call.get("path_share_pct")
    if contract.is_number(request_ms) and contract.is_number(share) and contract.is_number(rounds) and rounds >= 1:
        readings.append(share / 100 * request_ms * (1 - 1 / rounds))
    return max(0.0, min(readings)) if readings else None


def _of_request(call: Dict[str, Any]) -> str:
    if not contract.is_number(call.get("path_share_pct")):
        return ""
    surface = f"the {_short(call['surface'], 60)} request" if call.get("surface") else "the request"
    return f"{_pct(call['path_share_pct'])} of {surface}"


def _call_words(call: Dict[str, Any]) -> str:
    parts = []
    if contract.is_number(call.get("rounds")):
        parts.append(_count(call["rounds"], "round"))
    if contract.is_number(call.get("parallel_per_round")):
        parts.append(f"{_count(call['parallel_per_round'], 'call')} a round")
    if contract.is_number(call.get("client_ms")):
        parts.append(f"{_number(call['client_ms'])} ms a call")
    return ", ".join(parts + ([_of_request(call)] if _of_request(call) else []))


def _call_evidence(calls: List[Dict[str, Any]], what: str) -> List[Dict[str, Any]]:
    out = []
    for call in calls[:MAX_CALL_EVIDENCE]:
        op = f" ({_short(call['op'])})" if call.get("op") else ""
        entry: Dict[str, Any] = {"kind": "trace", "what": f"{what}{op}", "value": _call_words(call)}
        if contract.is_number(call.get("seen_in_traces")):
            entry["n"] = call["seen_in_traces"]
        out.append(entry)
    return out


def _by_share(calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(calls, key=lambda c: -(c["path_share_pct"] if contract.is_number(c.get("path_share_pct")) else 0))


def _time_size(calls: List[Dict[str, Any]], surfaces: Surfaces) -> Optional[Dict[str, Any]]:
    savings = [s for s in (merge_saving_ms(c, surfaces) for c in calls) if s is not None]
    ms = math.floor(sum(savings) * 10) / 10  # rounded down, so the bound of the recompute check always holds
    if not savings or ms < MIN_MS:
        return None
    return {
        "kind": contract.TIME,
        "usd_per_year": None,
        "ms_off_path": ms,
        "basis": f"the rounds merged into one; the largest group: {_call_words(_by_share(calls)[0])}",
    }


def downstream_calls(
    bundle: Dict[str, Any], index: RuleIndex, surfaces: Surfaces, scope: Scope, left_out: LeftOut
) -> List[Candidate]:
    """The G3 candidates: one for a caller and a callee whose calls meet a rule, one for a caller's storage rounds.

    Rounds can be merged only when none needs what an earlier one returned. That is a factor,
    answered in step 2.
    """
    clusters = bundle.get("clusters") or {}
    pairs: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    stores: Dict[str, List[Dict[str, Any]]] = {}
    for call in bundle.get("calls") or []:
        caller, callee = str(call.get("caller")), str(call.get("callee"))
        if scope.skip_clusters and scope.skip_clusters.search(caller):
            continue
        if call.get("storage_read"):
            stores.setdefault(caller, []).append(call)
        elif not call.get("outside_party"):  # nobody here can batch what an outside party is sent
            pairs.setdefault((caller, callee), []).append(call)

    def owner(caller: str) -> str:
        return (clusters.get(caller) or {}).get("owner") or caller

    def weak(calls: List[Dict[str, Any]]) -> Optional[str]:
        return _weak_path(sorted({str(c["surface"]) for c in calls if c.get("surface")}), surfaces, index)

    candidates = []
    for (caller, callee), calls in sorted(pairs.items()):
        serial = _by_share(
            [
                c
                for c in calls
                if _at_least(c, "rounds", index.threshold("G3.1", "min_serial_rounds"))
                and _at_least(c, "path_share_pct", index.threshold("G3.1", "min_path_share_pct"))
            ]
        )
        side = _by_share(
            [c for c in calls if _at_least(c, "parallel_per_round", index.threshold("G3.2", "min_calls_per_request"))]
        )
        size = _time_size(serial, surfaces) if serial else None
        if serial and (size is None or size["ms_off_path"] < scope.min_ms_off_path):
            left_out.add("Serial rounds that save less time than the floor of the run", f"{caller} to {callee}")
            serial, size = [], None
        # Rounds that need each other cannot be merged. The calls side by side in a round still can be folded.
        dependent = bool(side) and any(c.get("rounds_depend") is True for c in serial)
        if dependent:
            serial, size = [], None
        if not serial and not side:
            continue
        finding_id = f"g3-{caller}-{callee}"
        if not contract.ID_PATTERN.match(finding_id):
            left_out.add("Calls to a callee whose name cannot be used in an id", f"{caller} to {_short(callee)}")
            continue

        top = (serial or side)[0]
        words, asks, not_measured = [], [], []
        if serial:
            words.append(f"in {_count(top['rounds'], 'serial round')} a request")
            asks.append("Merge the rounds into one batched call.")
        if dependent:
            not_measured.append("Its serial rounds are left out: a later round uses what an earlier one returned.")
        if side:
            words.append(f"with {_count(side[0]['parallel_per_round'], 'call')} side by side in a round")
            asks.append("Fold the calls of a round into one multi-call.")
            not_measured.append("Whether the callee takes several requests in one call.")
        if any(c.get("callee_traced") is False for c in calls):
            not_measured.append("The callee has no server spans, so its side of the calls is not seen.")
        flagged = weak(serial + side)
        if flagged:
            not_measured.append(flagged)

        cited = (["G3.1"] if serial else []) + (["G3.2"] if side else [])
        finding = _base(finding_id, "G3", cited, cited[0], owner(caller))
        finding.update(
            clusters=[caller, callee],
            finding=(
                f"{caller} calls {_short(callee, 200)} {' and '.join(words)}"
                + (f", {_of_request(top)}." if _of_request(top) else ".")
            ),
            ask=" ".join(asks),
            confidence="hypothesis" if flagged else "inferred",
            evidence=_call_evidence(serial, "serial rounds")
            + _call_evidence([c for c in side if all(c is not s for s in serial)], "calls side by side"),
            not_measured=not_measured,
        )
        unsized = {
            "kind": contract.NOT_SIZED,
            "usd_per_year": None,
            "basis": "calls side by side do not lengthen the request; fewer of them save CPU on both sides",
        }
        candidates.append(Candidate(finding, size or unsized, None))

    for caller, calls in sorted(stores.items()):
        rounds = _by_share([c for c in calls if _at_least(c, "rounds", index.threshold("G3.3", "min_serial_rounds"))])
        size = _time_size(rounds, surfaces) if rounds else None
        if not rounds:
            continue
        if size is None or size["ms_off_path"] < scope.min_ms_off_path:
            left_out.add("Storage rounds that save less time than the floor of the run", caller)
            continue
        top, flagged = rounds[0], weak(rounds)
        others = len(rounds) - 1
        more = f" {others} more of its storage calls come in rounds too." if others > 1 else ""
        more = " One more of its storage calls comes in rounds too." if others == 1 else more
        finding = _base(f"g3-{caller}-callee", "G3", ["G3.3"], "G3.3", owner(caller))
        finding.update(
            clusters=[caller],
            finding=(
                f"{caller} goes to {_short(top.get('callee'), 200)} in {_count(top['rounds'], 'serial round')}"
                f" a request.{more}"
            ),
            ask="Reach the store in one round: gather the keys of the serial rounds and send them together.",
            confidence="hypothesis" if flagged else "inferred",
            evidence=_call_evidence(rounds, "storage rounds"),
            not_measured=[flagged] if flagged else [],
        )
        candidates.append(Candidate(finding, size, None))
    return candidates


# ------------------------------------------------------------------ G4


def seen_through_callers(name: str, cluster: Dict[str, Any], index: RuleIndex) -> List[Candidate]:
    """The G4 candidates for a tier with no server spans: the tracing gap, and memory when it holds the hosts.

    Both state what the evidence shows and ask for a measurement, so their rules name no factor."""
    owner = cluster.get("owner") or name
    utilization = cluster.get("utilization") or {}
    waited = rules.lowest_share(cluster.get("caller_wait_pct"))
    evidence = [{"kind": "trace", "what": f"server spans from {name}", "value": "0"}]
    if waited is not None:
        evidence.append({"kind": "trace", "what": "share of a request its callers wait on it", "value": _pct(waited)})
    tracing = _base(f"g4-{name}-tracing", "G4", ["G4.1"], "G4.1", owner)
    tracing.update(
        clusters=[name],
        finding=(
            f"{name} is seen only through its callers' spans, so its own time cannot be told from the network"
            " and the queue."
        ),
        ask=f"Add server spans to {name}.",
        confidence="measured",
        evidence=evidence,
        not_measured=[],
    )
    gap = Candidate(
        tracing, {"kind": contract.NOT_SIZED, "usd_per_year": None, "basis": "tracing work, no saving of its own"}, None
    )
    share, usd = _headroom(utilization, index)
    if not rules.hosts_hold_shard(cluster) or share is None or usd is None or share <= 0:
        return [gap]

    memory = _base(f"g4-{name}-memory", "G4", ["G4.2", "G4.5"], "G4.1", owner)
    memory.update(
        clusters=[name],
        finding=(
            f"{name} runs at {_cpu_words(utilization)}, and each host keeps a shard, so memory holds the hosts"
            " and not CPU."
        ),
        ask="Measure memory per shard before sizing anything.",
        confidence="hypothesis",
        evidence=_utilization_evidence(utilization),
        not_measured=["Memory per shard."],
        blocked_by=[tracing["id"]],
    )
    tracing["unlocks"] = [memory["id"]]
    scale = {
        "kind": contract.NOT_COUNTED,
        "usd_per_year": int(round(utilization["usd_per_year"])),
        "by_cpu_alone_usd_per_year": usd,
        "basis": "cost of the cluster a year, for scale; never added to a total",
    }
    return [gap, Candidate(memory, scale, None)]


# ------------------------------------------------------------------ the run


def _says_no_shard(cluster: Dict[str, Any]) -> bool:
    """The evidence says outright that hosts hold no shard. Saying nothing is not enough to hand a tier over."""
    return (cluster.get("utilization") or {}).get("holds_shard") is False or cluster.get("holds_shard") is False


def _under_floor(candidate: Candidate, scope: Scope) -> bool:
    size = candidate.size
    return size["kind"] in (contract.COUNTED, contract.UPPER_BOUND) and size["usd_per_year"] < scope.min_usd_per_year


def conclude(candidate: Candidate, bundle: Dict[str, Any], index: RuleIndex) -> Finding:
    """Step 2: answer every factor of the rules a candidate cites, and let the answers decide what it is.

    Only a candidate whose factors are all clear keeps its size and its timing. One with a factor
    that is not checked says what its size would be, and that figure is added up nowhere. One with
    a factor that blocks is reported with the reason and no figure.
    """
    finding = dict(candidate.finding)
    answers = factors.answers(index, finding, bundle)
    finding["factors"] = [{"factor": name, "state": a.state, "basis": a.basis} for name, a in answers.items()]
    finding["conclusion"] = contract.conclusion_of(finding["factors"])
    unsized: Dict[str, Any] = {"kind": contract.NOT_SIZED, "usd_per_year": None}
    if finding["conclusion"] == contract.APPLIES:
        finding.update(size=candidate.size, when=candidate.when)
    elif finding["conclusion"] == contract.NOT_CONCLUDED:
        waiting = [str(index.factors[n]["title"]) for n, a in answers.items() if a.state == contract.NOT_CHECKED]
        unsized["basis"] = _short(
            f"not concluded, {_count(len(waiting), 'factor')} not checked: {'; '.join(waiting)}", 600
        )
        if candidate.size["kind"] != contract.NOT_SIZED:
            unsized["if_it_applies"] = candidate.size
        finding.update(size=unsized, when=None)
    else:
        reasons = "; ".join(a.basis for a in answers.values() if a.state == contract.BLOCKS)
        unsized["basis"] = _short(f"does not apply: {reasons}", 600)
        finding.update(size=unsized, when=None, ask="Nothing to do here while that holds.")
    return finding


def deep_dive(findings: List[Finding], index: RuleIndex) -> List[Dict[str, Any]]:
    """What the evidence file did not answer, by what has to be fetched, and for which clusters.

    This is the work list of the next step: the bundle builder fetches each kind of evidence for
    the clusters named here and no others, and the same rules then run on the fuller evidence file.
    """
    wanted: Dict[str, Dict[str, Any]] = {}
    for finding in findings:
        if finding["conclusion"] != contract.NOT_CONCLUDED:
            continue  # where a factor blocks, no answer to another one changes anything
        for factor in finding["factors"]:
            if factor["state"] != contract.NOT_CHECKED:
                continue
            name = factor["factor"]
            needs = (index.factors.get(name) or {}).get("needs") or name
            entry = wanted.setdefault(needs, {"factors": {}, "clusters": set(), "calls": set(), "findings": 0})
            entry["factors"][name] = (index.factors.get(name) or {}).get("answered_by")
            entry["clusters"].add(finding["clusters"][0])
            if finding["group"] == "G3" and len(finding["clusters"]) > 1:
                entry["calls"].add(tuple(finding["clusters"][:2]))
            entry["findings"] += 1
    return [
        {
            "needs": needs,
            "answers": entry["factors"],
            "findings": entry["findings"],
            "clusters": sorted(entry["clusters"]),
            **({"calls": [list(pair) for pair in sorted(entry["calls"])]} if entry["calls"] else {}),
        }
        for needs, entry in sorted(wanted.items(), key=lambda pair: (-pair[1]["findings"], pair[0]))
    ]


def report(bundle: Dict[str, Any], index: Optional[RuleIndex] = None, scope: Scope = Scope()) -> Dict[str, Any]:
    """An analyzer's result from one evidence file: opportunities, notes, coverage, totals and the deep dive list."""
    index = index or rules.load_index()
    surfaces = _surfaces(bundle)
    left_out = LeftOut()
    not_classified = []
    clusters = bundle.get("clusters") or {}

    # Step 1: the candidates, wherever the evidence meets a rule's thresholds.
    candidates: List[Candidate] = []
    for name, cluster in sorted(clusters.items()):
        group = rules.classify(cluster, index)
        if group is None:
            not_classified.append(name)
        if scope.skip_clusters and scope.skip_clusters.search(name):
            left_out.add("Outside the scope of the run", name)
            continue
        # Where the CPU goes is worth a look wherever the cluster sits, so every profiled cluster gets these.
        found: List[Candidate] = cost_categories(name, cluster, index, surfaces)
        if group == "G2":
            found.append(latency_first(name, cluster, index, surfaces))
        elif group == "G4":
            found += seen_through_callers(name, cluster, index)
        # A tier that holds no shard is sized like any cluster the response does not wait on (G4.3).
        if group == "G1" or (group == "G4" and _says_no_shard(cluster)):
            candidate, why_not = can_run_hotter(name, cluster, group, index, surfaces)
            found += [candidate] if candidate else []
            if why_not and group == "G1":
                left_out.add(why_not, name)
        for candidate in found:
            if _under_floor(candidate, scope):
                left_out.add("Dollar findings under the floor of the run", candidate.finding["id"])
            else:
                candidates.append(candidate)
    candidates += downstream_calls(bundle, index, surfaces, scope, left_out)

    # A cluster named like another cluster and a cost category would share an id with that category's finding.
    taken = {c.finding["id"] for c in candidates if not c.finding.get("category")}
    for candidate in [c for c in candidates if c.finding.get("category") and c.finding["id"] in taken]:
        candidates.remove(candidate)
        left_out.add("Cost categories whose id belongs to another cluster's finding", candidate.finding["id"])

    # Step 2: the deep dive. Each candidate answers the factors of its rules, and the answers decide.
    findings = [conclude(candidate, bundle, index) for candidate in candidates]

    # Calls that lengthen a caller's request, and CPU on the request path, are part of a cluster's
    # latency fix: link each to the cluster's headroom, both ways. Only what applies is part of anything:
    # a ticket must not be told to wait for a finding that is open or ruled out.
    by_id = {f["id"]: f for f in findings}
    for finding in findings:
        calls_hold_the_request = finding["group"] == "G3" and contract.claim(finding)["kind"] == contract.TIME
        cpu_on_the_path = finding["group"] == "G2" and finding.get("category")
        if not calls_hold_the_request and not cpu_on_the_path:
            continue
        waits = by_id.get(f"g2-{finding['clusters'][0]}")
        if not waits or {finding["conclusion"], waits["conclusion"]} != {contract.APPLIES}:
            continue
        if len(waits["blocked_by"]) < contract.MAX_LIST:
            finding["unlocks"].append(waits["id"])
            waits["blocked_by"].append(finding["id"])

    notes = left_out.notes()
    floor = index.thresholds.get("min_traces_per_surface")
    for surface, facts in sorted(surfaces.items()):
        if floor is not None and contract.is_number(facts.get("traces")) and facts["traces"] < floor:
            notes.append(
                f"{surface}: {_count(facts['traces'], 'trace')}, and the rules ask for {_number(floor)} a surface"
            )
    return {
        "run": {"analyzer": NAME, "family": index.family, "rule_index": index.version},
        "opportunities": sorted(
            findings,
            key=lambda f: (
                f["group"],
                contract.CONCLUSIONS.index(f["conclusion"]),
                -(contract.claim(f).get("usd_per_year") or 0),
                f["id"],
            ),
        ),
        "notes": notes,
        "coverage": {
            "clusters": len(clusters),
            "classified": len(clusters) - len(not_classified),
            "not_classified": sorted(not_classified),
            "conclusions": {c: sum(1 for f in findings if f["conclusion"] == c) for c in contract.CONCLUSIONS},
        },
        "totals": rules.totals(findings),
        "deep_dive": deep_dive(findings, index),
    }
