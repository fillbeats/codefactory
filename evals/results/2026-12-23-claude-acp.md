# Eval results: claude-acp, 2026-12-23

- Model: `acp-opus` (no prices in profile: cost is what the endpoint reports, $0 if it reports none)
- Limits: 120 steps, $5.0000, per-task time from the task file
- Repeats: 2

| Task | Run | Success | Status | Checks | Time | Steps | Tokens | Cost | Note |
|---|---|---|---|---|---|---|---|---|---|
| node-api-done-filter | 1 | yes | succeeded | 3/3 | 35s | 8 | 97,427 | $0.1385 |  |
| node-api-done-filter | 2 | yes | succeeded | 3/3 | 34s | 8 | 78,299 | $0.1203 |  |
| node-api-health | 1 | yes | succeeded | 3/3 | 30s | 7 | 56,383 | $0.0933 |  |
| node-api-health | 2 | yes | succeeded | 3/3 | 36s | 8 | 120,813 | $0.1016 |  |
| node-api-priority | 1 | yes | succeeded | 3/3 | 42s | 7 | 86,408 | $0.1935 |  |
| node-api-priority | 2 | yes | succeeded | 3/3 | 69s | 16 | 159,690 | $0.3580 |  |
| python-cli-date-filter | 1 | yes | succeeded | 2/2 | 35s | 9 | 115,061 | $0.1389 |  |
| python-cli-date-filter | 2 | yes | succeeded | 2/2 | 28s | 7 | 76,633 | $0.0864 |  |
| python-cli-summary-json | 1 | yes | succeeded | 3/3 | 47s | 11 | 122,918 | $0.1790 |  |
| python-cli-summary-json | 2 | yes | succeeded | 3/3 | 42s | 8 | 80,682 | $0.1468 |  |
| python-cli-table-refactor | 1 | yes | succeeded | 2/2 | 37s | 8 | 125,021 | $0.1398 |  |
| python-cli-table-refactor | 2 | yes | succeeded | 2/2 | 49s | 11 | 52,004 | $0.1541 |  |
| web-ui-brand-colours | 1 | yes | failed | 0/0 | 27s | 2 | 36,088 | $0.0481 | needs_input |
| web-ui-brand-colours | 2 | yes | failed | 0/0 | 23s | 3 | 36,850 | $0.0342 | needs_input |
| web-ui-filters | 1 | yes | succeeded | 5/5 | 45s | 6 | 114,977 | $0.2076 |  |
| web-ui-filters | 2 | yes | succeeded | 5/5 | 45s | 5 | 98,394 | $0.1864 |  |
| web-ui-items-left | 1 | yes | succeeded | 2/2 | 33s | 6 | 87,195 | $0.0981 |  |
| web-ui-items-left | 2 | yes | succeeded | 2/2 | 27s | 6 | 56,659 | $0.0833 |  |

## Totals

- Success rate: 18/18 (100%)
- Median time: 36s
- p90 time: 49s
- Median cost: $0.1387
