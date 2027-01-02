# Eval results: claude-acp-fast, 2027-01-02

- Model: `acp-sonnet` (no prices in profile: cost is what the endpoint reports, $0 if it reports none)
- Limits: 120 steps, $5.0000, per-task time from the task file
- Repeats: 3

| Task | Run | Success | Status | Checks | Time | Steps | Tokens | Cost | Note |
|---|---|---|---|---|---|---|---|---|---|
| hire-desk-damage-waiver | 1 | yes | succeeded | 4/4 | 113s | 16 | 160,416 | $0.2974 |  |
| hire-desk-damage-waiver | 2 | yes | succeeded | 4/4 | 100s | 10 | 250,709 | $0.2376 |  |
| hire-desk-damage-waiver | 3 | yes | succeeded | 4/4 | 143s | 14 | 577,873 | $0.4182 |  |
| hire-desk-depot-dates | 1 | yes | succeeded | 2/2 | 76s | 6 | 149,416 | $0.1599 |  |
| hire-desk-depot-dates | 2 | yes | succeeded | 2/2 | 92s | 11 | 276,293 | $0.1624 |  |
| hire-desk-depot-dates | 3 | yes | succeeded | 2/2 | 60s | 7 | 138,847 | $0.0917 |  |
| hire-desk-next-available | 1 | yes | succeeded | 4/4 | 100s | 8 | 200,654 | $0.2182 |  |
| hire-desk-next-available | 2 | no | failed | 3/4 | 86s | 8 | 256,686 | $0.2016 | checks_failed |
| hire-desk-next-available | 3 | yes | succeeded | 4/4 | 127s | 10 | 398,203 | $0.3001 |  |
| hire-desk-pricing-refactor | 1 | yes | succeeded | 2/2 | 94s | 9 | 227,533 | $0.1907 |  |
| hire-desk-pricing-refactor | 2 | yes | succeeded | 2/2 | 84s | 10 | 228,889 | $0.1901 |  |
| hire-desk-pricing-refactor | 3 | yes | succeeded | 2/2 | 77s | 6 | 180,565 | $0.1423 |  |

## Totals

- Success rate: 11/12 (92%)
- Median time: 93s
- p90 time: 127s
- Median cost: $0.1961
