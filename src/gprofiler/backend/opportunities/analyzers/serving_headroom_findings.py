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
"""The serving headroom rules as code: the findings the thresholds decide from the evidence file alone.

An analyzer is a skill run by an agent, or code. This is the code one. It reports a finding wherever
the numbers in the evidence file meet a rule's thresholds:

    G1  a cluster the response does not wait on, sized by the headroom formula
    G2  a cluster the response waits on, with the cost category most of its CPU goes to
    G3  serial rounds, many calls side by side, and storage rounds, from the call groups
    G4  a tier seen only through its callers: the tracing gap, and the memory that holds its hosts

It reads no flame graph and no autoscaler history. The rules that take judgement (why a cluster runs
cold, whether its own work would queue, which frames to fix) are left to an agent or a person, and a
finding says in ``not_measured`` what was not looked at. Its claim is ``inferred`` unless the finding
only states what was measured.

The result goes through the same ingest and recompute check as any analyzer's. The names and
operations in a finding's text come from traces; they are written out as data and never acted on.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, NamedTuple, Optional, Pattern, Tuple

from backend.opportunities import contract
from backend.opportunities.analyzers import serving_headroom as rules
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


def _profile_words(profile: Dict[str, Any]) -> str:
    """Whose profile it is: one from canary, or from another cluster, stands in for prod."""
    env = profile.get("env")
    if env == "prod":
        return "its own prod profile"
    if profile.get("stands_in") and profile.get("service"):
        return f"the profile of {_short(profile['service'])}, which stands in for it,"
    return f"a {_short(env, 30)} profile, which stands in for prod," if env else "a profile of unknown origin"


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


def _full(utilization: Dict[str, Any], index: RuleIndex) -> List[str]:
    """What is so full that removing hosts frees nothing (G1.4)."""
    limits = (("mem_p95_pct", "memory", "max_mem_p95_pct"), ("disk_p95_pct", "disk", "max_disk_p95_pct"))
    return [
        f"{label} at {_pct(utilization[field])} p95"
        for field, label, threshold in limits
        if contract.is_number(utilization.get(field)) and utilization[field] >= index.threshold("G1.4", threshold)
    ]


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
) -> Tuple[Optional[Finding], Optional[str]]:
    """The G1 finding for a cluster the response does not wait on, or why there is none.

    ``group`` is where the evidence puts the cluster: G1, or G4 for a tier handed over by G4.3.
    """
    utilization = cluster.get("utilization") or {}
    share, usd = _headroom(utilization, index)
    if share is None or usd is None:
        return None, "Off the request path, with no CPU utilization or cost in the evidence, so not sized"
    if _full(utilization, index):
        return None, "Off the request path, and held by memory or disk, so hosts cannot come out"
    if share <= 0 or usd < 1:
        return None, "Off the request path, and already at the CPU target"

    shares = _shares(cluster)
    off_path = not shares or shares[0][1] < index.threshold("G1.1", "max_path_share_pct")
    classified_by = "G4.3" if group == "G4" else "G1.1" if off_path else "G1.2"
    shard = rules.hosts_hold_shard(cluster)
    unmeasured = [
        label
        for field, label in (("mem_p95_pct", "memory"), ("disk_p95_pct", "disk"))
        if not contract.is_number(utilization.get(field))
    ]

    # What has to be looked at before a host comes out. With none of these, the change can start now.
    first = []
    if shard:
        first.append("whether replicas can go per shard, since each host holds one")
    if cluster.get("traced") == "client_spans_only":
        first.append("the latency its callers see with fewer hosts, since it is seen only through them")
    if cluster.get("tier_role") == "fan_out_root" and rules.network_optimized(utilization.get("instance_types")):
        first.append("network throughput per host, since it is a fan-out root on network-optimized hosts")
    if unmeasured:
        first.append(f"{' and '.join(unmeasured)} use, which the evidence does not have")

    low, high = index.threshold("G1.5", "step_pct_low"), index.threshold("G1.5", "step_pct_high")
    steps = (
        f"raise the autoscaler CPU target, or lower the minimum host count, in steps of {_number(low)} to"
        f" {_number(high)} percent, and watch p99 latency and success rate at each step"
    )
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

    not_measured = ["Whether its own work would queue with fewer hosts (G1.3) was not checked."]
    if not cluster.get("load_test"):
        not_measured.append("No load test past the current CPU target.")
    if not cluster.get("autoscaler"):
        not_measured.append("Autoscaler settings are not in the evidence, so why it runs cold (G1.5) is not known.")
    if utilization.get("holds_shard") is None and cluster.get("holds_shard") is None:
        not_measured.append("The evidence does not say whether its hosts hold a shard.")
    weak = _weak_path([s for s, _ in shares], surfaces, index)
    if weak:
        not_measured.append(weak)

    cited = [classified_by] + (["G1.4"] if shard or unmeasured else []) + ["G1.6"]
    finding = _base(f"g1-{name}", "G1", cited, classified_by, cluster.get("owner") or name)
    finding.update(
        clusters=[name],
        finding=words,
        ask=(f"First check {'; and '.join(first)}. Then {steps}." if first else f"{steps[0].upper()}{steps[1:]}."),
        when="after_check" if first else "now",
        size={
            # Hosts that hold a shard can go only as replicas, so the figure is the most a fix could touch.
            "kind": contract.UPPER_BOUND if shard else contract.COUNTED,
            "usd_per_year": usd,
            "basis": _headroom_basis(share, utilization, index),
        },
        confidence="hypothesis" if weak else "inferred",
        evidence=evidence,
        not_measured=not_measured,
    )
    return finding, None


# ------------------------------------------------------------------ G2


def latency_first(name: str, cluster: Dict[str, Any], index: RuleIndex, surfaces: Surfaces) -> Finding:
    """The G2 finding for a cluster the response waits on."""
    utilization, profile = cluster.get("utilization") or {}, cluster.get("profile") or {}
    floor = index.threshold("G2.2", "min_category_cpu_pct")
    categories = sorted(
        (
            (category, share)
            for category, share in (profile.get("cpu_by_category_pct") or {}).items()
            if category in index.cost_categories and contract.is_number(share) and share >= floor
        ),
        key=lambda pair: (-pair[1], pair[0]),
    )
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
        if env != "prod":
            not_measured.append("What the prod cluster's own profile shows: the profile here stands in for it.")
        if contract.is_number(profile.get("unresolved_pct")) and profile["unresolved_pct"] > 0:
            not_measured.append(
                f"{_pct(profile['unresolved_pct'])} of the profile has no frame names, so the shares are lower bounds."
            )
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
    full = _full(utilization, index)
    size: Dict[str, Any] = {"kind": contract.NOT_SIZED, "usd_per_year": None}
    if share is None or usd is None:
        size["basis"] = "the evidence has no CPU utilization or cost for it"
    elif share <= 0 or usd < 1:
        size["basis"] = f"runs at or over the CPU target, at {_cpu_words(utilization)}"
    elif full:
        size["basis"] = f"{' and '.join(full)}: hosts cannot come out on CPU alone"
    else:
        size = {"kind": contract.COUNTED, "usd_per_year": usd, "basis": _headroom_basis(share, utilization, index)}

    cited = ["G2.2", "G2.7"] if categories else ["G2.1", "G2.7"]
    finding = _base(f"g2-{name}", "G2", cited, "G1.1", cluster.get("owner") or name)
    finding.update(
        clusters=[name],
        finding=words,
        ask=ask,
        when="after_latency_fix",
        size=size,
        # Path share and CPU by category are measured. Without a prod profile the finding leans on a stand-in.
        confidence="hypothesis" if weak else "measured" if categories and env == "prod" else "inferred",
        evidence=evidence,
        not_measured=not_measured,
    )
    if categories:
        finding["category"] = categories[0][0]
    return finding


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
) -> List[Finding]:
    """The G3 findings: one for a caller and a callee whose calls meet a rule, one for a caller's storage rounds."""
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

    findings = []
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
            not_measured.append("Whether a later round needs the result of an earlier one.")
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
            when=None,
            size=size
            or {
                "kind": contract.NOT_SIZED,
                "usd_per_year": None,
                "basis": "calls side by side do not lengthen the request; fewer of them save CPU on both sides",
            },
            confidence="hypothesis" if flagged else "inferred",
            evidence=_call_evidence(serial, "serial rounds")
            + _call_evidence([c for c in side if all(c is not s for s in serial)], "calls side by side"),
            not_measured=not_measured,
        )
        findings.append(finding)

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
            when=None,
            size=size,
            confidence="hypothesis" if flagged else "inferred",
            evidence=_call_evidence(rounds, "storage rounds"),
            not_measured=["Whether a later round needs the result of an earlier one."] + ([flagged] if flagged else []),
        )
        findings.append(finding)
    return findings


