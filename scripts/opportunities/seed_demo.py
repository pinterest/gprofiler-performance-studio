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
"""Fill a local backend with the synthetic demo, so every opportunity page has something on it.

For local development only. It plays every role through the API: the analyzer, the verifier, an
expert, a leader, an owner and the scheduler. The evidence is the frozen test set, a made-up
serving stack. Run it once against an empty ledger, with the stand-in ticket system running and
the backend pointed at it (see docs/EFFICIENCY_OPPORTUNITIES.md, "Try it locally"):

    python3 scripts/opportunities/dev_ticket_server.py --port 8089 &
    python3 scripts/opportunities/seed_demo.py --url http://localhost:5000 --tickets-url http://127.0.0.1:8089

It needs people to be named by the request (OPPORTUNITY_USER_HEADER unset), as on a laptop.
"""

import argparse
import copy
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

import opportunities_cli as cli

FROZEN = Path(__file__).resolve().parents[2] / "src/tests/spec/backend/opportunities/frozen/serving_demo"
FAMILY = "serving-headroom"

# What the verifier says about each finding whose rule applies: verdict, confidence, note. A finding
# that is not concluded or does not apply never reaches the verifier.
VERIFIER = {
    "g1-ranker": ("supported", 0.93, "CPU and cost match the evidence. The profile is prod and from this week."),
    "g1-notif-worker": ("supported", 0.85, "On the request path, and 91% of its time there is spent waiting on calls."),
    "g1-kv-cache": (
        "supported",
        0.6,
        "A quarter of its hosts are spare replicas by the owner's count, which nothing else in the evidence confirms.",
    ),
    "g2-feed-api": ("supported", 0.88, "38% of the home request; the headroom holds once the fan-out is merged."),
    "g2-search-root": ("supported", 0.82, "The numbers match. The saving is small next to the cluster cost."),
    "g2-feed-api-serde": (
        "supported",
        0.86,
        "21% of the CPU is in serialization, in a prod profile. The dollars are a ceiling, not a saving.",
    ),
    "g1-ranker-serde": (
        "supported",
        0.84,
        "3% of the CPU is in serialization, and ranker has 3% of the request: a cost saving, no latency.",
    ),
    "g1-notif-worker-logging_metrics": (
        "supported",
        0.7,
        "5% of the CPU is in logging, going by the canary profile. The request waits on the push provider there.",
    ),
    "g3-feed-api-feature-store": ("supported", 0.9, "Six rounds to the same callee, 61 ms in all, longest 12 ms."),
    "g4-scorer-gpu-memory": (
        "refuted",
        0.9,
        "Memory is at 88% p95. Fewer hosts by CPU alone would not fit the model in memory.",
    ),
    "g4-scorer-gpu-tracing": (
        "supported",
        0.84,
        "The tier is seen only through its callers; there are no server spans.",
    ),
}


def say(text: str) -> None:
    print(text, flush=True)


def load(name: str) -> Any:
    with open(FROZEN / name) as f:
        return json.load(f)


def submit(args: argparse.Namespace, bundle: Any, findings: List[Any], result: Dict[str, Any]) -> str:
    answer = cli.call(
        args,
        "POST",
        "/runs",
        {
            "analyzer": {"family": FAMILY, "version": "0.3.0"},
            "scope": "demo",
            "bundle": bundle,
            "result": {**result, "opportunities": findings},
        },
    )
    say(
        f"run {answer['run_id'][:8]}: {answer['received']} findings, {len(answer['proposed'])} proposed,"
        f" {len(answer['unchanged'])} unchanged, {len(answer['withdrawn'])} withdrawn"
    )
    return answer["run_id"]


def verify_pending(args: argparse.Namespace) -> None:
    """Play the verifier: read the work list and give each finding the verdict written above."""
    while True:
        work = cli.call(args, "GET", "/pending_verification", query={"limit": 50})["pending"]
        if not work:
            return
        for item in work:
            row = item["opportunity"]
            verdict, confidence, note = VERIFIER.get(row["id"], ("supported", 0.8, "Matches the evidence."))
            cli.call(
                args,
                "POST",
                f"/{row['id']}/verification",
                {"run_id": row["last_run_id"], "verdict": verdict, "confidence": confidence, "note": note},
            )
            say(f"  verifier: {row['id']} {verdict} ({confidence})")


def person(
    args: argparse.Namespace, opportunity_id: str, action: str, actor: str, **body: Any
) -> Optional[Dict[str, Any]]:
    if action == "verdict":
        body["run_id"] = cli.call(args, "GET", f"/{opportunity_id}")["opportunity"]["last_run_id"]
    try:
        answer = cli.call(args, "POST", f"/{opportunity_id}/{action}", {**body, "actor": actor})
    except cli.Refused as e:
        say(f"  {actor}: {opportunity_id} {action} refused: {e}")
        return None
    say(f"  {actor}: {opportunity_id} {action} -> {answer['opportunity']['status']}")
    return answer["opportunity"]


