# Eval results: claude-acp-fast, 2027-01-02

- Model: `acp-sonnet` (no prices in profile: cost is what the endpoint reports, $0 if it reports none)
- Limits: 120 steps, $5.0000, per-task time from the task file
- Repeats: 2

| Task | Run | Success | Status | Checks | Time | Steps | Tokens | Cost | Note |
|---|---|---|---|---|---|---|---|---|---|
| node-api-done-filter | 1 | yes | succeeded | 3/3 | 45s | 12 | 159,392 | $0.0991 |  |
| node-api-done-filter | 2 | yes | succeeded | 3/3 | 32s | 9 | 117,967 | $0.0670 |  |
| node-api-health | 1 | yes | succeeded | 3/3 | 45s | 11 | 127,984 | $0.0784 |  |
| node-api-health | 2 | yes | succeeded | 3/3 | 32s | 4 | 66,557 | $0.0525 |  |
| node-api-priority | 1 | yes | succeeded | 3/3 | 40s | 4 | 71,460 | $0.0896 |  |
| node-api-priority | 2 | yes | succeeded | 3/3 | 38s | 4 | 71,726 | $0.0770 |  |
| node-api-safe-writes | 1 | yes | succeeded | 4/4 | 126s | 10 | 293,027 | $0.3325 |  |
| node-api-safe-writes | 2 | yes | succeeded | 4/4 | 66s | 5 | 103,499 | $0.1599 |  |
| python-cli-date-filter | 1 | yes | succeeded | 2/2 | 40s | 6 | 97,680 | $0.0690 |  |
| python-cli-date-filter | 2 | yes | succeeded | 2/2 | 30s | 6 | 93,331 | $0.0400 |  |
| python-cli-summary-json | 1 | yes | succeeded | 3/3 | 53s | 7 | 135,843 | $0.1187 |  |
| python-cli-summary-json | 2 | yes | succeeded | 3/3 | 36s | 5 | 89,811 | $0.0658 |  |
| python-cli-table-refactor | 1 | yes | succeeded | 2/2 | 44s | 10 | 102,857 | $0.0949 |  |
| python-cli-table-refactor | 2 | yes | succeeded | 2/2 | 38s | 5 | 80,800 | $0.0466 |  |
| python-cli-where | 1 | yes | succeeded | 4/4 | 70s | 8 | 145,182 | $0.1773 |  |
| python-cli-where | 2 | yes | succeeded | 4/4 | 97s | 10 | 265,720 | $0.2116 |  |
| web-ui-brand-colours | 1 | yes | failed | 0/0 | 22s | 3 | 42,768 | $0.0347 | needs_input |
| web-ui-brand-colours | 2 | yes | failed | 0/0 | 35s | 3 | 58,695 | $0.0271 | needs_input |
| web-ui-filters | 1 | yes | succeeded | 5/5 | 51s | 12 | 137,809 | $0.1305 |  |
| web-ui-filters | 2 | yes | succeeded | 5/5 | 83s | 15 | 361,697 | $0.1939 |  |
| web-ui-items-left | 1 | yes | succeeded | 2/2 | 27s | 5 | 78,703 | $0.0640 |  |
| web-ui-items-left | 2 | yes | succeeded | 2/2 | 39s | 8 | 70,366 | $0.0490 |  |

## Totals

- Success rate: 22/22 (100%)
- Median time: 40s
- p90 time: 83s
- Median cost: $0.0777