# ------------------------------------------------------------------ G4


def seen_through_callers(name: str, cluster: Dict[str, Any], index: RuleIndex) -> List[Finding]:
    """The G4 findings for a tier with no server spans: the tracing gap, and memory when it holds the hosts."""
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
        when=None,
        size={"kind": contract.NOT_SIZED, "usd_per_year": None, "basis": "tracing work, no saving of its own"},
        confidence="measured",
        evidence=evidence,
        not_measured=[],
    )
    share, usd = _headroom(utilization, index)
    if not rules.hosts_hold_shard(cluster) or share is None or usd is None or share <= 0:
        return [tracing]

    memory = _base(f"g4-{name}-memory", "G4", ["G4.2", "G4.5"], "G4.1", owner)
    memory.update(
        clusters=[name],
        finding=(
            f"{name} runs at {_cpu_words(utilization)}, and each host keeps a shard, so memory holds the hosts"
            " and not CPU."
        ),
        ask="Measure memory per shard before sizing anything.",
        when=None,
        size={
            "kind": contract.NOT_COUNTED,
            "usd_per_year": int(round(utilization["usd_per_year"])),
            "by_cpu_alone_usd_per_year": usd,
            "basis": "cost of the cluster a year, for scale; never added to a total",
        },
        confidence="hypothesis",
        evidence=_utilization_evidence(utilization),
        not_measured=["Memory per shard."],
        blocked_by=[tracing["id"]],
    )
    tracing["unlocks"] = [memory["id"]]
    return [tracing, memory]


