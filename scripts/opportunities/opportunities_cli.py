#!/usr/bin/env python3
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
"""What the stations outside the backend call: the analyzers, the verifier and the scheduler.

    submit    hand over one analysis run (the evidence file and an analyzer's result)
    pending   the verifier's work list, as JSON
    verify    the verifier's verdict on one finding
    advance   run the code stations on whatever is ready
    sync      read the state of every open ticket
    summary   the latest run and the ledger in a few lines, to post where the team reads
    analyze   run the rules as code on an evidence file and write the result (runs here, no backend needed)
    score     score an analyzer's result against a frozen test set (runs here, no backend needed)

The first six talk to the backend and need only the Python standard library. The address and the
station token come from --url / --token or from OPPORTUNITY_API_URL / OPPORTUNITY_STATION_TOKEN.

    opportunities_cli.py analyze --bundle bundle.json --out result.json
    opportunities_cli.py submit --bundle bundle.json --result result.json --scope home-feed
    opportunities_cli.py pending --limit 10 > work.json
    opportunities_cli.py verify g1-ranker --run-id <run> --verdict supported --confidence 0.9 --note "..."
    opportunities_cli.py score --frozen src/tests/spec/backend/opportunities/frozen/serving_demo --result out.json
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

API = "/api/opportunities"
REPO_ROOT = Path(__file__).resolve().parents[2]


class Refused(Exception):
    pass


def call(
    args: argparse.Namespace, method: str, path: str, body: Any = None, query: Optional[Dict[str, Any]] = None
) -> Any:
    url = args.url.rstrip("/") + API + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        raise Refused("--url must be an http or https address")
    headers = {"Accept": "application/json", "X-Opportunity-Station": args.station}
    if args.token:
        headers["X-Opportunity-Station-Token"] = args.token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:  # nosec B310: scheme checked above
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as e:
        answer = e.read().decode(errors="replace")[:2000]
        try:
            parsed = json.loads(answer)
            answer = parsed.get("detail", parsed) if isinstance(parsed, dict) else parsed
        except ValueError:
            pass
        raise Refused(f"{method} {path}: {e.code}: {answer}")
    except (urllib.error.URLError, OSError) as e:
        raise Refused(f"could not reach {args.url}: {e}")


def load(path: str) -> Any:
    with open(path) as f:
        return json.load(f)


def show(value: Any) -> None:
    json.dump(value, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


# ------------------------------------------------------------------ station calls


def cmd_submit(args: argparse.Namespace) -> int:
    payload = {
        "analyzer": {"family": args.family, "version": args.analyzer_version},
        "scope": args.scope,
        "bundle": load(args.bundle),
        "result": load(args.result),
    }
    if args.run_id:
        payload["run_id"] = args.run_id
    show(call(args, "POST", "/runs", payload))
    return 0


def cmd_pending(args: argparse.Namespace) -> int:
    show(call(args, "GET", "/pending_verification", query={"limit": args.limit}))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    body = {
        "run_id": args.run_id,
        "verdict": args.verdict,
        "confidence": args.confidence,
        "note": args.note,
        "conflicts_with": args.conflicts_with,
    }
    answer = call(args, "POST", f"/{urllib.parse.quote(args.id, safe='')}/verification", body)
    print(f"{args.id}: {answer['opportunity']['status']}")
    return 0


def cmd_advance(args: argparse.Namespace) -> int:
    show(call(args, "POST", "/advance"))
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    show(call(args, "POST", "/tickets/sync"))
    return 0


def usd(value: Any) -> str:
    return "not sized" if value is None else f"${value:,.0f}/yr"


def pct(value: Any) -> str:
    return "n/a" if value is None else f"{value * 100:.0f}%"


def counted(count: int) -> str:
    return f"{count} opportunity" if count == 1 else f"{count} opportunities"


def summary_text(review: Dict[str, Any]) -> str:
    """The latest run and the ledger in a few lines. Draft and vetted dollars are never added together."""
    lines: List[str] = []
    runs = review.get("runs") or []
    if runs:
        run = runs[0]
        analyzer = run.get("analyzer") or {}
        lines += [
            f"Efficiency opportunities: run {run['run_id'][:8]} ({analyzer.get('family')} {analyzer.get('version')},"
            f" scope {run['scope']}, {run['created_at']})",
            f"  clusters covered      {run['clusters_covered']}",
            f"  findings received     {run['received']}",
            f"  dropped by the check  {run['malformed'] + run['check_failed']}"
            f"  (analyzer error rate {pct(run['analyzer_error_rate'])})",
            f"  passed the check      {run['applies']} apply, {run['not_concluded']} not concluded,"
            f" {run['does_not_apply']} do not apply",
            f"  refuted by verifier   {run['refuted']} of {run['verified']} verified",
            f"  sent to an expert     {run['to_expert']}",
            f"  cleared for a ticket  {run['cleared_for_ticket']}",
            f"  raised again          {run['raised_again']}    withdrawn {run['withdrawn']}",
        ]
        if run.get("totals_match") is False:
            lines.append("  the totals the analyzer reported do not match its own findings")
    else:
        lines.append("Efficiency opportunities: no run yet")

    totals = review["totals"]
    lines += ["", "Ledger"]
    for stage, label in (("vetted", "Vetted"), ("draft", "Draft (not vetted)"), ("done", "Fixed")):
        bucket = totals[stage]
        extra = f", {bucket['not_added']} not added to the total" if bucket["not_added"] else ""
        lines.append(f"  {label:<20}{usd(bucket['usd_per_year']):>18}  {counted(bucket['count'])}{extra}")
    realized = totals["realized"]
    if realized["count"]:
        lines.append(
            f"  {'Measured':<20}{usd(realized['usd_per_year']):>18}  realized of"
            f" {usd(realized['predicted_usd_per_year'])} predicted ({realized['count']} measured)"
        )

    for stage, label in (("vetted", "Largest vetted"), ("draft", "Largest draft, waiting for an expert")):
        rows = [r for r in review["rows"] if r["stage"] == stage and r["size_kind"] == "counted"][:5]
        if rows:
            lines += ["", label]
            lines += [f"  {usd(r['usd_per_year']):>16}  {r['id']}  ({r['owner']})" for r in rows]
    return "\n".join(lines)


def cmd_summary(args: argparse.Namespace) -> int:
    print(summary_text(call(args, "GET", "", query={"view": "program_review"})))
    return 0


# ------------------------------------------------------------------ what runs here, on the backend's own code


def _use_backend_code() -> None:
    for package in ("gprofiler", "gprofiler-dev"):
        if str(REPO_ROOT / "src" / package) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT / "src" / package))


def analyze(bundle: Any, family: str, skip_clusters: Optional[str], min_usd: float, min_ms: float) -> Dict[str, Any]:
    """The findings a family's thresholds decide from the evidence file alone. No model is called."""
    _use_backend_code()
    from backend.opportunities import analyzers, contract
    from backend.opportunities.analyzers.serving_headroom_findings import Scope

    rules_as_code = analyzers.rules_as_code(family)
    if rules_as_code is None:
        raise Refused(f"the rules of {family} do not run as code")
    problems = contract.bundle_problems(bundle)
    if problems:
        raise Refused("the evidence file cannot be used: " + "; ".join(problems[:10]))
    try:
        skip = re.compile(skip_clusters) if skip_clusters else None
    except re.error as e:
        raise Refused(f"--skip-clusters is not a regular expression: {e}")
    result: Dict[str, Any] = rules_as_code(bundle, scope=Scope(skip, min_usd, min_ms))
    return result


