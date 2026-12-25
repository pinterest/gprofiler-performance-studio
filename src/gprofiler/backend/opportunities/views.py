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
"""What each reader sees. All of it is read from the same ledger rows; nothing here writes.

    program review   efficiency leaders   what exists, ranked by dollars, vetted and draft totals apart
    vetting queue    efficiency experts   what waits for a verdict, and what the checks threw out
    my services      project owners       vetted opportunities and tickets for their own services
    verifier         the verifier agent   checked findings, with the evidence and the other analyzers' findings

A row reaches a person only after the recompute check passed (R4), so ``proposed`` and
``check_failed`` rows never appear with a dollar figure in the first three.

A row whose rule is not concluded, or does not apply, is shown to leaders in a list of its own,
with the factors behind it. It carries no size, so it is in no total and no roll-up.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from backend.opportunities import analyzers, contract, ledger, scorecard
from backend.opportunities.policy import Policy

# Where a row stands for a reader, from its status.
PENDING, DRAFT, VETTED, DONE, CLOSED, DROPPED = "pending", "draft", "vetted", "done", "closed", "dropped"
OPEN, NOT_APPLICABLE = "not_concluded", "does_not_apply"
STAGE = {
    ledger.PROPOSED: PENDING,  # numbers not recomputed yet
    ledger.NOT_CONCLUDED: OPEN,  # a factor of its rules is not checked: waits for evidence, not for a person
    ledger.DOES_NOT_APPLY: NOT_APPLICABLE,  # a factor blocks the rule: looked at, nothing to do
    ledger.CHECKED: DRAFT,  # no expert has vetted it: carries the draft label
    ledger.VERIFIED: DRAFT,
    ledger.GATED: DRAFT,
    ledger.ACCEPTED: VETTED,  # accepted by an expert, or cleared on its rules' record
    ledger.TICKETED: VETTED,
    ledger.FIXED: DONE,
    ledger.MEASURED: DONE,
    ledger.REJECTED: CLOSED,
    ledger.DECLINED: CLOSED,
    ledger.WITHDRAWN: CLOSED,
    ledger.CHECK_FAILED: DROPPED,
    ledger.REFUTED: DROPPED,
}

PROGRAM_REVIEW = (DRAFT, VETTED, DONE)
OWNER_STATUSES = (ledger.ACCEPTED, ledger.TICKETED, ledger.DECLINED, ledger.FIXED, ledger.MEASURED)
RUN_EVENTS = (
    ledger.EV_PROPOSED,
    ledger.EV_RERAISED,
    ledger.EV_REOPENED,
    ledger.EV_WITHDRAWN,
    ledger.EV_CHECKED,
    ledger.EV_CHECK_FAILED,
    ledger.EV_VERDICT_PREFIX + contract.SUPPORTED,
    ledger.EV_VERDICT_PREFIX + contract.CONFLICTING,
    ledger.EV_VERDICT_PREFIX + contract.REFUTED,
    ledger.EV_GATED,
    ledger.EV_CLEARED,
    ledger.EV_DROPPED,
)
MAX_CALLS = 50


def _json(value: Any) -> Any:
    if isinstance(value, datetime):
        return ledger.iso(value)
    if isinstance(value, dict):
        return {k: _json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json(v) for v in value]
    return value


def kind(row: Dict[str, Any]) -> Dict[str, Any]:
    """What kind of opportunity this is, the same for every service: the rule it rests on, and its cost category.

    A finding lists every rule that contributed. The one it rests on is the first that belongs to its
    own group, so each finding counts under one kind and the kinds can be added up.
    """
    analyzer = analyzers.by_name(row["analyzer"])
    group = row["group_name"]
    rule = next((r for r in row["rules"] if r.split(".", 1)[0] == group), None)
    category = (row.get("finding") or {}).get("category")
    index = analyzer.index if analyzer else None
    return {
        "group": group,
        "rule": rule,
        "rule_title": ((index.rules.get(rule) or {}).get("title") if index and rule else None),
        "category": category,
        "category_title": (index.cost_categories.get(category) if index and category else None),
    }


def conclusion_of(row: Dict[str, Any]) -> str:
    """Whether the rule applies, going by the finding's factors. A row from before findings carried factors applies."""
    return row["finding"].get("conclusion") or contract.APPLIES


