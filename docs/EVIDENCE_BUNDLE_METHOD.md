# How the evidence bundle is computed

What each number in the evidence file means and why it is computed the way it is. For efficiency
experts who vet findings, and for whoever writes an analyzer or questions a number.

The file is written by `src/gprofiler_indexer/trace_reports/evidence_bundle.py`, the first station
of [Efficiency Opportunities](EFFICIENCY_OPPORTUNITIES.md). To run it, see
[Build an evidence bundle](EVIDENCE_BUNDLE.md).

## One file, and nothing guessed

Every analyzer reads the same file, so two rules never disagree about the same cluster. The backend
recomputes each finding from that file, which is why the file has to carry everything a finding
rests on.

A number the sources do not have is `null`, and `missing` says so in words. `null` is not zero: a
cluster with no utilization is not an idle cluster. A rule that needs the number to pick a
candidate has no finding for that cluster. A rule that needs it to answer a
[factor](EFFICIENCY_OPPORTUNITIES.md#factors-before-a-rule-applies) reports the finding as not
concluded, with no size, and names the number under `deep_dive`.

## The request path

A surface is one kind of request. Its traces are a random draw of recent requests, not the slowest
ones, so the shares describe a typical request. The draw is seeded by the hour: a rerun within the
hour reads the same requests.

In each trace the builder finds the server span where the request enters the backend, and asks one
question over and over: what was the request waiting for at this moment? It starts at the end of
the request. The answer is the span under it that ended last. Before that span started, it is the
one that ended last before then, and so on inside each span. Time that no span under it covers is
the span's own. The pieces add up to the length of the request.

Tracers do not record spans the way this walk would like, so four rules go with it.

- **A request lasts as long as the work of its own process.** Some servers close their span when the
  first bytes go out and build the rest of the response after that. A span is stretched over the
  work inside its process that runs on under it. A callee stays bound by its caller: nothing under a
  call counts beyond the caller's client span.
- **A call that had not returned was not what the request waited for.** This leaves out calls nobody
  waits for, and calls the caller gave up on.
- **Work inside the process that was still running is cut off at that moment, not left out.** It is
  what the process was doing.
- **A step with nothing recorded under it does not hide the calls made during it.** Some tracers
  record a step and the call it waits for side by side. The step would take the time of the call. It
  is not walked: its time is its parent's own time, in the same cluster, unless a call covers it.

`surfaces.<name>` reports the effect of the first rule: `request_ms_mean` is the length of the
request, `entry_span_ms_mean` the length of the entry span as recorded, and
`traces_longer_than_entry_span` how many traces differ.

### Who holds a piece

A piece belongs to the cluster of the server span it runs in. The time a cluster waits on a traced
callee is therefore the callee's, not its own. A cluster's `path_share_pct` for a surface is the
mean of its share over every sampled trace, and a trace without the cluster counts as zero.

What a cluster does while it holds the path is one of five things. All but the first are reported
as a share of the cluster's path time.

| Time | Field | What it is |
| --- | --- | --- |
| Own work | (the rest) | The process is computing, or waiting on something the tracer does not show. |
| Call gap | `call_gap_pct` | Waiting on a traced callee outside the callee's server span: the network, a queue in front of the callee, or a server span that closed before the answer went out. |
| Storage | `storage_wait_pct` | Waiting on a store or a cache. |
| Outside | `outside_wait_pct` | Waiting on a party outside the fleet. `outside_party` names the largest. |
| Untraced | `untraced_wait_pct` | Waiting on something with no server span and no rule that says what it is. |

A cluster that does not trace appears only through the client spans of its callers. Its entry says
`traced: client_spans_only`, and the time callers wait for it is `caller_wait_pct`. Nothing is known
about what happens inside it.

Client and network time above the entry span is not part of the path.

### Approaches that did not hold up on real traces

- **The longest backend request under a page load.** A page load makes many unrelated requests, and
  the longest is often not the one the surface means. A surface names its request.
- **Leaving out every span that outlives its parent.** This is the usual rule, and right for calls.
  On a server that closes its span early it drops the handler and everything under it, and the
  entry cluster appears to hold most of the path by itself.
- **Cutting every span to its parent.** A call nobody waits for then takes the end of the request.
- **Walking step spans like any other span.** On a tracer that records steps beside calls, the
  caller then appears to do the work of its callees.
- **Sampling the slowest traces.** They describe the tail, and efficiency rules size the typical
  request.

## Calls between clusters

`calls` has one entry per caller, callee and operation, kept by share of the path. Counts and the
share are per request, over every trace of the surface. The shape is the mean over the traces that
have the call.

- Calls that overlap in time are one **round**. Ten calls one after the other are ten rounds; ten at
  once are one round of ten (`rounds`, `parallel_per_round`).
- A caller **fans out** when calls to more than one callee overlap under the same span. The callee
  that answers last gates the fan-out. `gates_fan_out` is true when that happens in at least half of
  the traces where the caller fans out.
- `path_share_pct` is the path time under the call, the callee's own callees included.
- `callee_traced`, `storage_read` and `outside_party` say what the other end is.

## CPU by cost category

`profile.cpu_by_category_pct` is the share of a cluster's CPU samples per cost category, such as
serialization or the RPC framework. Each sample counts once.

A frame's own samples go to the nearest category frame at or above it. An application frame in
between ends that: what runs under application code is the application's, even when a library
called it. Without application patterns nothing is passed down and only the category frames' own
samples count, which is a lower bound. `category_method` says which of the two was used.

A profile is evidence for a cluster only when it is the cluster's own, or the stand-in the config
names. `env` says which: `prod`, `canary`, `staging`, `dev` or `stand_in`. The builder never picks a
profile because its name looks similar.

When a profile source could not return the whole tree, `unresolved_pct` is the share of samples it
left out. They count toward no category, so each share is low by at most that much.

## CPU on event loops

A cluster that waits on an outside party can run hotter only if its own work would not queue behind
that wait. On an event loop it would: one slow piece of the service's code holds up every request
the loop serves. Three numbers in `profile` say how much of that there is.

- `event_loop_cpu_pct` is the share of CPU samples under a frame that runs an event loop. Zero means
  the profile shows no event loop.
- `event_loop_app_cpu_pct` is the share of those samples that run under the first application frame
  below the loop. The rest is the runtime reading, writing and dispatching. It is `null` without
  application patterns, because the split cannot be made.
- `event_loop_unresolved_pct` is the share of the loop's samples the profile source left out. They
  can be either, so a rule adds them to the service's own share before it clears anything.

When nothing the source returned is on an event loop and it left samples out, `event_loop_cpu_pct`
is `null` and not zero: whether there is a loop is not known.

## Utilization and cost

The builder copies utilization, host counts, autoscaler settings, load tests and owners from its
sources and records which source gave each section. What `cpu_avg_pct` and `cpu_p95_pct` are an
average and a percentile of is the source's to define and to state.

It computes one number itself. A cluster with hosts and instance types but no cost gets
`hosts × hourly rate of its instance mix × 8,760`, with the arithmetic in `cost_basis`.

## What saving CPU costs elsewhere

CPU is not the only thing a cluster pays for, and some facts that decide a finding are in no
metric. The builder copies them from its sources and computes nothing from them. The rule does the
arithmetic, so the recompute check can redo it.

- **`utilization.disk_busy_p95_pct` and `utilization.network_p95_pct`** follow the traffic. With a
  share `f` of the hosts gone, each host that stays carries `1 / (1 − f)` of what it did. A rule
  projects both to the fleet its CPU-based size assumes and compares that with its limit. Memory
  and disk space do not follow the traffic, so they are compared as they are.
- **`utilization.holds_shard` and `utilization.spare_replica_pct`.** A host that holds a shard can
  go only as a replica the data does not need. The spare share clears the finding, and caps its
  size when it is under what CPU alone would free.
- **`tradeoffs.compression`.** Compression trades CPU for bytes. With `compressed_gb_per_day`,
  `ratio` and `usd_per_gb`, sending the same data uncompressed adds
  `compressed_gb_per_day × (ratio − 1) × 365 × usd_per_gb` a year. A rule sets that against the
  dollars of CPU the profile shows in compression.
- **`calls[].rounds_depend`.** Traces show that a caller goes to a callee in rounds, and not why.
  Only someone who knows the code can say whether a later round uses what an earlier one returned.

## The second pass

The first pass reads the same things for every cluster. What the section above lists is often
costly to fetch, or has to be asked of an owner, and it matters for a few clusters only: those an
analyzer picked as candidates. So the analyzer names what its open findings wait on, and
`--deep-dive` fetches that for those clusters and no others.

The second pass adds facts to the clusters and calls the file already has. It reads no traces, adds
no cluster and no call, and ignores every name the file does not have, because the list it works
from is text an analyzer wrote. Each pass is recorded under `deep_dives`: what was asked, which
source answered and for how many clusters, and what nothing answered.

## What the numbers cannot tell

- Thirty traces place the large shares within a few points. Between two runs, shares of the same
  surface moved by that much. Small shares are noisy.
- The path is what the response waited for. A cluster that works for the request off the path has no
  share, however much CPU it spends.
- A call still out when the span that made it ended is left out, even when something further up
  waited for it. Frameworks that close a stage's span early and await its calls later lose that
  time to the caller's own work.
- A call gap cannot be split between the network, the callee's queue and the caller's client.
- Work a process does for a request after the response went out counts as part of the request when
  it is recorded under the entry span.
- A server span that sticks out of its client span is taken for a clock that is off, and is shifted
  to line up with the client span.
- Category shares depend on the frame patterns. The starter patterns know common open-source
  libraries and nothing of your own code.
- Utilization and cost are as good as their sources. The file records where each came from, not
  whether it is right.
- The event loop reading knows the loops of common open-source runtimes. A runtime it does not know
  reads as no event loop, which clears the factor. Add its frames under `event_loop_patterns`.
- Projecting disk I/O and the network assumes both scale with the traffic per host. A compaction or
  a backup that runs whatever the traffic makes the projection too high.