# ------------------------------------------------------------------ the run


def _says_no_shard(cluster: Dict[str, Any]) -> bool:
    """The evidence says outright that hosts hold no shard. Saying nothing is not enough to hand a tier over."""
    return (cluster.get("utilization") or {}).get("holds_shard") is False or cluster.get("holds_shard") is False


def _under_floor(finding: Finding, scope: Scope) -> bool:
    size = finding["size"]
    return size["kind"] in (contract.COUNTED, contract.UPPER_BOUND) and size["usd_per_year"] < scope.min_usd_per_year


def report(bundle: Dict[str, Any], index: Optional[RuleIndex] = None, scope: Scope = Scope()) -> Dict[str, Any]:
    """An analyzer's result from one evidence file: opportunities, notes, coverage and totals."""
    index = index or rules.load_index()
    surfaces = _surfaces(bundle)
    left_out = LeftOut()
    findings: List[Finding] = []
    not_classified = []
    clusters = bundle.get("clusters") or {}
    for name, cluster in sorted(clusters.items()):
        group = rules.classify(cluster, index)
        if group is None:
            not_classified.append(name)
        if scope.skip_clusters and scope.skip_clusters.search(name):
            left_out.add("Outside the scope of the run", name)
            continue
        found: List[Finding] = []
        if group == "G2":
            found = [latency_first(name, cluster, index, surfaces)]
        elif group == "G4":
            found = seen_through_callers(name, cluster, index)
        # A tier that holds no shard is sized like any cluster the response does not wait on (G4.3).
        if group == "G1" or (group == "G4" and _says_no_shard(cluster)):
            finding, why_not = can_run_hotter(name, cluster, group, index, surfaces)
            found += [finding] if finding else []
            if why_not and group == "G1":
                left_out.add(why_not, name)
        for finding in found:
            if _under_floor(finding, scope):
                left_out.add("Dollar findings under the floor of the run", finding["id"])
            else:
                findings.append(finding)
    findings += downstream_calls(bundle, index, surfaces, scope, left_out)

    # Calls that lengthen a caller's request are part of its latency fix: link the two both ways.
    by_id = {f["id"]: f for f in findings}
    for finding in findings:
        if finding["group"] != "G3" or finding["size"]["kind"] != contract.TIME:
            continue
        waits = by_id.get(f"g2-{finding['clusters'][0]}")
        if waits and len(waits["blocked_by"]) < contract.MAX_LIST:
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
        "opportunities": sorted(findings, key=lambda f: (f["group"], -(f["size"].get("usd_per_year") or 0), f["id"])),
        "notes": notes,
        "coverage": {
            "clusters": len(clusters),
            "classified": len(clusters) - len(not_classified),
            "not_classified": sorted(not_classified),
        },
        "totals": rules.totals(findings),
    }
