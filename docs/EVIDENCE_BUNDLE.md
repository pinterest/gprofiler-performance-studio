# Build an evidence bundle

How to configure and run `evidence_bundle.py`, the first station of
[Efficiency Opportunities](EFFICIENCY_OPPORTUNITIES.md). For whoever runs that pipeline for a
deployment and has already set up the trace reports.

The script writes the one evidence file every analyzer reads: which clusters hold a request, what
they wait on, where their CPU goes, how full they run and what they cost. What a source does not
have is written as `null` and listed under `missing`. Nothing is guessed.

[How the evidence bundle is computed](EVIDENCE_BUNDLE_METHOD.md) explains each number in the file.

## Before you start

You need:

- A trace store the trace reports already read: Zipkin spans in Elasticsearch, with a tag on server
  spans that names their cluster (`trace_store.cluster_tag`).
- Python 3. The script uses only the standard library.

These are optional, and the file says what is missing without them:

- The Studio API, for CPU profiles.
- A source of utilization, cost, autoscaler settings and owners. A JSON file is enough to start.

The script is in `src/gprofiler_indexer/trace_reports/` and shares its config file with the trace
reports. Start from `config.example.json` in that folder. The builder reads the `evidence` section,
and `trace_store`, `profile_source`, `frames` and `proxy_overrides` from the rest.

## Name the surfaces

A surface is one kind of request whose path you want to know. Name it by the server span where the
request enters the backend.

```json
"surfaces": [
  {"name": "home", "service": "api", "tags": {"http.path": "/v1/feeds/home/"}, "traces": 30},
  {"name": "checkout", "cluster": "checkout-prod", "op": "placeorder"}
]
```

`service`, `cluster`, `op` and `tags` select that span. Give as many as it takes to mean one
request. The traces are a random draw of the requests that match, over the last `trace_hours`.

To draw from page loads instead, for example only those from phones, give the client root. A page
load makes many unrelated backend requests, so name the one you mean under `entry`.

```json
{
  "name": "home-phones", "root": "home_render", "platform": "web", "tags": {"device.type": "phone"},
  "entry": {"service": "api", "tags": {"http.path": "/v1/feeds/home/"}}
}
```

Few page loads carry the request you mean. `draw_factor` says how many to draw for each trace you
want.

## Describe what your tracers leave out

Three settings in `evidence` tell the builder how your tracers record things. Without them the file
is still correct, but one cluster can appear under many names and more time is reported as
`untraced`.

- **`cluster_rewrites`** cut a cluster tag back to the cluster when it also carries a replica set or
  a pod. Each is a regular expression and what to put in its place. The file lists what was merged
  under `merged_names`.
- **`untraced_callees`** say what a client span with no server span under it is. The first rule that
  matches wins. A rule matches on `service`, `name` or `remote` (regular expressions) or on a `tag`,
  and gives a `kind` from the table below. `callee` names the other end, and can use `{service}`,
  `{name}`, `{remote}` and `{tag}`.
- **`aliases`** give a cluster's name in the profiler and in capacity data when it differs from its
  name in traces.

| `kind` | The client span is | Its time counts as |
| --- | --- | --- |
| `storage` | a read or write of a store or a cache | the caller's wait on storage |
| `outside` | a call to a party outside your fleet | the caller's wait on an outside party |
| `cluster` | a call to one of your clusters that does not trace | that cluster's, marked `client_spans_only` |
| `own` | not a call: a step inside the process that the tracer records as a client span | the caller's own work |

A client span that matches no rule is `untraced`, under the name its caller gives the other end.

## Say where cluster facts come from

Traces do not know how full a cluster runs or what it costs. `evidence.sources` lists where that
comes from. Sources are read in order and merged field by field: a later source overrides an
earlier one, and `null` never overrides a value.

The built-in `table` source is a JSON file that somebody fills in.
`cluster-facts.example.json` shows every field.

```json
"sources": [{"type": "table", "path": "cluster-facts.json"}]
```

For clusters that have hosts and instance types but no cost, the builder computes one from
`rates_usd_per_hour` and writes how under `cost_basis`.

