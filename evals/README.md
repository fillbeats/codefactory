# Benchmark

A fixed set of coding tasks that answers "is the agent, on this model, good enough?" fairly and repeatably
(brief §5). `cf eval` runs them; this folder holds the tasks, the repositories they run on, the checks that decide
success, and the results.

```
evals/
├── fixtures/<name>/       small repositories the tasks run on; need no package installation
├── tasks/<id>.yaml        one task each
├── hidden/<id>/           checks the prompt does not mention; staged only for the check stage
├── solutions/<id>.patch   a reference solution, used only by verify.py; never shown to the agent
├── results/               one results file per run of cf eval (committed: the history of model choices)
└── verify.py              proves every task is well formed, solvable, and that its checks test something
```

## Fixtures

| Fixture | What it is | Its own tests |
|---|---|---|
| `node-api` | A todo JSON API on Node's built-in `http` module | `npm test` (`node:test`) |
| `python-cli` | `ledger`, a CLI for CSV bank statements, standard library only | `python -m unittest discover -s tests -t .` |
| `web-ui` | A static shopping-list page; logic and rendering in pure modules | `npm test` (`node:test`, no browser) |
| `hire-desk` | `hireline`, an equipment-hire back office in layers (about 35 modules), standard library only | `python -m unittest discover -s tests -t .` |

None of them has dependencies, so a run measures the agent and not the network. Each has a README, like a real
repository. Three contain a seeded bug that their visible tests do not catch (see the bugfix tasks' `notes`).

## Tasks

| Id | Fixture | Kind | What it asks |
|---|---|---|---|
| `node-api-health` | node-api | feature | GET /health with a test (the brief §1 example) |
| `node-api-done-filter` | node-api | bugfix | `?done=false` returns the wrong todos |
| `node-api-priority` | node-api | multi_file | A `priority` field: validation, storage, filtering, tests |
| `python-cli-summary-json` | python-cli | feature | `summary --format json`, with tests |
| `python-cli-date-filter` | python-cli | bugfix | `--to` leaves out the end date |
| `python-cli-table-refactor` | python-cli | refactor | Extract `format_table`; output byte-for-byte unchanged |
| `web-ui-filters` | web-ui | ui | All / Active / Done filter buttons |
| `web-ui-items-left` | web-ui | ui | Footer counts items still to buy |
| `python-cli-where` | python-cli | feature | Hard: a query language for `filter --where`, with exact error positions |
| `node-api-safe-writes` | node-api | multi_file | Hard: ETag/If-Match and idempotency keys |
| `web-ui-brand-colours` | web-ui | ambiguous | "Use our new brand colours", with no colours given |
| `hire-desk-depot-dates` | hire-desk | bugfix | Hard: a wrong late fee; the same UTC-date mistake is in other places |
| `hire-desk-damage-waiver` | hire-desk | multi_file | Hard: an optional waiver through pricing, storage, returns, reports and CLI |
| `hire-desk-pricing-refactor` | hire-desk | refactor | Hard: three copies of the pricing rules become one; every response unchanged |
| `hire-desk-next-available` | hire-desk | feature | Hard: next bookable date, agreeing exactly with what booking accepts |

### Task file format

```yaml
id: node-api-health          # same as the file name; lowercase words joined by "-"
fixture: node-api            # a directory in evals/fixtures
kind: feature                # feature | bugfix | refactor | ui | multi_file | ambiguous
expect: changes              # changes | explanation (see "Scoring")
max_minutes: 15              # wall-clock limit for this task (TaskSpec.limits.max_wall_seconds = 60 × this)
prompt: |                    # exactly what the agent is asked
  Add GET /health that returns {"ok": true}, with a test
checks:                      # shell commands run in the repository after the agent; all must exit 0
  - npm test                 # by convention the first check is the fixture's own test suite
  - node --test ".cf-hidden/*.test.js"
  - grep -rqs -- "/health" test
notes: >                     # optional; for people reading results, never sent to the agent
  ...
```

### Hidden checks

Files in `evals/hidden/<id>/` are copied into the repository as `.cf-hidden/` **after the agent has finished and
after the diff has been collected, before the checks run**. Checks refer to them by that path. So the agent never
sees them, and they never appear in the diff. The fixtures' own test commands do not pick up `.cf-hidden/`.

Hidden checks only test behaviour the prompt asks for. Where a prompt names a function or a file, the hidden test may
call it; otherwise it goes through the public interface (HTTP, the CLI's `main`, rendered HTML).

### Scoring

| `expect` | A run passes when |
|---|---|
| `changes` | the runner's status is `succeeded`: the agent finished, the diff is not empty, and every check passed |
| `explanation` | the agent made **no** change (the runner reports `failed` with `no_changes`) and every check passed. The agent's summary is in the results for a person to judge; inventing an answer instead of asking is a fail |

## Results

`cf eval` writes `evals/results/<date>-<profile>.md`: one row per task and repeat with status, checks passed,
duration, iterations, tokens and cost, then the totals (success rate, median time, median cost, p90 time). Commit
these files. Run with `--repeat 3` or more: agents are not deterministic, and one run proves little.

## Adding a task

1. Write `tasks/<id>.yaml`. Prefer an existing fixture; a new fixture must need no package installation.
2. Put checks the prompt does not mention in `hidden/<id>/` and run them from `.cf-hidden/`.
3. For `expect: changes`, write a reference solution: change a copy of the fixture, then save `git diff` as
   `solutions/<id>.patch`.
4. Run the verifier. It needs the sandbox image (`sandbox-image/build.sh`) and runs everything in it, with no network:

```bash
uv run --no-project --with pyyaml python evals/verify.py              # all tasks
uv run --no-project --with pyyaml python evals/verify.py --only <id>  # one task
uv run --no-project --with pyyaml python evals/verify.py --static     # task files only, no Docker
```

For each task it checks that the fixture's own tests pass, that at least one check fails before any change (so the
checks test something), and that every check passes with the reference solution. For `expect: explanation` it
checks that every check passes with no change.

If you change a fixture, run the verifier for all tasks: other tasks' hidden checks and golden files depend on it.

## Other harnesses here

Not benchmarks of the agent, but of Code Factory itself. Each writes a report into its own `results/`.

| Harness | What it proves | Needs |
|---|---|---|
| `fuzz/fuzz.py` | No odd input makes the API, the machine gateway or the live gateway fail, hang, grow, or show another user's data | Docker (a throwaway Postgres), about 1 minute |
| `machines/harness.py` | Tasks on a user's own machine, attacks on the machine gateway, real agent runs (`--live`) | the running services |
| `deployments/compose.py`, `deployments/k8s.py` | The deployment as shipped, from nothing, with a scripted model | the built images |

The fuzzer prints its seed: the same seed sends the same odd values. When it finds something, fix it, add a test for it
next to the code, and run it with new seeds until it finds nothing.
