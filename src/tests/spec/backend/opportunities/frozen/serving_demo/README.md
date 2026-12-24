# Frozen test set: serving demo

Synthetic evidence for a made-up serving stack. No real service, cluster, owner or cost appears here.

| File | What it is |
|---|---|
| `bundle.json` | The evidence file: time windows, seven clusters, two call groups. |
| `result.json` | What a correct analyzer run reports from it: eight findings, notes, coverage and totals. |
| `wrong_findings.json` | Findings that are wrong in a way code can tell from the evidence. Each says why in `why_wrong`. |

The numbers in `result.json` were worked out by hand from `bundle.json`, not by the code they test:
a cluster's freed share is `1 - max(cpu_avg / 60, cpu_p95 / 75)`, and its dollars are its cost times that share.

A change to the rule index or to an analyzer's checks is released only if
`tests/spec/backend/opportunities/test_opportunity_checks_spec.py` still passes: every finding in `result.json` passes the
recompute check, and every finding in `wrong_findings.json` fails it. To score an analyzer (a skill run by an agent)
against the set, see `scripts/opportunities/opportunities_cli.py score`.