def cmd_analyze(args: argparse.Namespace) -> int:
    result = analyze(load(args.bundle), args.family, args.skip_clusters, args.min_usd_per_year, args.min_ms_off_path)
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
        f.write("\n")
    groups: Dict[str, int] = {}
    for finding in result["opportunities"]:
        groups[finding["group"]] = groups.get(finding["group"], 0) + 1
    found = ", ".join(f"{count} in {group}" for group, count in sorted(groups.items())) or "none"
    print(f"{args.out}: {len(result['opportunities'])} findings ({found})")
    concluded = result["coverage"]["conclusions"]
    print(
        f"  the rule applies in {concluded['applies']}, is not concluded in {concluded['not_concluded']},"
        f" does not apply in {concluded['does_not_apply']}"
    )
    for name, buckets in result["totals"].items():
        print(f"  {name}: " + ", ".join(f"{bucket} {usd(amount)}" for bucket, amount in buckets.items()))
    for note in result["notes"]:
        print(f"  note: {note}")
    if result["deep_dive"]:
        print("  to conclude the rest, the deep dive has to fetch:")
    for entry in result["deep_dive"]:
        where = f"{len(entry['clusters'])} cluster" + ("" if len(entry["clusters"]) == 1 else "s")
        print(f"    {entry['needs']}: for {where}, {entry['findings']} findings wait on it")
        for answered_by in entry["answers"].values():
            print(f"      {answered_by}")
    return 0


