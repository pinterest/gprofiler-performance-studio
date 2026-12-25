# Frozen test set: serving demo

Synthetic evidence for a made-up serving stack. No real service, cluster, owner or cost appears here.

| File | What it is |
|---|---|
| `bundle.json` | The evidence file: time windows, eight clusters, two call groups. |
| `result.json` | What a correct analyzer run reports from it: 17 findings, notes, coverage, totals and the deep dive list. |
| `wrong_findings.json` | 22 findings that are wrong in a way code can tell from the evidence. Each says why in `why_wrong`. |

The numbers in `result.json` were worked out by hand from `bundle.json`, not by the code they test:
a cluster's freed share is `1 - max(cpu_avg / 60, cpu_p95 / 75)`, and its dollars are its cost times that share.

Of the 17 findings, 12 apply, 3 are not concluded and 2 do not apply. These are there on purpose:

| Finding | What the evidence says | Conclusion |
|---|---|---|
| `g1-upload-spool` | Runs cold, and its disks are busy 55% of the time. With the hosts its CPU could spare gone, that is 165%. | Does not apply. |
| `g1-kv-cache` | Runs cold, and each host holds a shard. Nothing says how many are spare replicas. | Not concluded. |
| `g1-ranker-serde` | CPU in serialization, in a cluster with 3% of the request. | Applies, as a cost saving only. |
| `g1-ranker-compression` | CPU in compression, in the same cluster. Nothing says what its data costs to move. | Not concluded. |
| `g1-notif-worker-logging_metrics` | CPU in logging, in a cluster where the request waits on an outside party. | Applies, as a cost saving only. |
| `g2-search-root-compression` | $60,000 of CPU in compression. Uncompressed, the data costs $98,550 a year more to move. | Does not apply. |
| `g2-feed-api-compression` | CPU in compression. Nothing says how much data it compresses or what a gigabyte costs. | Not concluded. |

A change to the rule index or to an analyzer's checks is released only if
`tests/spec/backend/opportunities/test_opportunity_checks_spec.py` still passes: every finding in `result.json` passes the
recompute check, and every finding in `wrong_findings.json` fails it. To score an analyzer (a skill run by an agent)
against the set, see `scripts/opportunities/opportunities_cli.py score`.
