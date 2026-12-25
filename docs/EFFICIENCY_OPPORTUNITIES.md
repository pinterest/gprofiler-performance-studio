# Efficiency Opportunities

How Performance Studio takes efficiency findings from analyzers to tickets, and how to run it. For
whoever deploys the backend, writes an analyzer or a verifier, or wants to try the pages locally.

Analyzers propose findings from profiles, traces and utilization, and say for each one whether
everything else its rule depends on holds. Code recomputes every number and every such answer, a
verifier agent looks for reasons a finding is wrong, an efficiency expert vets it, and a ticket goes
to the project that owns the fix. After the ticket closes, code reads fresh evidence to see whether
the fix landed and what it saved.

## How a finding moves

Everything is kept on one ledger in PostgreSQL (`EfficiencyOpportunities`, with its history in
`EfficiencyOpportunityEvents`). Each station reads rows in one status and writes its result back.

| Station | Run by | What it does |
| --- | --- | --- |
| 1 Bundle builder | `evidence_bundle.py`, outside the backend | Writes one evidence file per run from traces, profiles and cluster facts: time windows, clusters, calls. See [Build an evidence bundle](EVIDENCE_BUNDLE.md). |
| 2 Analyzers | code (`opportunities_cli.py analyze`) or an agent, outside the backend | Read the evidence file, pick candidates, and answer the [factors](#factors-before-a-rule-applies) of each one's rules. See [The rules as code](#the-rules-as-code). |
| 3 Recompute check | backend code | Recomputes the group, the dollars, the factors and the totals from the evidence file. A mismatch drops the finding and counts as an analyzer error. |
| 4 Verifier | an agent, outside the backend | Gives each checked finding whose rule applies a verdict: supported, conflicting or refuted. |
| 5 Confidence gate | backend code | Routes a verified finding: dropped, to an expert, or straight to a ticket. |
| 6 Ticket workflow | backend code | Files one ticket per accepted opportunity, in the owner's project. |
| 7 Fix check | backend code | After the ticket closes, reads the next run that covers the cluster: resolved, partly resolved or still open. |
| 8 Outcome measure | backend code | Writes the realized saving next to the predicted one. |

```mermaid
stateDiagram-v2
    [*] --> proposed: analyzer reports
    proposed --> checked: numbers recompute, every factor clear
    proposed --> not_concluded: a factor is not checked
    proposed --> does_not_apply: a factor blocks
    proposed --> check_failed: numbers do not recompute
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

`not_concluded` and `does_not_apply` are where a finding rests until a later run says otherwise.
Neither goes to the verifier, an expert or a ticket. When the next run's evidence answers the open
factor, the same row moves to `checked` or to `does_not_apply`.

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
| Program review | efficiency leaders | Vetted, draft and fixed dollars, never added together; the same dollars by kind of opportunity across services; and every opportunity. Under them, the findings that are not concluded with what they wait on, and the ones that were looked at and do not apply with the reason. Leaders mark an opportunity *pursue* or *later*. |
| Vetting queue | efficiency experts | Findings waiting for a verdict, a sample of the ones that went straight to a ticket, and what was dropped before review. Experts accept, or reject with a reason. |
| My services | service owners | One owner's opportunities and their tickets. An owner can decline a ticketed one, with a reason. |
| Rules | experts | The record of each rule: check failures, how often it applied, stayed open or was ruled out, verifier verdicts, expert verdicts, tickets, predicted and realized dollars. |

A row opens the evidence behind it: the finding, the ask, each factor with its answer and what the
evidence says, the size and its basis, the verifier's note, the clusters, the calls and the history.

### Kinds of opportunity

Program review adds the dollars up by kind, across services. An opportunity counts under one kind:
the first rule it cites from its own group, so the kinds of a stage add up to that stage's total.

A finding about CPU in a cost category also names the category, such as `serde`, `compression` or
`rpc_framework`, and gets its own line per category. The names are in `cost_categories` in the rule
index. The recompute check passes such a finding only when the profile in the evidence file
(`profile.cpu_by_category_pct`) shows that category at `min_category_cpu_pct` or more.

Where the traces put the cluster decides which rule the finding rests on, and so which line it is
on.

| The cluster | Rule | Line | What cutting the CPU gives |
| --- | --- | --- | --- |
| The response waits on its own work (G2) | G2.2 | Under Latency first | Part of the latency fix, and fewer hosts after it. |
| Anything else: off the path, waiting on an outside party, seen only through its callers, or not in the traces | G1.7 | Under Can run hotter, marked *cost only* | Fewer hosts. No latency. |

So "serialization across every service" is two lines, and the cost-only line is never read as a
latency win. The check drops a finding filed under the wrong one of the two. Both rest on G1.4 as
well: the hosts have to be able to come out.

The dollars on either line are an upper bound: the category's share of the cluster's CPU times the
cluster's cost. They are shown as *up to* and added to no total, because the same CPU is already
inside the cluster's headroom and removing all of a category is never the fix. The result totals
keep the two apart too: `upper_bound_by_cost_category` and
`cost_only_upper_bound_by_cost_category`.

Each line also counts the findings of its kind that are not concluded or do not apply. Those carry
no dollars anywhere on the page.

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

# The deep dive: fetch what the open findings wait on, for their clusters only, and analyze again.
python3 src/gprofiler_indexer/trace_reports/evidence_bundle.py --config config.json --out-dir out --deep-dive out/result.json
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

An analyzer family is a rule index: groups, rules, the thresholds of each rule and its factors. The
serving headroom index is
`src/gprofiler/backend/opportunities/analyzers/serving_headroom_rules.json`. There is one analyzer
for the family, not one per rule: every rule reads the same evidence file, so two rules cannot
disagree about a cluster. Two kinds of analyzer report findings from the index, in the same shape
and through the same check:

- **Code.** `opportunities_cli.py analyze` reports a finding wherever the numbers in the evidence
  file meet a rule's thresholds. It calls no model, so the same evidence file gives the same result.
- **An agent.** A skill applies the rules that take judgement: why a cluster runs cold, which frames
  of a profile to fix. This repository does not ship one.

### Factors before a rule applies

A rule's thresholds only pick candidates. A cluster at 15% CPU is a candidate for running hotter,
and it may still be held by its disks. So each rule also names its factors: what else has to hold
before the rule applies to a cluster. The analyzer works in two steps.

1. **Candidates.** Wherever the evidence meets a rule's thresholds.
2. **The deep dive.** Each candidate answers every factor of the rules it cites, from the evidence
   file: `clear`, `blocks` or `not_checked`, with the number the answer rests on.

The answers decide what the finding is.

| Factors | Conclusion | What happens to it |
| --- | --- | --- |
| All clear | `applies` | It keeps its size and goes on to the verifier. |
| One is not checked, none blocks | `not_concluded` | No size, no total, no ticket. The page lists it with the evidence that would answer it, and the result names that evidence under `deep_dive`. |
| One blocks | `does_not_apply` | No size. The page keeps it as looked at, with the reason. |

A finding that is not concluded carries what it would be worth under `size.if_it_applies`. That
figure orders the list and shows on the finding itself. It is in no row, no line and no total.

The factors of the serving headroom index:

| Factor | Rules | Blocks when |
| --- | --- | --- |
| CPU is under its target | G1.6, G2.7 | Average or p95 CPU is at its target. |
| Memory, disk space | G1.4 | Either is at 90% p95. |
| Disk I/O, the network | G1.4 | With the hosts the size takes out gone, the busiest disk or the network would be at 80%. |
| Hosts hold no shard, or hold spare replicas | G1.4 | Each host holds a shard and the data needs every replica. |
| Its own work would not queue | G1.3 | 40% of the CPU on its event loops is the service's own work. |
| The CPU is on the request path | G2.2 | Never, in a finding that passes the check: where the response does not wait on the cluster's CPU, the same CPU is filed under G1.7 as a cost saving. The factor records what in the traces says the response waits. |
| Less compression costs less than it saves | G1.7 and G2.2, compression only | Sending the data uncompressed adds more dollars than the CPU in compression costs. |
| No round needs an earlier round's result | G3.1, G3.3 | A later round of calls uses what an earlier one returned. |
| Its callers' latency holds under more load | G4.3 | A load test held less CPU than the size assumes. |

A factor cannot be cleared by saying so. The recompute check answers each one again from the
evidence file and drops a finding whose answers, conclusion or size differ. The way to clear a
factor is to put the evidence that answers it into the file: see
[Fetch what open findings wait on](EVIDENCE_BUNDLE.md#fetch-what-open-findings-wait-on).

To add a factor, name it under `factors` in the rule index and on its rules, and give it an answer
in `analyzers/serving_headroom_factors.py`. A factor that no code answers stays not checked.

### When a later run changes the answer

| The row is | The newer finding | What happens |
| --- | --- | --- |
| Undecided | Anything | The row takes the newer finding. |
| Ticketed, ticket open | Does not apply, or is not concluded | The ticket gets one comment that says so. The owner decides. |
| Ticketed, ticket closed | Does not apply | The fix check takes it as resolved. |
| Ticketed, ticket closed | Is not concluded | Still open: the evidence cannot say the fix landed. |
| Accepted, no ticket yet | Does not apply, or is not concluded | It goes back and gets no ticket. |
| Rejected or declined | Does not apply, or is not concluded | Nothing. A person already said no. |
| Fixed or measured | Does not apply | Nothing. That is what a fix looks like. |

### What the code reports

| Group | Finding | Size |
| --- | --- | --- |
| G1 Can run hotter | A cluster with under 5% of every request path, or one that spends 80% of its time there waiting on an outside party. | Dollars from the headroom formula. An upper bound, capped at the spare replicas, when hosts hold a shard. |
| G2 Latency first | Every other cluster on a request path. | Dollars from the same formula, after the latency fix. |
| G2 CPU by cost category | One finding per cost category that a profile shows at 2% or more of the CPU, for a cluster the response waits on. | An upper bound: the category's share of the cluster's cost. Never added. |
| G1 CPU by cost category, cost only | The same, for every other profiled cluster. | The same upper bound. A cost saving only: it is in no latency figure and has no timing bucket. |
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
is caught. The wrong ones include a factor cleared without evidence, a size on a finding that is
not concluded, and a blocked finding reported as applying. The exit status is 1 when the error rate
is over `--max-error-rate` or an expected finding is missed.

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
   the scheduler through the API. It refuses to run against a ledger that is not empty. Its second
   run carries the answer to one open factor, so one finding moves from not concluded to an
   opportunity.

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
  owners come from a table file or from a plugin the deployment writes for its own systems. So does
  everything the factors read beyond CPU and memory. Without such a source most findings stay not
  concluded.
- A factor is answered from numbers. Whether a disk is busy because of the traffic or because of a
  backup, and whether an owner's "the rounds are independent" is right, is for the verifier and the
  expert.
- Disk I/O and the network are projected to the full reduction the CPU allows. A cluster whose
  disks allow half of that is reported as does not apply, not as a smaller opportunity.
- The outcome measure is a first cut: the change in the cluster's cost between the run before the
  ticket and the first run after the fix. It does not separate the fix from other changes.
- The scorecard counts check and verifier results once per run, so a finding that is re-checked
  every week adds to its rules' counts every week.
- An open ticket hears about a newer finding when the run arrives, before the recompute check has
  run on it. The comment carries no text from the finding and points to the page.
- Owners are not authenticated as owners. Anyone who can act on the page can decline a ticketed
  opportunity; the history records who did.
- Custom instance prices live in one browser and cover clusters on a single instance type.
- A run is one request. The proxy in front of the backend limits how large it can be.
