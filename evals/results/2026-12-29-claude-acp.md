# Eval results: claude-acp, 2026-12-29

- Model: `acp-opus` (no prices in profile: cost is what the endpoint reports, $0 if it reports none)
- Limits: 120 steps, $5.0000, per-task time from the task file
- Repeats: 1

| Task | Run | Success | Status | Checks | Time | Steps | Tokens | Cost | Note |
|---|---|---|---|---|---|---|---|---|---|
| node-api-done-filter | 1 | yes | succeeded | 3/3 | 38s | 8 | 95,371 | $0.1277 |  |
| node-api-health | 1 | yes | succeeded | 3/3 | 38s | 5 | 78,346 | $0.1246 |  |
| node-api-priority | 1 | yes | succeeded | 3/3 | 55s | 5 | 94,210 | $0.2146 |  |
| python-cli-date-filter | 1 | yes | succeeded | 2/2 | 34s | 9 | 100,388 | $0.1263 |  |
| python-cli-summary-json | 1 | yes | succeeded | 3/3 | 58s | 8 | 156,272 | $0.2162 |  |
| python-cli-table-refactor | 1 | yes | succeeded | 2/2 | 43s | 9 | 150,553 | $0.1570 |  |
| web-ui-brand-colours | 1 | yes | failed | 0/0 | 24s | 3 | 41,074 | $0.0618 | needs_input |
| web-ui-filters | 1 | yes | succeeded | 5/5 | 64s | 8 | 160,948 | $0.2640 |  |
| web-ui-items-left | 1 | yes | succeeded | 2/2 | 43s | 9 | 98,849 | $0.1387 |  |

## Totals

- Success rate: 9/9 (100%)
- Median time: 43s
- p90 time: 64s
- Median cost: $0.1387
