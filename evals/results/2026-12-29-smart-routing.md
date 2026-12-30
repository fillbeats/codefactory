# Smart routing compared, 2026-12-29

11 tasks, **one run each**, four set-ups, through a local Vizhi with smart routing. Agents are not deterministic: one run
shows the direction for the ordinary tasks and settles nothing for the two hard ones.

Models: small `GLM-5.3-Flash`, strong `GLM-5.4`, classifier `Qwen3-30B-A3B-Instruct-2507`. Cost is at list prices per
million tokens in/out ($0.075/$0.25, $1.40/$4.40, $0.09/$0.30), without cache discounts.

| Set-up | Passed | Tokens, 9 ordinary tasks | Tokens, 2 hard tasks | Tokens, all | Cost, all |
|---|---|---|---|---|---|
| Strong model for everything, full prompt | 11/11 | 1,981,938 | 844,979 | 2,826,917 | $4.27 |
| Routing only, full prompt | 11/11 | 1,416,382 | 1,060,957 | 2,494,781 | $2.28 |
| `smart`: routing and compact prompt | 11/11 | 1,109,728 | 1,432,364 | 2,568,560 | $2.80 |
| Small model for everything, compact prompt | 9/11 | 871,577 | 202,798 (both failed) | 1,074,375 | $0.11 |

"All" includes the classifier: 17,442 tokens for routing only and 26,468 for `smart`.

## What it shows

- Ordinary tasks: `smart` used 44% fewer tokens and cost 90% less than the strong model, and passed all nine.
- Hard tasks: `smart` used 70% **more** tokens. All of that is `node-api-safe-writes` (857,630 against 260,547): malformed
  edits, five condensations, and re-reading. Whether the compact prompt causes this is not known.
- The small model alone failed both hard tasks (`agent_stuck`), and was the cheapest by far on the ordinary ones.
- The classifier sent two one-line bug fixes (`node-api-done-filter`, `python-cli-date-filter`) to the strong model. The small
  one solves both.

## Tokens per task

| Task | Strong model for everything, old prompt | Routing only, old prompt | `smart` profile: routing + short prompt | Small model for everything, short prompt |
|---|---|---|---|---|
| `node-api-done-filter` | 130,430 | 219,146 | 50,048 | 77,956 |
| `node-api-health` | 70,177 | 134,810 | 62,233 | 53,309 |
| `node-api-priority` | 348,944 | 163,741 | 191,121 | 126,548 |
| `python-cli-date-filter` | 133,360 | 100,897 | 41,743 | 80,216 |
| `python-cli-summary-json` | 230,957 | 191,725 | 140,226 | 109,306 |
| `python-cli-table-refactor` | 370,158 | 227,019 | 324,512 | 93,499 |
| `web-ui-brand-colours` | 64,460 | 67,758 | 27,762 | 27,811 |
| `web-ui-filters` | 472,798 | 149,849 | 181,725 | 188,194 |
| `web-ui-items-left` | 160,654 | 161,437 | 90,358 | 114,738 |
| `node-api-safe-writes` (hard) | 260,547 | 503,995 | 857,630 | **failed** 112,192 |
| `python-cli-where` (hard) | 584,432 | 556,962 | 574,734 | **failed** 90,606 |