def ticket_of(args: argparse.Namespace, opportunity_id: str) -> Optional[str]:
    return (cli.call(args, "GET", f"/{opportunity_id}")["opportunity"].get("ticket") or {}).get("key")


def close_ticket(args: argparse.Namespace, key: str, resolution: str) -> None:
    url = f"{args.tickets_url.rstrip('/')}/dev/close/{key}?resolution={urllib.parse.quote(resolution)}"
    with urllib.request.urlopen(urllib.request.Request(url, method="POST"), timeout=10):  # nosec B310: local dev tool
        pass
    say(f"  ticket {key} closed as {resolution}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://localhost:5000")
    parser.add_argument("--token", default="", help="the station token, when the backend has one")
    parser.add_argument("--tickets-url", default="http://127.0.0.1:8089", help="the stand-in ticket system")
    args = parser.parse_args()
    args.station, args.timeout = "demo", 60.0
    if not args.tickets_url.startswith(("http://127.0.0.1", "http://localhost")):
        parser.error("--tickets-url is the local stand-in; this script never talks to a real ticket system")

    settings = cli.call(args, "GET", "/settings")
    if settings["identity"] != "self_declared":
        say("This backend names people by a header; the demo needs OPPORTUNITY_USER_HEADER unset.")
        return 1
    if cli.call(args, "GET", "/runs")["runs"]:
        say("The ledger already has runs. The demo is written for an empty ledger.")
        return 1

    bundle, result = load("bundle.json"), load("result.json")
    correct = result.pop("opportunities")
    wrong = [
        {k: v for k, v in finding.items() if k != "why_wrong"}
        for finding in load("wrong_findings.json")
        if finding["id"] in ("g1-feed-api", "g1-account-api")
    ]

    concluded = result["coverage"]["conclusions"]
    say(
        f"1. An analysis run: {len(correct)} findings that pass the check ({concluded['applies']} apply,"
        f" {concluded['not_concluded']} are not concluded, {concluded['does_not_apply']} do not apply)"
        f" and {len(wrong)} that do not pass"
    )
    submit(args, bundle, correct + wrong, {k: v for k, v in result.items() if k != "totals"})
    verify_pending(args)

    say("2. An expert accepts the largest one; its ticket is filed, the owner fixes it and closes the ticket")
    person(args, "g1-ranker", "verdict", "demo-expert", verdict="accepted")
    cli.call(args, "POST", "/advance")
    key = ticket_of(args, "g1-ranker")
    if not key:
        say("No ticket was filed. Is the backend pointed at the stand-in ticket system?")
        return 1
    close_ticket(args, key, "Done")
    cli.call(args, "POST", "/tickets/sync")
    time.sleep(1.5)  # the next run has to be later than the close, to the second

    say("3. The next run: ranker now runs on fewer hosts and is no longer reported,")
    say("   and the deep dive brought back what kv-cache waited on: a quarter of its hosts are spare replicas")
    after = copy.deepcopy(bundle)
    after["clusters"]["ranker"]["utilization"].update(hosts=110, usd_per_year=660000, cpu_avg_pct=41, cpu_p95_pct=68)
    after["clusters"]["ranker"]["autoscaler"].update(min=100, max=120, target_cpu_pct=55)
    after["clusters"]["kv-cache"]["utilization"]["spare_replica_pct"] = 25
    after["windows"] = {
        "traces": "2026-12-21/2026-12-27",
        "utilization": "2026-12-21/2026-12-27",
        "profiles": "2026-12-24",
    }
    # kv-cache's finding on the fuller evidence comes from the rules as code, like any second pass.
    kv_cache = next(f for f in cli.analyze(after, FAMILY, None, 0, 0)["opportunities"] if f["id"] == "g1-kv-cache")
    reported = [kv_cache if f["id"] == "g1-kv-cache" else f for f in correct if f["id"] != "g1-ranker"]
    submit(args, after, reported, {k: v for k, v in result.items() if k not in ("totals", "coverage", "deep_dive")})
    verify_pending(args)

    say("4. People decide")
    person(args, "g3-feed-api-feature-store", "verdict", "demo-expert", verdict="accepted")
    person(args, "g2-feed-api", "verdict", "demo-expert", verdict="accepted")
    person(args, "g2-search-root", "verdict", "demo-expert", verdict="accepted")
    person(
        args,
        "g4-scorer-gpu-tracing",
        "verdict",
        "demo-expert",
        verdict="rejected",
        reason="Tracing work with no saving of its own. Track it with the tracing rollout, not here.",
    )
    person(
        args,
        "g1-notif-worker",
        "priority",
        "demo-leader",
        priority="pursue",
        note="Review in the January program review.",
    )
    cli.call(args, "POST", "/advance")
    person(
        args,
        "g2-search-root",
        "decline",
        "demo-owner",
        reason="The headroom is held for the search launch in Q1. Look again after it.",
    )
    cli.call(args, "POST", "/advance")

    say("")
    say(cli.summary_text(cli.call(args, "GET", "", query={"view": "program_review"})))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except cli.Refused as e:
        print(e, file=sys.stderr)
        sys.exit(1)
