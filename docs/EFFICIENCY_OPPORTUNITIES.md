# Efficiency Opportunities

How Performance Studio takes efficiency findings from analyzers to tickets, and how to run it. For
whoever deploys the backend, writes an analyzer or a verifier, or wants to try the pages locally.

Analyzers propose findings from profiles, traces and utilization. Code recomputes every number, a
verifier agent looks for reasons a finding is wrong, an efficiency expert vets it, and a ticket goes
to the project that owns the fix. After the ticket closes, code reads fresh evidence to see whether
the fix landed and what it saved.

## How a finding moves

Everything is kept on one ledger in PostgreSQL (`EfficiencyOpportunities`, with its history in
`EfficiencyOpportunityEvents`). Each station reads rows in one status and writes its result back.

| Station | Run by | What it does |
| --- | --- | --- |
| 1 Bundle builder | `evidence_bundle.py`, outside the backend | Writes one evidence file per run from traces, profiles and cluster facts: time windows, clusters, calls. See [Build an evidence bundle](EVIDENCE_BUNDLE.md). |
| 2 Analyzers | code (`opportunities_cli.py analyze`) or an agent, outside the backend | Read the evidence file and report findings. See [The rules as code](#the-rules-as-code). |
| 3 Recompute check | backend code | Recomputes the group, the dollars and the totals from the evidence file. A mismatch drops the finding and counts as an analyzer error. |
| 4 Verifier | an agent, outside the backend | Gives each checked finding a verdict: supported, conflicting or refuted. |
| 5 Confidence gate | backend code | Routes a verified finding: dropped, to an expert, or straight to a ticket. |
| 6 Ticket workflow | backend code | Files one ticket per accepted opportunity, in the owner's project. |
| 7 Fix check | backend code | After the ticket closes, reads the next run that covers the cluster: resolved, partly resolved or still open. |
| 8 Outcome measure | backend code | Writes the realized saving next to the predicted one. |

```mermaid
stateDiagram-v2
    [*] --> proposed: analyzer reports
    proposed --> checked: numbers recompute
    proposed --> check_failed: numbers do not
    checked --> verified: verifier verdict
    verified --> refuted: verifier refuted it
    verified --> gated: waits for an expert
    verified --> accepted: rule at L1
    gated --> accepted: expert accepts
    gated --> rejected: expert rejects
    accepted --> ticketed: ticket filed
    ticketed --> declined: owner declines
    ticketed --> fixed: ticket closed, finding gone or smaller
    fixed --> measured: outcome measured
```

An undecided finding that is missing from a later run of the same scope becomes `withdrawn`. A
finding that comes back in a later run keeps its row, because ids are stable (`g1-<cluster>`).

The agents hold the station token and nothing else. The most an agent can do is propose a finding
or give a verdict on one. Text in a finding comes from traces and profiles, so nothing treats it as
instructions, and the ticket workflow escapes it.

### How the stations reach the backend

The stations outside the backend never read or write the database. Each makes a plain HTTP call with
a JSON body, and sends the station token in `X-Opportunity-Station-Token`.

| Call | Made by | What it carries |
| --- | --- | --- |
| `POST /api/opportunities/runs` | an analyzer | One run: the evidence file, the findings, the scope and the analyzer's name. The answer says what was proposed, unchanged, withdrawn or not well formed. |
| `GET /api/opportunities/pending_verification` | the verifier | Nothing. The answer is the work list: each checked finding with its evidence, its rules and the other findings on its clusters. |
| `POST /api/opportunities/{id}/verification` | the verifier | A verdict, a confidence, a note, and the run the verdict was formed on. |
| `POST /api/opportunities/advance` | a scheduler | Nothing. It runs the code stations on whatever is ready. |
| `POST /api/opportunities/tickets/sync` | a scheduler | Nothing. It reads the state of every open ticket. |

`opportunities_cli.py` makes these calls; see [Run the stations](#run-the-stations).

## The pages

**Efficiency Opportunities** in the side bar has four tabs.

| Tab | For | Shows |
| --- | --- | --- |
| Program review | efficiency leaders | Vetted, draft and fixed dollars, never added together; the same dollars by kind of opportunity across services; and every opportunity. Leaders mark one *pursue* or *later*. |
| Vetting queue | efficiency experts | Findings waiting for a verdict, a sample of the ones that went straight to a ticket, and what was dropped before review. Experts accept, or reject with a reason. |
| My services | service owners | One owner's opportunities and their tickets. An owner can decline a ticketed one, with a reason. |
| Rules | experts | The record of each rule: check failures, verifier verdicts, expert verdicts, tickets, predicted and realized dollars. |

A row opens the evidence behind it: the finding, the ask, the size and its basis, the verifier's
note, the clusters, the calls and the history.

### Kinds of opportunity

Program review adds the dollars up by kind, across services. An opportunity counts under one kind:
the first rule it cites from its own group, so the kinds of a stage add up to that stage's total.

A finding that rests on G2.2 (CPU by cost category) also names a cost category, such as `serde` or
`rpc_framework`, and gets its own line per category. The names are in `cost_categories` in the rule
index. The recompute check passes such a finding only when the profile in the evidence file
(`profile.cpu_by_category_pct`) shows that category at `min_category_cpu_pct` or more.

### Your own instance prices

**Instance prices** takes a price per hour for each instance type. The pages then show dollars at
that price: a cluster's cost becomes `hosts × price × 8760`, and each finding on it scales by the
same ratio. It applies only to clusters that run on one instance type. The prices stay in the
browser. The ledger and the tickets keep the figures from the evidence.

## Levels

The policy file says how far each rule may go. Efficiency experts own it and change it through
review; no agent and no station writes it.

- **L0, expert review.** Every finding waits for an expert. Every rule starts here.
- **L1, ticket-ready.** A finding gets a ticket without waiting, and experts review a sample.

A finding is at L1 only if every rule behind it is vetted, set to L1 in the policy file, and has a
track record of expert verdicts (`l1.min_verdicts` at `l1.min_accept_rate`). The gate also holds a
finding for an expert when the verifier saw a conflict, when its confidence is under
`min_confidence_for_ticket`, or when the finding rests on a profile that stands in for prod.

The shipped policy, `src/gprofiler/backend/opportunities/default_policy.json`, keeps every rule at
L0. A rule is promoted by name:

```json
{
  "default_level": "L0",
  "rules": {"serving-headroom": {"G1.1": {"status": "vetted", "vetted_by": "someone", "level": "L1"}}},
  "min_confidence_for_ticket": 0.8,
  "l1": {"min_verdicts": 10, "min_accept_rate": 0.9, "expert_sample_pct": 20},
  "reraise_size_change_pct": 25,
  "weekly_ticket_cap_per_owner": 5,
  "experts": [],
  "leaders": []
}
```

`experts` and `leaders` name who may vet and who may prioritize. An empty list lets anyone who can
reach the page do it. A policy file that cannot be read stops every write until it is fixed; the
gate never guesses a level.

## Set it up

1. Create the tables on an existing database. A new database gets them from
   `scripts/setup/postgres/gprofiler_recreate.sql`.

   ```bash
   psql -d your_database -f scripts/setup/postgres/migrations/add_efficiency_opportunities.sql
   ```

2. Set the environment variables of the webapp. All are optional; with none set the pages work, every
   rule stays at L0 and no ticket is filed.

| Environment variable | Default | Effect |
| --- | --- | --- |
| `OPPORTUNITY_POLICY_PATH` | the shipped policy | The policy file. |
| `OPPORTUNITY_USER_HEADER` | unset | A request header that a proxy in front of the backend sets to the signed-in user. Unset, the backend takes the name sent with each action as it is. |
| `OPPORTUNITY_STATION_TOKEN` | unset | Shared secret for the station calls, sent as `X-Opportunity-Station-Token`. Unset leaves those calls open. |
| `OPPORTUNITY_UI_BASE_URL` | unset | Where the pages are reached, for the link from a ticket back to the evidence. |
| `OPPORTUNITY_JIRA_BASE_URL`, `OPPORTUNITY_JIRA_TOKEN` | unset | The ticket system. Without both, accepted opportunities wait. |
| `OPPORTUNITY_JIRA_USER` | unset | Set for basic auth. Unset sends the token as a bearer token. |
| `OPPORTUNITY_JIRA_ISSUE_TYPE` | `Task` | The issue type of a ticket. |
| `OPPORTUNITY_TICKET_PROJECTS` | `{}` | JSON object of owner to project key. The project never comes from a finding. |
| `OPPORTUNITY_TICKET_DEFAULT_PROJECT` | unset | The project for owners that are not in the mapping. Unset, their opportunities wait. |
| `OPPORTUNITY_DECLINED_RESOLUTIONS` | `Won't Do,Won't Fix,Declined` | Closing a ticket with one of these is the owner declining. |

All are read in `src/gprofiler/backend/config.py`.

3. Set `OPPORTUNITY_USER_HEADER` and `OPPORTUNITY_STATION_TOKEN` anywhere people other than you can
   reach the backend. Without the header, names are self-declared, so the `experts` and `leaders`
   lists stop mistakes, not misuse.

## Run the stations

The stations outside the backend use `scripts/opportunities/opportunities_cli.py`, which needs only
the Python standard library. It reads the address and the token from `OPPORTUNITY_API_URL` and
`OPPORTUNITY_STATION_TOKEN`. Run it with `--help` for every command and flag.

```bash
cli=scripts/opportunities/opportunities_cli.py

# Station 1: build the evidence file (docs/EVIDENCE_BUNDLE.md).
python3 src/gprofiler_indexer/trace_reports/evidence_bundle.py --config config.json --out-dir out

# Station 2: the rules as code read the evidence file and write a result. An agent's result has the same shape.
python3 $cli analyze --bundle out/bundle.json --out out/result.json

# Hand over the evidence file and the result. The code stations run on it at once.
python3 $cli submit --bundle out/bundle.json --result out/result.json --scope home-feed

# Station 4: the verifier reads its work list and gives a verdict on each finding.
python3 $cli pending --limit 10 > work.json
python3 $cli verify g1-ranker --run-id <run> --verdict supported --confidence 0.9 --note "CPU and cost match."

# On a schedule: run the code stations on whatever is ready, and read the state of open tickets.
python3 $cli advance
python3 $cli sync

# The latest run and the ledger in a few lines, to post where the team reads.
python3 $cli summary
```

`advance` and `sync` are safe to run at any time and again. A ticket carries a label unique to its
opportunity, so a retry finds the ticket instead of filing a second one.

The evidence file and the result follow the shapes in
`src/gprofiler/backend/opportunities/contract.py`. The frozen test set in
`src/tests/spec/backend/opportunities/frozen/serving_demo` is a complete example of both.
[How the evidence bundle is computed](EVIDENCE_BUNDLE_METHOD.md) says what each number in the
evidence file means.

## The rules as code

An analyzer family is a rule index: groups, rules, and the thresholds of each rule. The serving
headroom index is `src/gprofiler/backend/opportunities/analyzers/serving_headroom_rules.json`. Two
kinds of analyzer report findings from it, in the same shape and through the same check:

- **Code.** `opportunities_cli.py analyze` reports a finding wherever the numbers in the evidence
  file meet a rule's thresholds. It calls no model, so the same evidence file gives the same result.
- **An agent.** A skill applies the rules that take judgement: why a cluster runs cold, whether its
  own work would queue with fewer hosts, which frames of a profile to fix. This repository does not
  ship one.

What the code reports, for each group of the serving headroom index:

| Group | Finding | Size |
| --- | --- | --- |
| G1 Can run hotter | A cluster with under 5% of every request path, or one that spends 80% of its time there waiting on an outside party, when memory and disk are under 90% and CPU is under target. | Dollars from the headroom formula. An upper bound when hosts hold a shard. |
| G2 Latency first | Every other cluster on a request path, with the cost category most of its CPU goes to when a profile shows one at 2% or more. | Dollars from the same formula, after the latency fix. No dollars when it runs over target or memory holds the hosts. |
| G3 Downstream calls | A caller and a callee with serial rounds or five calls side by side, and a cluster that goes to storage in rounds. | Milliseconds off the request for rounds. No size for calls side by side. |
| G4 ML scoring and retrieval | A tier seen only through its callers: the tracing gap, and the memory that holds its hosts when they hold a shard. | Never counted. |

A finding from code says in `not_measured` what it did not look at, and its claim is `inferred`
unless it only states what was measured. It becomes a `hypothesis` when the path share rests on
fewer traces than `min_traces_per_surface`.

Three flags set what a run leaves out. The result's notes name everything left out and why.

| Flag | Default | Effect |
| --- | --- | --- |
| `--skip-clusters` | none | A regular expression. Clusters whose name matches get no finding: canary and control twins of a prod cluster, for example. |
| `--min-usd-per-year` | `0` | Leaves out dollar findings under this. |
| `--min-ms-off-path` | `0` | Leaves out time findings under this. |

## Check an analyzer before it runs on real evidence

A frozen test set is an evidence file, the findings a correct run reports from it, and findings
that are wrong in a way code can tell. `score` runs an analyzer's result through the recompute check
and reports its error rate, which expected findings it found or missed, and where its sizes differ.
It needs no backend.

```bash
python3 scripts/opportunities/opportunities_cli.py score \
    --frozen src/tests/spec/backend/opportunities/frozen/serving_demo --result out.json
```

Without `--result` it checks the test set itself: every expected finding passes, and every wrong one
is caught. The exit status is 1 when the error rate is over `--max-error-rate` or an expected
finding is missed.

The thresholds of the rules are in
`src/gprofiler/backend/opportunities/analyzers/serving_headroom_rules.json`. Change them, or an
analyzer's checks, only while `src/tests/spec/backend/opportunities` still passes.

## Try it locally

This fills a local backend with a synthetic serving stack, so every tab has something on it. It
uses a stand-in ticket system that keeps tickets in memory; no real Jira is involved.

1. Start the dependencies and install the backend as in
   [`src/gprofiler/README.md`](../src/gprofiler/README.md).

2. Start the stand-in ticket system.

   ```bash
   python3 scripts/opportunities/dev_ticket_server.py --port 8089
   ```

3. Start the backend on port 5000, pointed at it. Add these to the variables the README lists.

   ```bash
   export OPPORTUNITY_JIRA_BASE_URL=http://127.0.0.1:8089 OPPORTUNITY_JIRA_TOKEN=dev
   export OPPORTUNITY_TICKET_PROJECTS='{"ranking-team":"RANK","home-feed-team":"FEED","search-team":"SRCH","notifications-team":"NOTIF","storage-team":"STOR"}'
   export OPPORTUNITY_UI_BASE_URL=http://localhost:5173
   cd src/gprofiler && python3 -m uvicorn backend.main:app --port 5000
   ```

4. Fill the ledger. The script plays the analyzer, the verifier, an expert, a leader, an owner and
   the scheduler through the API. It refuses to run against a ledger that is not empty.

   ```bash
   python3 scripts/opportunities/seed_demo.py --url http://localhost:5000 --tickets-url http://127.0.0.1:8089
   ```

5. Start the frontend as in the README and open **Efficiency Opportunities**. Its dev proxy sends
   `/api` to `http://localhost:5000`.

To read a ticket, or close one and watch the fix check act on the next run:

```bash
curl http://127.0.0.1:8089/browse/RANK-1
curl -X POST 'http://127.0.0.1:8089/dev/close/RANK-1?resolution=Done'
```

## Limits

- The analyzers and the verifier run outside the backend. This repository holds the bundle builder,
  their contract, the checks on what they report, one rule index (`serving-headroom`) and its rules
  as code. It holds no agent: no skill for an analyzer or for the verifier, and nothing that calls a
  model.
- The bundle builder reads traces and profiles itself. Utilization, cost, autoscaler settings and
  owners come from a table file or from a plugin the deployment writes for its own systems.
- The outcome measure is a first cut: the change in the cluster's cost between the run before the
  ticket and the first run after the fix. It does not separate the fix from other changes.
- The scorecard counts check and verifier results once per run, so a finding that is re-checked
  every week adds to its rules' counts every week.
- Owners are not authenticated as owners. Anyone who can act on the page can decline a ticketed
  opportunity; the history records who did.
- Custom instance prices live in one browser and cover clusters on a single instance type.
- A run is one request. The proxy in front of the backend limits how large it can be.
