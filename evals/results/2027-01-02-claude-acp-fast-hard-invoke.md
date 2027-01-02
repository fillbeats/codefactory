# Eval results: claude-acp-fast, 2027-01-02

- Model: `acp-sonnet` (no prices in profile: cost is what the endpoint reports, $0 if it reports none)
- Limits: 120 steps, $5.0000, per-task time from the task file
- Repeats: 3

| Task | Run | Success | Status | Checks | Time | Steps | Tokens | Cost | Note |
|---|---|---|---|---|---|---|---|---|---|
| hire-desk-damage-waiver | 1 | yes | succeeded | 4/4 | 115s | 14 | 211,364 | $0.2654 |  |
| hire-desk-damage-waiver | 2 | yes | succeeded | 4/4 | 107s | 14 | 243,191 | $0.2613 |  |
| hire-desk-damage-waiver | 3 | yes | succeeded | 4/4 | 117s | 23 | 266,708 | $0.2946 |  |
| hire-desk-depot-dates | 1 | yes | succeeded | 2/2 | 75s | 6 | 144,369 | $0.1215 |  |
| hire-desk-depot-dates | 2 | yes | succeeded | 2/2 | 68s | 7 | 134,223 | $0.0965 |  |
| hire-desk-depot-dates | 3 | yes | succeeded | 2/2 | 71s | 8 | 164,838 | $0.1047 |  |
| hire-desk-next-available | 1 | yes | succeeded | 4/4 | 131s | 9 | 282,265 | $0.2910 |  |
| hire-desk-next-available | 2 | yes | succeeded | 4/4 | 159s | 21 | 486,184 | $0.3636 |  |
| hire-desk-next-available | 3 | yes | succeeded | 4/4 | 93s | 9 | 189,160 | $0.2174 |  |
| hire-desk-pricing-refactor | 1 | yes | succeeded | 2/2 | 70s | 8 | 130,531 | $0.1223 |  |
| hire-desk-pricing-refactor | 2 | yes | succeeded | 2/2 | 54s | 6 | 137,567 | $0.1133 |  |
| hire-desk-pricing-refactor | 3 | yes | succeeded | 2/2 | 95s | 6 | 130,653 | $0.1031 |  |

## Totals

- Success rate: 12/12 (100%)
- Median time: 94s
- p90 time: 131s
- Median cost: $0.1699