To read your own metrics or inventory system, [add a source](#add-a-source-of-your-own).

## Point it at profiles

A cluster gets a profile from the service of the same name in the Studio API (or its name under
`aliases`). When a cluster is not profiled, `proxy_overrides` can name one service that stands in
for it. The builder never picks a profile by a similar name.

- `env_patterns` decide whether a profiled service is `prod`, `canary`, `staging` or `dev`. A
  stand-in that matches none is `stand_in`. The confidence gate holds a finding that rests on
  anything but `prod` for an expert.
- `cost_categories` replace the starter frame patterns of a category, or add a category. The starter
  patterns cover common open-source libraries only, so add the patterns of your own serialization
  and RPC code.
- `frames.app_prefixes` and `frames.app_regexes` say which frames are application code. Without
  them the CPU shares per category are lower bounds.

## Run it

```bash
cd src/gprofiler_indexer/trace_reports
python3 evidence_bundle.py --config config.json --out-dir bundles/2026-12-24
```

The login of the trace store comes from the environment variables named in
`trace_store.username_env` and `trace_store.password_env`.

The script writes `bundle.json` and one pruned profile per cluster under `profiles/`. It prints one
line of coverage and then every entry of `missing`.

For a first look at one surface without the slower sources:

```bash
python3 evidence_bundle.py --config config.json --out-dir out --surface home --traces 10 --no-profiles --no-sources
```

A rerun within the same hour samples the same requests.

## Check the result

1. Read `missing` in the file. Each entry says what a source did not have and for how many
   clusters.
2. Read `surfaces`. `traces` under the number you asked for means the selector matches few requests.
   `request_ms_mean` over `entry_span_ms_mean` means the entry's process works on after its span
   closes, which [the method page](EVIDENCE_BUNDLE_METHOD.md#the-request-path) explains.
3. Read the clusters with the largest `path_share_pct`. A large `untraced_wait_pct` calls for more
   `untraced_callees` rules.

Then hand the file to the analyzers as in
[Run the stations](EFFICIENCY_OPPORTUNITIES.md#run-the-stations). The backend checks its shape when
an analyzer submits it.

A real bundle names your clusters, owners and costs. Keep it where such data may live.

## Add a source of your own

A plugin is a Python file of yours that registers source types. List it under `evidence.plugins` and
name its types under `evidence.sources`.

```python
def register(registry):
    registry.source("site_metrics", lambda options, ctx: read)


def read(names, ctx):
    """names: the clusters of the bundle. Return what you know about them, and say what you do not."""
    clusters = {}
    for name in names:
        clusters[name] = {"owner": "team-of-" + ctx.alias(name), "utilization": {"hosts": 7}}
    return {"clusters": clusters, "rates_usd_per_hour": {}, "missing": ["disk: not collected"]}
```

```json
"plugins": ["site_sources.py"],
"sources": [{"type": "table", "path": "cluster-facts.json"}, {"type": "site_metrics", "label": "site metrics"}]
```

A source returns the same shape as `cluster-facts.example.json`. Every key is optional. `ctx` gives
it the config, the utilization window (`ctx.utilization_start`, `ctx.utilization_end`) and
`ctx.alias(name)`. A source that raises is listed under `missing` and the build goes on.

`registry.profile_source(name, factory)` registers another place to read profiles from, chosen with
`evidence.profile_source.type`. It needs `services()` and `flamegraph(service, start, end)`.

A plugin runs with everything the script can do. List only files you deploy yourself. Cluster names
come from trace tags, which services set themselves, so check a name before you put it into a query.

## Troubleshooting

| What you see | Likely cause | What to do |
| --- | --- | --- |
| `0 usable traces` for a surface | The selector matches no server span that carries the cluster tag. | Check the service name, and that each tag is one the trace store indexes. |
| One cluster under many names | The cluster tag carries a replica set or a pod. | Add a `cluster_rewrites` rule. |
| Most of a cluster's path time is `untraced` | Its calls go to stores or services without server spans. | Add `untraced_callees` rules. |
| A cluster's CPU shares look low, and `unresolved_pct` is over zero | The profile source did not return the whole tree. | Read the shares as lower bounds, or use a source that returns all of it. |
| `cost: no rate for ...` | An instance type has no hourly rate. | Add it to `rates_usd_per_hour` in a source. |
| `profiles: N of M clusters have no profile` | Those clusters are not profiled under their own name. | Profile them, or name a stand-in under `proxy_overrides`. |

## Settings

Everything under `evidence` that the sections above did not cover.

| Setting | Default | What it does |
| --- | --- | --- |
| `traces_per_surface` | 30 | Traces sampled for a surface that does not say. |
| `trace_hours` | 24 | How far back requests are drawn from. |
| `min_trace_age_minutes` | 5 | Leaves out requests whose spans may still be arriving. |
| `profile_hours` | 1 | The window of the CPU profiles. |
| `utilization_days` | 7 | The window handed to sources of cluster facts. |
| `clusters` | none | Clusters to list even when no trace shows them. |
| `max_calls` | 300 | How many call patterns are kept, largest share of the path first. `coverage.calls_left_out` counts the rest. |