def _checked(family: str, version: str, bundle: Any, findings: List[Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Run findings through the same ingest and recompute check the backend runs, on a ledger in memory.

    Returns what the ingest said and, per finding id, its ledger row.
    """
    _use_backend_code()
    from backend.opportunities import ledger
    from backend.opportunities.pipeline import Pipeline
    from backend.opportunities.policy import load_policy

    policy = load_policy(None)
    book = ledger.InMemoryLedger()
    pipeline = Pipeline(book, lambda: policy)
    answer = pipeline.ingest_run(
        {
            "analyzer": {"family": family, "version": version},
            "scope": "frozen",
            "bundle": bundle,
            "result": {"opportunities": findings},
        },
        "analyzer:score",
    )
    return answer, {row["opportunity_id"]: row for row in book.list()}


def _passed(row: Optional[Dict[str, Any]]) -> bool:
    """The row's numbers and factors matched the evidence, whatever the factors add up to."""
    return bool(row) and bool(((row or {}).get("check_result") or {}).get("passed"))


def score(frozen_dir: str, result_path: Optional[str], family: str, max_error_rate: float) -> Tuple[int, str]:
    _use_backend_code()
    from backend.opportunities.ledger import AFTER_CHECK

    frozen = Path(frozen_dir)
    bundle = load(str(frozen / "bundle.json"))
    expected = load(str(frozen / "result.json"))["opportunities"]
    wrong = load(str(frozen / "wrong_findings.json"))
    lines = [f"Frozen set {frozen.name}: {len(expected)} expected findings, {len(wrong)} seeded wrong findings", ""]
    failed = False

    # 1. The check itself: every expected finding passes, every seeded wrong one is caught.
    _, rows = _checked(family, "frozen", bundle, expected)
    not_passing = sorted(f["id"] for f in expected if not _passed(rows.get(f["id"])))
    # A finding that passes lands where its factors send it, and only one whose rule applies goes on.
    misplaced = sorted(
        f["id"]
        for f in expected
        if _passed(rows.get(f["id"])) and rows[f["id"]]["status"] != AFTER_CHECK[f["conclusion"]]
    )
    escaped = []
    for seeded in wrong:
        submitted = {k: v for k, v in seeded.items() if k != "why_wrong"}
        others = [f for f in expected if f["id"] != seeded["id"]]
        _, rows = _checked(family, "frozen", bundle, others + [submitted])
        if _passed(rows.get(seeded["id"])):
            escaped.append(f"{seeded['id']} ({seeded['why_wrong']})")
    lines += [
        "The recompute check",
        f"  expected findings that pass     {len(expected) - len(not_passing)} of {len(expected)}",
        f"  seeded wrong findings caught    {len(wrong) - len(escaped)} of {len(wrong)}",
    ]
    lines += [f"    does not pass: {name}" for name in not_passing]
    lines += [f"    passes, and is not where its factors send it: {name}" for name in misplaced]
    lines += [f"    not caught: {name}" for name in escaped]
    failed |= bool(not_passing or misplaced or escaped)

    # 2. An analyzer's result on the frozen evidence.
    if result_path:
        result = load(result_path)
        reported = result.get("opportunities") if isinstance(result, dict) else None
        if not isinstance(reported, list):
            return 2, f"{result_path}: expected an object with an 'opportunities' list"
        answer, rows = _checked(family, "scored", bundle, reported)
        malformed = answer["malformed"]
        dropped = {i: r for i, r in rows.items() if r["status"] == "check_failed"}
        passing = {i: r for i, r in rows.items() if _passed(r)}
        errors = len(malformed) + len(dropped)
        error_rate = errors / len(reported) if reported else 0.0

        # The check fixes a finding's id from its group and cluster, so the same finding has the same id.
        matched = {f["id"]: passing.get(f["id"]) for f in expected}
        missed = sorted(name for name, row in matched.items() if row is None)
        extra = sorted(name for name in passing if name not in matched)
        differs = []
        for want in expected:
            row = matched[want["id"]]
            if row and (want["size"].get("kind"), want["size"].get("usd_per_year")) != (
                row["size_kind"],
                row.get("usd_per_year"),
            ):
                differs.append(
                    f"{row['opportunity_id']}: {row['size_kind']} {usd(row.get('usd_per_year'))},"
                    f" expected {want['size'].get('kind')} {usd(want['size'].get('usd_per_year'))}"
                )
            if row and row["finding"]["conclusion"] != want["conclusion"]:
                differs.append(
                    f"{row['opportunity_id']}: concluded {row['finding']['conclusion']}, expected {want['conclusion']}"
                )

        lines += [
            "",
            f"The analyzer result {result_path}",
            f"  findings reported               {len(reported)}",
            f"  not well formed                 {len(malformed)}",
            f"  dropped by the recompute check  {len(dropped)}",
            f"  analyzer error rate             {pct(error_rate)}  (limit {pct(max_error_rate)})",
            f"  expected findings found         {len(expected) - len(missed)} of {len(expected)}",
        ]
        for bad in malformed:
            lines.append(f"    not well formed {bad.get('id') or '(no id)'}: {'; '.join(bad.get('problems') or [])}")
        for opportunity_id, row in sorted(dropped.items()):
            lines.append(f"    dropped {opportunity_id}: {'; '.join(row['check_result']['problems'])}")
        lines += [f"    missed {name}" for name in missed]
        lines += [f"    differs from the expected finding, {text}" for text in sorted(differs)]
        lines += [f"    not in the expected set, passes the check, for a person to read: {name}" for name in extra]
        failed |= error_rate > max_error_rate or bool(missed)

    lines += ["", "FAILED" if failed else "PASSED"]
    return (1 if failed else 0), "\n".join(lines)


def cmd_score(args: argparse.Namespace) -> int:
    code, text = score(args.frozen, args.result, args.family, args.max_error_rate)
    print(text)
    return code


# ------------------------------------------------------------------ entry


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument("--url", default=os.environ.get("OPPORTUNITY_API_URL", "http://localhost:5000"))
    top.add_argument("--token", default=os.environ.get("OPPORTUNITY_STATION_TOKEN", ""), help="the station token")
    top.add_argument("--station", default="cli", help="the name this caller gets in the history")
    top.add_argument("--timeout", type=float, default=60.0)
    commands = top.add_subparsers(dest="command", required=True)

    submit = commands.add_parser("submit", help="hand over one analysis run")
    submit.add_argument("--bundle", required=True, help="the evidence file")
    submit.add_argument("--result", required=True, help="the analyzer's result: opportunities, notes, coverage, totals")
    submit.add_argument("--family", default="serving-headroom")
    submit.add_argument("--analyzer-version", default="unversioned")
    submit.add_argument("--scope", default="all", help="what the run covered; runs of one scope replace each other")
    submit.add_argument("--run-id", help="a UUID; sending the same run twice is then refused")
    submit.set_defaults(run=cmd_submit)

    pending = commands.add_parser("pending", help="the verifier's work list")
    pending.add_argument("--limit", type=int, default=20)
    pending.set_defaults(run=cmd_pending)

    verify = commands.add_parser("verify", help="the verifier's verdict on one finding")
    verify.add_argument("id")
    verify.add_argument("--run-id", required=True, help="the run the verdict was formed on (last_run_id)")
    verify.add_argument("--verdict", required=True, choices=["supported", "conflicting", "refuted"])
    verify.add_argument("--confidence", required=True, type=float, help="0 to 1")
    verify.add_argument("--note", required=True, help="what was checked and what was found")
    verify.add_argument("--conflicts-with", nargs="*", default=[], help="ids of findings this one disagrees with")
    verify.set_defaults(run=cmd_verify)

    commands.add_parser("advance", help="run the code stations").set_defaults(run=cmd_advance)
    commands.add_parser("sync", help="read ticket states").set_defaults(run=cmd_sync)
    commands.add_parser("summary", help="the latest run and the ledger in a few lines").set_defaults(run=cmd_summary)

    analyzed = commands.add_parser("analyze", help="run the rules as code on an evidence file")
    analyzed.add_argument("--bundle", required=True, help="the evidence file")
    analyzed.add_argument("--out", required=True, help="where to write the result, to hand over with submit")
    analyzed.add_argument("--family", default="serving-headroom")
    analyzed.add_argument("--skip-clusters", help="a regular expression; clusters whose name matches get no finding")
    analyzed.add_argument("--min-usd-per-year", type=float, default=0, help="leave out dollar findings under this")
    analyzed.add_argument("--min-ms-off-path", type=float, default=0, help="leave out time findings under this")
    analyzed.set_defaults(run=cmd_analyze)

    scored = commands.add_parser("score", help="score an analyzer against a frozen test set")
    scored.add_argument(
        "--frozen", required=True, help="a directory with bundle.json, result.json, wrong_findings.json"
    )
    scored.add_argument("--result", help="what the analyzer reported from the frozen bundle.json")
    scored.add_argument("--family", default="serving-headroom")
    scored.add_argument("--max-error-rate", type=float, default=0.1, help="share of findings the check may drop")
    scored.set_defaults(run=cmd_score)
    return top


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.run(args)
    except Refused as e:
        print(e, file=sys.stderr)
        return 1
    except (OSError, ValueError) as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
