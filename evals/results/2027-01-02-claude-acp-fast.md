# Eval results: claude-acp-fast, 2027-01-02

- Model: `acp-sonnet` (no prices in profile: cost is what the endpoint reports, $0 if it reports none)
- Limits: 120 steps, $5.0000, per-task time from the task file
- Repeats: 2

| Task | Run | Success | Status | Checks | Time | Steps | Tokens | Cost | Note |
|---|---|---|---|---|---|---|---|---|---|
| node-api-done-filter | 1 | yes | succeeded | 3/3 | 46s | 9 | 101,868 | $0.0715 |  |
| node-api-done-filter | 2 | yes | succeeded | 3/3 | 43s | 14 | 115,868 | $0.0814 |  |
| node-api-health | 1 | yes | succeeded | 3/3 | 47s | 11 | 105,693 | $0.0720 |  |
| node-api-health | 2 | yes | succeeded | 3/3 | 53s | 11 | 90,074 | $0.0803 |  |
| node-api-priority | 1 | yes | succeeded | 3/3 | 46s | 5 | 73,466 | $0.0823 |  |
| node-api-priority | 2 | yes | succeeded | 3/3 | 62s | 5 | 71,183 | $0.0733 |  |
| node-api-safe-writes | 1 | yes | succeeded | 4/4 | 134s | 10 | 372,950 | $0.3576 |  |
| node-api-safe-writes | 2 | yes | succeeded | 4/4 | 96s | 5 | 86,916 | $0.1525 |  |
| python-cli-date-filter | 1 | yes | succeeded | 2/2 | 46s | 6 | 93,514 | $0.0427 |  |
| python-cli-date-filter | 2 | yes | succeeded | 2/2 | 59s | 6 | 76,559 | $0.0412 |  |
| python-cli-summary-json | 1 | yes | succeeded | 3/3 | 59s | 6 | 114,578 | $0.1026 |  |
| python-cli-summary-json | 2 | yes | succeeded | 3/3 | 85s | 7 | 136,128 | $0.1040 |  |
| python-cli-table-refactor | 1 | yes | succeeded | 2/2 | 54s | 8 | 133,637 | $0.0908 |  |
| python-cli-table-refactor | 2 | yes | succeeded | 2/2 | 72s | 3 | 47,566 | $0.0385 |  |
| python-cli-where | 1 | yes | succeeded | 4/4 | 130s | 14 | 465,597 | $0.3425 |  |
| python-cli-where | 2 | yes | succeeded | 4/4 | 145s | 10 | 276,943 | $0.2820 |  |
| web-ui-brand-colours | 1 | yes | failed | 0/0 | 30s | 3 | 44,711 | $0.0332 | needs_input |
| web-ui-brand-colours | 2 | yes | failed | 0/0 | 54s | 4 | 75,128 | $0.0346 | needs_input |
| web-ui-filters | 1 | yes | succeeded | 5/5 | 85s | 8 | 154,327 | $0.1246 |  |
| web-ui-filters | 2 | yes | succeeded | 5/5 | 55s | 7 | 78,830 | $0.0856 |  |
| web-ui-items-left | 1 | yes | succeeded | 2/2 | 33s | 8 | 66,665 | $0.0486 |  |
| web-ui-items-left | 2 | yes | succeeded | 2/2 | 26s | 5 | 82,017 | $0.0515 |  |

## Totals

- Success rate: 22/22 (100%)
- Median time: 55s
- p90 time: 130s
- Median cost: $0.0808
