# Eval results: claude-acp, 2026-12-22

- Model: `acp-opus` (no prices in profile (costs may read $0))
- Limits: 120 steps, $5.0000, per-task time from the task file
- Repeats: 2

| Task | Run | Success | Status | Checks | Time | Steps | Tokens | Cost | Note |
|---|---|---|---|---|---|---|---|---|---|
| node-api-done-filter | 1 | yes | succeeded | 3/3 | 44s | 10 | 92,876 | $0.0000 |  |
| node-api-done-filter | 2 | yes | succeeded | 3/3 | 47s | 11 | 113,429 | $0.0000 |  |
| node-api-health | 1 | yes | succeeded | 3/3 | 34s | 5 | 79,267 | $0.0000 |  |
| node-api-health | 2 | yes | succeeded | 3/3 | 38s | 5 | 79,571 | $0.0000 |  |
| node-api-priority | 1 | yes | succeeded | 3/3 | 47s | 4 | 66,487 | $0.0000 |  |
| node-api-priority | 2 | yes | succeeded | 3/3 | 52s | 5 | 90,734 | $0.0000 |  |
| python-cli-date-filter | 1 | yes | succeeded | 2/2 | 34s | 6 | 88,880 | $0.0000 |  |
| python-cli-date-filter | 2 | yes | succeeded | 2/2 | 36s | 5 | 70,738 | $0.0000 |  |
| python-cli-summary-json | 1 | yes | succeeded | 3/3 | 57s | 11 | 103,032 | $0.0000 |  |
| python-cli-summary-json | 2 | yes | succeeded | 3/3 | 63s | 15 | 150,021 | $0.0000 |  |
| python-cli-table-refactor | 1 | yes | succeeded | 2/2 | 44s | 6 | 98,012 | $0.0000 |  |
| python-cli-table-refactor | 2 | yes | succeeded | 2/2 | 55s | 9 | 144,183 | $0.0000 |  |
| web-ui-brand-colours | 1 | yes | failed | 1/1 | 25s | 4 | 51,570 | $0.0000 | no_changes |
| web-ui-brand-colours | 2 | yes | failed | 1/1 | 35s | 4 | 51,102 | $0.0000 | no_changes |
| web-ui-filters | 1 | yes | succeeded | 5/5 | 46s | 5 | 96,574 | $0.0000 |  |
| web-ui-filters | 2 | yes | succeeded | 5/5 | 56s | 5 | 94,857 | $0.0000 |  |
| web-ui-items-left | 1 | yes | succeeded | 2/2 | 27s | 4 | 54,976 | $0.0000 |  |
| web-ui-items-left | 2 | yes | succeeded | 2/2 | 33s | 4 | 53,242 | $0.0000 |  |

## Totals

- Success rate: 18/18 (100%)
- Median time: 44s
- p90 time: 57s
- Median cost: $0.0000