def factors_of(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The finding's answer to each factor of its rules, with the factor's title and the evidence that answers it."""
    analyzer = analyzers.by_name(row["analyzer"])
    known = analyzer.index.factors if analyzer else {}
    out = []
    for answer in row["finding"].get("factors") or []:
        about = known.get(answer.get("factor")) or {}
        out.append(
            {
                "factor": answer.get("factor"),
                "title": about.get("title") or answer.get("factor"),
                "state": answer.get("state"),
                "basis": answer.get("basis"),
                "answered_by": about.get("answered_by"),
                "needs": about.get("needs") or answer.get("factor"),
            }
        )
    return out


def by_factor(rows: List[Dict[str, Any]], state: str) -> List[Dict[str, Any]]:
    """The factors that hold rows where they are, most rows first: how many findings, on how many clusters.

    With ``not_checked`` it is the work list of the deep dive: what evidence to fetch, and how much it would settle.
    """
    found: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        for factor in factors_of(row):
            if factor["state"] != state:
                continue
            entry = found.setdefault(
                factor["factor"],
                {
                    **{k: factor[k] for k in ("factor", "title", "answered_by", "needs")},
                    "findings": 0,
                    "clusters": set(),
                },
            )
            entry["findings"] += 1
            entry["clusters"].add(contract.acting_cluster(row["finding"]))
    ranked = sorted(found.values(), key=lambda entry: (-entry["findings"], entry["factor"]))
    return [{**entry, "clusters": len(entry["clusters"])} for entry in ranked]


def public(row: Dict[str, Any]) -> Dict[str, Any]:
    """A ledger row as the API returns it."""
    out = _json(row)
    analyzer = analyzers.by_name(row["analyzer"])
    recomputed = (row.get("check_result") or {}).get("recomputed") or {}
    expert, gate = row.get("expert") or {}, row.get("gate") or {}
    out["id"] = row["opportunity_id"]
    out["stage"] = STAGE[row["status"]]
    out["conclusion"] = conclusion_of(row)
    out["factors"] = factors_of(row)
    # The size it would have once its open factors are clear. For the one finding only: it is added up nowhere.
    out["if_it_applies"] = (row["finding"].get("size") or {}).get("if_it_applies")
    out["group_title"] = analyzer.title if analyzer else row["group_name"]
    out["kind"] = kind(row)
    if expert.get("verdict") == ledger.ACCEPTED:
        out["vetted_by"] = "expert"
    elif gate.get("route") == "ticket" and STAGE[row["status"]] in (VETTED, DONE):
        out["vetted_by"] = "rule record"
    else:
        out["vetted_by"] = None
    out["awaits_sample_review"] = (
        row["status"] in (ledger.ACCEPTED, ledger.TICKETED) and bool(gate.get("sample")) and not expert
    )
    # What a reader with their own prices needs to reprice the size.
    out["pricing"] = {
        "cluster_usd_per_year": recomputed.get("cluster_usd_per_year"),
        "hosts": recomputed.get("hosts"),
        "instance_types": recomputed.get("instance_types") or [],
    }
    out["stand_in_profile"] = bool(recomputed.get("stand_in_profile"))
    return out


def totals(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Dollars a year by stage. Only counted sizes are added; upper bounds and scale figures never are."""
    out: Dict[str, Any] = {
        stage: {"usd_per_year": 0, "count": 0, "by_when": {}, "not_added": 0} for stage in (DRAFT, VETTED, DONE)
    }
    out["realized"] = {"usd_per_year": 0, "predicted_usd_per_year": 0, "count": 0}
    for row in rows:
        stage = STAGE[row["status"]]
        if stage not in PROGRAM_REVIEW:
            continue
        bucket = out[stage]
        bucket["count"] += 1
        if row["size_kind"] == contract.COUNTED and row.get("usd_per_year") is not None:
            bucket["usd_per_year"] += row["usd_per_year"]
            when = row["finding"].get("when") or "unspecified"
            bucket["by_when"][when] = bucket["by_when"].get(when, 0) + row["usd_per_year"]
        else:
            bucket["not_added"] += 1
        outcome = row.get("outcome") or {}
        if row["status"] == ledger.MEASURED and outcome.get("predicted_usd_per_year") is not None:
            out["realized"]["count"] += 1
            out["realized"]["usd_per_year"] += outcome.get("realized_usd_per_year") or 0
            out["realized"]["predicted_usd_per_year"] += outcome["predicted_usd_per_year"]
    return out


def run_summary(book: ledger.Ledger, run: Dict[str, Any]) -> Dict[str, Any]:
    """One run in numbers: what came in, what the checks and the verifier threw out."""
    meta = run.get("result_meta") or {}
    counts: Dict[str, int] = {}
    concluded = {c: 0 for c in contract.CONCLUSIONS}
    for event in book.find_events(RUN_EVENTS, run_id=run["run_id"]):
        counts[event["event"]] = counts.get(event["event"], 0) + 1
        if event["event"] == ledger.EV_CHECKED:
            # An event from before findings carried factors says nothing, and the rule applied.
            said = (event.get("detail") or {}).get("conclusion") or contract.APPLIES
            concluded[said] = concluded.get(said, 0) + 1
    received, malformed = meta.get("received", 0), len(meta.get("malformed") or [])
    check_failed = counts.get(ledger.EV_CHECK_FAILED, 0)
    refuted = counts.get(ledger.EV_VERDICT_PREFIX + contract.REFUTED, 0)
    verified = sum(counts.get(ledger.EV_VERDICT_PREFIX + v, 0) for v in contract.VERDICTS)
    totals_check = meta.get("totals_check")
    return {
        "run_id": run["run_id"],
        "scope": run["scope"],
        "analyzer": run.get("analyzers") or {},
        "submitted_by": run.get("submitted_by"),
        "created_at": ledger.iso(run["created_at"]),
        "clusters_covered": len(meta.get("covered_clusters") or []),
        "received": received,
        "malformed": malformed,
        "check_failed": check_failed,
        "checked": counts.get(ledger.EV_CHECKED, 0),
        # What passed the check, by what its factors add up to. Only the first goes on to be vetted.
        "applies": concluded[contract.APPLIES],
        "not_concluded": concluded[contract.NOT_CONCLUDED],
        "does_not_apply": concluded[contract.DOES_NOT_APPLY],
        "raised_again": counts.get(ledger.EV_RERAISED, 0) + counts.get(ledger.EV_REOPENED, 0),
        "withdrawn": counts.get(ledger.EV_WITHDRAWN, 0),
        # An analyzer error is an output that was not well formed, or whose numbers did not match the evidence.
        "analyzer_error_rate": round((malformed + check_failed) / received, 3) if received else None,
        "verified": verified,
        "refuted": refuted,
        "verifier_refute_rate": round(refuted / verified, 3) if verified else None,
        "to_expert": counts.get(ledger.EV_GATED, 0),
        "cleared_for_ticket": counts.get(ledger.EV_CLEARED, 0),
        "totals_match": totals_check.get("matches") if totals_check else None,
    }


def runs(book: ledger.Ledger, limit: int = 20) -> List[Dict[str, Any]]:
    return [run_summary(book, run) for run in book.list_runs(limit)]


def program_review(book: ledger.Ledger) -> Dict[str, Any]:
    rows = book.list()
    shown = sorted((r for r in rows if STAGE[r["status"]] in PROGRAM_REVIEW), key=ledger.rank_key)
    # What waits for evidence, the ones that would be largest first so the deep dive starts with them.
    # The figure orders the list and is shown with the one finding; it is added up nowhere.
    waiting = sorted(
        (r for r in rows if r["status"] == ledger.NOT_CONCLUDED),
        key=lambda r: (
            ledger.size_rank(contract.claim(r["finding"])),
            -(contract.claim(r["finding"]).get("usd_per_year") or 0),
            r["opportunity_id"],
        ),
    )
    ruled_out = sorted((r for r in rows if r["status"] == ledger.DOES_NOT_APPLY), key=lambda r: r["opportunity_id"])
    by_status: Dict[str, int] = {}
    for row in rows:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
    return {
        "rows": [public(r) for r in shown],
        "not_concluded": {
            "rows": [public(r) for r in waiting],
            "waiting_on": by_factor(waiting, contract.NOT_CHECKED),
        },
        "does_not_apply": {
            "rows": [public(r) for r in ruled_out],
            "blocked_by": by_factor(ruled_out, contract.BLOCKS),
        },
        "totals": totals(rows),
        "by_status": by_status,
        "runs": runs(book, 5),
    }


def vetting(book: ledger.Ledger) -> Dict[str, Any]:
    rows = book.list()
    queue = sorted((r for r in rows if r["status"] == ledger.GATED), key=ledger.rank_key)
    sample = sorted((r for r in rows if public(r)["awaits_sample_review"]), key=ledger.rank_key)
    dropped = sorted((r for r in rows if STAGE[r["status"]] == DROPPED), key=lambda r: r["updated_at"], reverse=True)
    decided = sorted((r for r in rows if r.get("expert")), key=lambda r: r["expert"].get("at") or "", reverse=True)
    return {
        "queue": [public(r) for r in queue],
        "sample": [public(r) for r in sample],
        "dropped": [public(r) for r in dropped[:50]],
        "decided": [public(r) for r in decided[:25]],
        "waiting_for_verifier": sum(1 for r in rows if r["status"] == ledger.CHECKED),
    }


def my_services(book: ledger.Ledger, owner: Optional[str]) -> Dict[str, Any]:
    rows = book.list(OWNER_STATUSES)
    owners: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        entry = owners.setdefault(row["owner"], {"owner": row["owner"], "open": 0, "total": 0})
        entry["total"] += 1
        entry["open"] += row["status"] in (ledger.ACCEPTED, ledger.TICKETED)
    mine = sorted((r for r in rows if owner is None or r["owner"] == owner), key=ledger.rank_key)
    return {
        "owner": owner,
        "owners": sorted(owners.values(), key=lambda o: o["owner"]),
        "rows": [public(r) for r in mine],
    }


def _sibling(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["opportunity_id"],
        "analyzer": row["analyzer"],
        "group": row["group_name"],
        "clusters": row["clusters"],
        "status": row["status"],
        "conclusion": conclusion_of(row),
        "finding": row["finding"]["finding"],
        "size": row["finding"]["size"],
        "when": row["finding"].get("when"),
        "claim": row["finding"]["confidence"],
        "verdict": (row.get("verification") or {}).get("verdict"),
    }


def context(row: Dict[str, Any], run: Optional[Dict[str, Any]], all_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What a reader needs next to a finding: the evidence for its clusters and what else was found there."""
    bundle = (run or {}).get("bundle") or {}
    meta = (run or {}).get("result_meta") or {}
    names = set(row["clusters"])
    calls = [c for c in bundle.get("calls") or [] if c.get("caller") in names or c.get("callee") in names]
    # Every finding on the same clusters, from any analyzer and in any state: where analyzers agree
    # or disagree is read from these.
    siblings = [
        _sibling(other)
        for other in all_rows
        if other["opportunity_id"] != row["opportunity_id"] and names & set(other["clusters"])
    ]
    return {
        "run": {
            "run_id": row["last_run_id"],
            "scope": (run or {}).get("scope"),
            "created_at": ledger.iso((run or {}).get("created_at")),
            "windows": bundle.get("windows") or {},
            "surfaces": bundle.get("surfaces") or [],
            "notes": meta.get("notes") or [],
            "coverage": meta.get("coverage") or {},
        },
        "clusters": {name: (bundle.get("clusters") or {}).get(name) for name in row["clusters"]},
        "calls": calls[:MAX_CALLS],
        "calls_left_out": max(0, len(calls) - MAX_CALLS),
        "siblings": siblings,
    }


def _rules(row: Dict[str, Any], policy: Optional[Policy]) -> List[Dict[str, Any]]:
    analyzer = analyzers.by_name(row["analyzer"])
    family = ledger.family_of(row)
    out = []
    for rule_id in row["rules"]:
        rule = (analyzer.index.rules.get(rule_id) if analyzer else None) or {}
        entry = {
            "id": rule_id,
            "title": rule.get("title", ""),
            "thresholds": rule.get("thresholds") or {},
            "factors": rule.get("factors") or [],
        }
        if policy is not None:
            rule_policy = policy.rule(family, rule_id)
            entry.update(status=rule_policy.status, level=rule_policy.level, vetted_by=rule_policy.vetted_by)
        out.append(entry)
    return out


def detail(book: ledger.Ledger, policy: Optional[Policy], opportunity_id: str) -> Optional[Dict[str, Any]]:
    row = book.get(opportunity_id)
    if row is None:
        return None
    return {
        "opportunity": public(row),
        "rules": _rules(row, policy),
        "events": _json(book.events(opportunity_id)),
        "context": context(row, book.get_run(row["last_run_id"]), book.list()),
    }


def pending_verification(book: ledger.Ledger, policy: Optional[Policy], limit: int = 20) -> Dict[str, Any]:
    """What the verifier agent works from: each checked finding, its evidence and its neighbours."""
    all_rows = book.list()
    waiting = sorted((r for r in all_rows if r["status"] == ledger.CHECKED), key=ledger.rank_key)
    run_cache: Dict[str, Optional[Dict[str, Any]]] = {}
    pending = []
    for row in waiting[:limit]:
        if row["last_run_id"] not in run_cache:
            run_cache[row["last_run_id"]] = book.get_run(row["last_run_id"])
        pending.append(
            {
                "opportunity": public(row),
                "rules": _rules(row, policy),
                "context": context(row, run_cache[row["last_run_id"]], all_rows),
            }
        )
    return {"pending": pending, "remaining": max(0, len(waiting) - limit)}


def rule_titles() -> Dict[scorecard.RuleKey, str]:
    titles: Dict[scorecard.RuleKey, str] = {}
    for family, groups in analyzers.registry().items():
        for analyzer in groups.values():
            for rule_id, rule in analyzer.index.rules.items():
                titles[(family, rule_id)] = rule.get("title", "")
    return titles


def rules(book: ledger.Ledger, policy: Policy) -> List[Dict[str, Any]]:
    return scorecard.scorecard(scorecard.load_records(book), policy, rule_titles())
