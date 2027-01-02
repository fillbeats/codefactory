# Decisions

Each entry records a decision, why it was made, what it costs, and when to look at it again. Add new entries at the
end with the next number. To change a decision, add a new entry that replaces the old one and mark the old one
"Replaced by D-n". Do not edit history.

---

## D-1. Python 3.12+, one `uv` workspace monorepo

**Decision.** Code Factory is written in Python (3.12 minimum), as one repository managed with `uv` workspaces.
Packages live under the `codefactory.*` namespace.

**Why.**
- The agent engine is the OpenHands SDK in Python. Its Python API is the reference implementation: building the
  agent (tools, condenser, prompts), `RemoteConversation`, workspaces, events, cost tracking and limits all live
  there. The TypeScript client in beats is built for the Canvas UI and passes the agent spec through as untyped JSON.
  We would have to rebuild agent configuration by hand and track upstream changes ourselves.
- The worker, the part closest to the agent, is the hardest part. It should be in the agent's language.
- The team already runs Python services (Vizhi and Memora are FastAPI). beats uses `uv` too.
- One language for the whole service keeps tooling, CI and agent instructions simple.

**Costs.** Superfill is TypeScript, so contracts cross a language boundary. Handled by D-10 (JSON Schema export).

**Revisit when.** Never for the worker. The API could in theory be another language later; it only depends on
contracts.

## D-2. The OpenHands agent-server (beats) is the agent engine, behind one adapter package

**Decision.** The coding agent is the beats agent-server, running inside each sandbox and driven through the Python
SDK's `RemoteWorkspace` and `RemoteConversation`. Only `codefactory.agent` may import `openhands.*`.

**Why.** It is a mature coding agent (terminal, file editing, task tracking, context condensing, limits, cost
tracking, a REST/WebSocket server built for sandboxes). Building our own loop would take months and be worse.
Keeping it behind one package means an upstream API change, or a change of engine, touches one place.

**Costs.** We follow upstream's release pace for the server and SDK.

**Revisit when.** Upstream changes license or direction, or a far better engine appears. The `AgentSession` boundary
makes that a contained change.

## D-3. SDK version and agent-server image version are always the same, pinned to one beats commit

**Decision.** `openhands-sdk`, `openhands-tools` and `openhands-workspace` are installed from `fillbeats/beats` at
one pinned commit, and the sandbox image is built from the agent-server image of the same version. At runtime, the
runner reads the server's version from `GET /server_info` and refuses to run on a mismatch unless explicitly
overridden.

**Why.** The SDK serializes the agent spec and reads events. A client and server from different versions fail in
subtle ways: unknown fields, changed event shapes.

**Costs.** Upgrading means bumping both together and running the evals.

**Revisit when.** Our fork diverges from upstream (custom tools or server changes). Then the sandbox image must be
built from the fork with beats' own image build instead of being based on the upstream image. The Dockerfile already
takes the base image as a build argument.

## D-4. Code Factory has its own event vocabulary

**Decision.** OpenHands events are mapped to `TaskEvent` (`codefactory.contracts`) inside `codefactory.agent`.
Nothing outside that package sees OpenHands event types. Raw events are still saved as an artifact for debugging.

**Why.** Superfill, the mobile app and the database depend on events. They must not break when upstream renames an
event class or field.

**Costs.** A mapping layer to maintain. Unknown upstream events map to kind `other` and are not shown to users.

## D-5. The orchestrator owns git; the agent never commits or pushes

**Decision.** The agent is told to leave its changes in the working tree. The orchestrator records a baseline before
the agent starts, then diffs, runs checks, and (from step 2) commits and pushes.

**Why.** Approval before push, clean commit messages, branch policy and auditability all need one owner. It also
means the agent never needs push credentials during its run (from step 2, tokens are used only by the orchestrator's
git step).

**Costs.** The agent cannot make several meaningful commits. Acceptable; one reviewed change per task is the
product.

## D-6. One sandbox per task, repo copied in, no host mounts

**Decision.** Every task gets a fresh container from the sandbox image. The repository is copied into
`/workspace/project` (step 1: from a local path; step 2: cloned inside the sandbox). No host directories are mounted.
Containers run as the image's non-root user, with CPU, memory and process limits. The agent server's port is
published on `127.0.0.1` only. Every container carries labels `codefactory.task_id`, `codefactory.owner` and
`codefactory.expires_at`.

**Why.** User code is untrusted. A shared or mounted sandbox lets one task affect another, or the host.

**Costs.** Start-up time per task (image pull, copy, dependency install). Warm pools come in step 6.

## D-7. Async interfaces; the synchronous SDK runs in worker threads

**Decision.** Public interfaces (`SandboxProvider`, `RepoSource`, `AgentSession`, `TaskRunner`, sinks) are
`async`. The OpenHands SDK and the Docker SDK are synchronous; their calls run through `asyncio.to_thread`, and SDK
callbacks are bridged into an `asyncio.Queue`.

**Why.** The worker and API (steps 2–3) are asyncio services that supervise many tasks at once. Designing async now
avoids a rewrite.

**Costs.** Care with thread safety at the bridge. Covered by tests with a fake session.

## D-8. Step 1 passes a dedicated Vizhi token into the sandbox (accepted risk)

**Decision.** The agent's model calls happen inside the agent-server, so the LLM settings, including the API key,
travel in the agent spec to the sandbox. Step 1 uses a **dedicated Code Factory token on Vizhi with its own budget**,
never Superfill's token, and never logs it.

**Why.** It is how the agent-server works, and it is fine for local, trusted repositories.

**Costs.** Code running in the sandbox could read the token. Not acceptable for user repositories.

**Revisit when.** Step 5, before real users. Replace with a per-task token or a model-access proxy (`ModelAccess`
interface) so the long-lived key never enters a sandbox.

## D-9. Configuration: settings from the environment, agent profiles as YAML

**Decision.** Process settings come from environment variables with the prefix `CF_`, loaded by pydantic-settings
in `codefactory.core`. Agent behaviour (model, tools, limits, prompt additions) lives in YAML profiles under
`profiles/`, validated by the `AgentProfile` contract. Secrets are referenced by environment variable name in
profiles, never written into them.

**Why.** Trying another model or limit is a profile change, not a code change. The evals compare profiles.

## D-10. Contracts are Pydantic models, exported as JSON Schema for Superfill

**Decision.** The models in `codefactory.contracts` are the single source of truth. From step 4, `cf contracts export`
writes JSON Schema, and Superfill generates TypeScript types from it, with a test on each side.

**Why.** Two hand-written copies in two languages drift.

## D-11. Queue technology is decided in step 3

**Decision.** No queue in steps 1–2. Step 3 introduces a `TaskQueue` interface and chooses the implementation
(candidates: a Postgres-based queue, a Redis-based queue, or a durable workflow engine) based on what steps 1–2
taught about task length, retries and cancellation.

**Why.** Choosing before we know how long tasks run and how they fail would be guessing.

## D-12. Code Factory never takes its configuration from the repository it works on

**Decision.** Three rules, added at integration after review (contracts 1.2.0):

1. A profile may only name `CF_*` environment variables for its model URL and key (`ModelRef.base_url_env`,
   `api_key_env`).
2. `.env` and `.env.*` are in `DEFAULT_REPO_EXCLUDES`: local secrets are not copied into the sandbox.
3. `cf run` refuses (`config_inside_repo`) when the `.env` or `profiles/` it would read lies inside `--repo`.

**Why.** `.env` and `profiles/` are read from the current directory (D-9). Run inside an untrusted clone, the clone
could otherwise choose the endpoint our API key is sent to, or name any other secret in the environment as the "API
key". Rule 1 is a tightening of 1.1.0: accepted as a minor bump because no profile outside this repository exists yet.

**Later.** From step 2 (worker), configuration comes from a Code Factory home directory or the deployment, never the
current directory; D-9's local `.env` stays a developer convenience only.

## D-13. The queue is Postgres (resolves D-11)

**Decision.** A `jobs` table, claimed with `SELECT … FOR UPDATE SKIP LOCKED` and leases that workers renew. Fairness
(oldest first, at most `per_user_running` running tasks per user) is part of the claim query.

**Why.** Step 1 showed tasks run for minutes and fail in ways that need a retry or a clean failure; leases cover
both. Postgres is already required for tasks and events, so this adds no infrastructure. Throughput needs are tiny
(tasks per minute, not per millisecond).

## D-14. The API is FastAPI, and it only stores and enqueues

**Decision.** `apps/api` is FastAPI on uvicorn. It never imports the runner, agent, sandbox or repo packages
(import-linter contract), so it deploys small and its latency never depends on Docker or the agent.

## D-15. Delivery goes through a git bundle

**Decision.** The runner commits the change inside the sandbox and keeps `git bundle <base>..<branch>` as an artifact;
the sandbox is destroyed. After approval, the worker pushes from a temporary bare repository on its own host
(fetch the base commit, fetch the bundle, push the branch), then opens the pull request.

**Why.** Approval can take hours; keeping a 4 GB sandbox alive for it is waste. No checkout happens on the host, so
repository hooks and filters never run outside the sandbox.

## D-16. Credentials never stay in a sandbox

**Decision.** The clone token reaches the sandbox only as a 0600 file read by a `GIT_ASKPASS` helper, used before the
agent starts and deleted; remotes carry no credentials; pushes happen on the worker host (D-15). From step 5 the
model key is replaced by a per-task token for Code Factory's model proxy, which closes D-8's accepted risk.

## D-17. Fixes from the step 2–6 review (2026-12-20)

**Decision.** (1) Only the exact commit made from the agent's diff is bundled and pushed: the runner refuses to
bundle a branch the checks changed, and the host push refuses a bundle whose tip is not the approved commit or is
more than one commit on the base. (2) Workspace secrets reach checks only with `CF_SANDBOX_NETWORK=allowlist`, and
the agent's model token is revoked before the checks; the vault documents that checks can see the values. (3) The
tool-call signature covers the tool name: `"<timestamp>.<tool_name>.<raw body>"` (Superfill and Code Factory). (4) A
terminal task status never changes again (store rule), and a cancel wins over any push not yet made. (5) Network
errors during a push are retried. (6) Bundles are deleted when a delivery ends; the reaper sweeps the rest. (7) A
model grant is revoked by its own token, so a stale clean-up cannot end a newer run's grant.

**Why.** Each closes a confirmed path in the independent review: pushing content the user did not approve,
leaking secrets to agent-written code, bypassing Superfill's confirmation by replay, reviving cancelled tasks.

## D-18. Code Factory works on existing branches like a developer (contracts 1.7.0, 2026-12-20)

**Decision.** A task can continue on an existing branch (`create_task.branch`, `GitHubRepoSource.work_branch`,
`Delivery.branch`), typically a pull request's branch when CI failed or a reviewer asked for changes:
- the clone starts from that branch's latest commit when it exists (else from the base branch, and the branch is new);
- the agent is told the branch already holds earlier work and to build on it;
- after approval the commit is pushed on top. If the branch moved meanwhile (someone pushed), the change is replayed on
  its new tip with `git merge-tree --write-tree` + `git commit-tree` in the temporary bare repository. If both changed
  the same lines the push stops (`branch_conflict`) and nothing is overwritten;
- an open pull request for the branch is updated (it gets a comment saying what changed), not duplicated. Without one,
  a pull request is opened into the requested base or the repository's default branch;
- pushing straight to the base branch is allowed when the user asked for it (the approval card says so). GitHub's
  branch protection still applies (`branch_protected`);
- a new branch whose name was taken by other work is pushed as `<branch>-2`, `-3`… instead of failing.

This replaces D-15's "a branch that exists with other commits is refused (`branch_exists`)" and the runner's "the
delivery branch must not be the base branch" (`bad_branch`). Pushes still never force.

**Why.** The user's product decision: GitHub events reach the user through Superfill, which discusses them. When the
user says "fix it", Code Factory should behave like a developer on the team: update the pull request, build on
teammates' commits, and say what it is about to do rather than refuse. Refusing existing branches made every follow-up
a new branch and a duplicate pull request.

**Safety kept.** Nothing is force-pushed or overwritten. The user approves every push and sees where it goes. The host
still never checks out repository content: `merge-tree` works on objects only, with built-in merge drivers (git
config comes only from the worker's environment, so a repository's `.gitattributes` cannot name a custom driver).

## D-19. A model over the Agent Client Protocol, besides Vizhi (2026-12-22)

**Decision.** `codefactory.acpmodel` is an OpenAI-compatible chat-completions bridge whose replies come from an ACP
agent (by default `@agentclientprotocol/claude-agent-acp`, i.e. Claude), with the `claude-acp` profile pointing at it.
Code Factory does not change: the agent still sees an OpenAI endpoint with native tool calls. The ACP agent runs with
no tools, no settings files and no MCP servers (`tools: []`, `settingSources: []`, `strictMcpConfig`, claude.ai
connectors off), and the coding agent's system prompt replaces its own; tools are described in the system prompt and
called as `<tool_call>` JSON blocks, which the bridge turns into tool calls (a bad block is sent back for a corrected
reply, at most twice). One ACP session per conversation, found by a fingerprint of the history, so a step sends only
the new messages and the prompt cache does the rest.

**Why.** Evals and development without a Vizhi token, and a second, strong model to compare against. The bridge is
the same kind of seam as the model proxy (D-16): nothing above `agent` knows where replies come from.

**Limits, accepted for now.** Local use only (the bridge key is a local secret; it listens on 127.0.0.1). Cost is
what the ACP agent reports; the bridge returns it as `usage.cost`, which the SDK and the model proxy charge when the
profile has no prices (D-20), so `max_budget_usd` works. Model names avoid "claude" (`acp-opus`, …) so the SDK sends
plain OpenAI requests.

## D-20. Fixes from the harness evaluation with Claude over ACP (2026-12-22)

The evaluation (testfactory `evals/REPORT.md`) found these; each fix has a test that fails without it.

- **Unfinished work is never delivered (F1).** `AgentOutcome.wrapped_up` marks a run that finished only in the
  step-limit wrap-up. For a change, the runner turns it into `max_iterations`: not committed, not checked, `failed`,
  diff saved, resumable, the agent's report kept as the summary. A question's wrap-up answer is unchanged.
- **The model key cannot be read inside a sandbox (F2).** The agent-server runs non-dumpable (`sandbox-image/nodump`),
  so the agent's commands (same user) cannot read its memory or environ. Sandboxes get only the session key's SHA-256
  (`OH_SESSION_API_KEY_HASHES_0`). `cf doctor` warns while `CF_MODEL_PROXY` is off; the proxy now works with any
  endpoint profile (sandbox-facing URLs are reached on loopback; reported `usage.cost` is charged without prices).
- **Nothing waits for a person (F3).** Sandboxes get `CI=true`, `npm_config_yes=false`, `GIT_TERMINAL_PROMPT=0` and
  friends; a terminal call returns after at most 60 s whatever timeout the model asks for
  (`max_observation_wait_seconds`); the task prompt forbids interactive commands.
- **Ask instead of guessing (F4).** D-18's "choose the most reasonable reading" stays for unclear details. For facts
  only the user has (colours, URLs, credentials, names), the agent changes nothing and finishes with `QUESTION: …`;
  the task fails with error code `needs_input` (status values unchanged), the card and `data.needs_input` carry the
  question, and `resume_task` refuses it (start again with the answer).
- **Cost is real for every endpoint (F5)** and **`cf doctor` is provider-neutral (F6)**, see above.
- **No title model call (F7).** The engine titles the conversation before the first message, which stops the
  agent-server's per-task title generation.
- **File editor and missing folders (F8).** Fixed in beats (`file-editor-create-parents`, 75f25e9b, local); until that
  is pinned, the task prompt tells the agent to `mkdir -p` first.

Found while re-running the evaluation after these fixes:

- **A finish is never taken blind.** When the finish shares its model response with other actions, it was written
  before their results existed (seven calls ending in finish; two file creations failed unseen; "all tests pass").
  The engine gives the agent one more run of at most 15 steps to read the results and finish again, else the
  outcome is `unverified_finish`. The ACP bridge also drops a finish that comes with other calls.
- **Runaway replies are stopped.** One model response may carry at most 20 actions in the engine (then: stop, "one
  step at a time", continue once, else `runaway_actions`); the ACP bridge cancels a reply while streaming past 8
  tool calls or 60k characters and runs identical calls once (a reply had repeated one command 146 times).
- **Native `<invoke>` markup is understood** by the ACP bridge, and any call markup that does not parse is corrected,
  never passed on as a plain message (a misread reply had ended a task after one step).

**Revisit when** the beats fix is pinned: drop the prompt line, bump `sandbox-image/VERSION` and the SDK sources.


## D-21. Coding-path fixes from a code review and the coding evals (2026-12-23)

A read-only review of the coding path, and four new coding scenarios in testfactory (`evals/harness.py` C1–C4:
debugging a red CI, a feature across modules, a refactor across callers, a feature full of edge cases, each checked
with hidden tests in a throwaway container) found these. Each fix has a test that fails without it.

- **The agent is told the checks.** `spec.checks` (minus hidden benchmark checks under `.cf-hidden`) go into the
  prompt: "these commands must pass … run them yourself before you finish". Before, a check the agent did not think
  of failed after it finished, with no chance to fix it. A resumed task after `checks_failed` is told which checks
  failed and their output.
- **A plain reply is not a finish for a change task.** A run that ends without the finish tool gets one reminder
  (`NO_FINISH`) with the steps it has left; running out of them is the step limit. After that a plain reply is taken
  at its word, as before, because some models never call finish. Questions are unchanged.
- **Build output never enters the change.** Standard build and tool folders (`node_modules/`, `__pycache__/`,
  `.pytest_cache/`, …) go into `.git/info/exclude` before the agent starts. This applies to new files only. Seen in
  C1 and C4: running the tests put `*.pyc` files into the commit.
- **The saved diff keeps binary files** (`git diff --binary`). Without it, resuming dropped all saved work as soon as
  one binary file was in it.
- **The saved diff is the agent's code, not a log.** Only token-shaped values are replaced (`redact_tokens`). The
  log scrubber's `name = value` rule had turned `const key = String(code).trim()` into `const key = [REDACTED]`, so
  the saved work did not run (C2). The pushed commit was never affected: it comes from git in the sandbox.
- **The ACP bridge tells the model which calls did not run.** These are calls past the cap, repeated calls, and a
  finish next to other calls. The model's own session still holds its reply as written. A `[harness]` note now heads
  the next prompt, and `/stats` counts these as `calls_not_run`.

Not changed (low impact, noted): local sources skip folders named like build output at any depth (`src/build/`),
and a requeue after a lost lease starts fresh instead of from the saved diff. A check killed by the agent-server's
own timeout reports `exit -1` instead of "timed out".

## D-22. The agent can report unfinished work: `INCOMPLETE:` (2026-12-23)

Harness eval P5 (4-step limit, a seven-file task): on its last step the agent called finish with "npm test fails and
npm run build did not run". A finish was always taken as done, so with no checks configured the change was committed
and offered for push. Unfinished work at the step limit was already handled (D-20 F1). An agent that knows it isn't
done had no way to say so, except to ask a `QUESTION:`.

- The prompt asks for a finish message starting with `INCOMPLETE:` when the change could not be completed or its
  tests or build still fail.
- The runner treats it like unfinished work at the step limit (`unfinished_by_agent`). Nothing is committed,
  checked or delivered. The task fails with `incomplete`, it is resumable from the saved diff, and the agent's
  report, without the prefix, is the summary. Questions about the code are unchanged.

## D-23. OpenCode as a second ACP agent (2026-12-23)

The user asked for OpenCode alongside Claude Code. OpenCode has free models and needs no Claude account, so anyone
can run Code Factory and ResearchFactory. The same bridge serves it: `CF_ACP_AGENT="opencode acp"
scripts/acp_bridge.sh --port 8792`, with profile `opencode-acp` (`CF_OPENCODE_BRIDGE_URL`). Claude stays on 8791.

- **The agent kind comes from the command** (`agent_kind`). Everything Claude-specific is unchanged.
- **OpenCode runs its own tools without asking the client.** A probe saw it read the working folder unprompted.
  So it is started locked down by the config it gets (`OPENCODE_LOCKDOWN` in `OPENCODE_CONFIG_CONTENT`):
  - Policies deny `tool.use`, `mcp.use`, `skill.use`, `plugin.use` and `websearch.use`, and every permission is denied.
  - A text-only primary agent, `cf-model`, is the default and is selected per session.
  - The project config, Claude Code's files (`OPENCODE_DISABLE_CLAUDE_CODE*`) and the user's own `OPENCODE_*`
    settings stay out. Only `OPENCODE_API_KEY` comes in.
  - `integration.use` must stay allowed: the free models come through an integration.
- **Whatever the agent, a reply in which it starts a tool call of its own is cancelled and fails** (502). This is
  the last line behind the config.
- **The system prompt cannot be replaced over ACP**, so it leads the session's first prompt. The model is chosen
  with `session/set_config_option`, and an unknown model is a clear error listing the available ones.
- **Free models have a usage limit, shared across them.** It surfaced as a 429 with `retryAfterMs` (about 70
  minutes) after a few prompts. The bridge passes it on as HTTP 429 `rate_limited` with the wait, so a task fails
  as a usage limit, not as a broken model. `opencode auth login` connects a provider of the user's own.

## D-24. The agent looks at the UI it builds; the user sees it with the task (contracts 1.8.0, 2026-12-23)

The user asked for this. Without it, a web task's UI was seen by nobody until someone ran it locally: not by the
agent, so it could not improve the design, and not by the user in Superfill. Chromium was already in the sandbox
image. OpenHands' own browser tool would show screenshots only to the model, and the ACP bridge dropped images.

- **`cf-preview <url>` in the sandbox image** (`sandbox-image/preview/`, playwright-core 1.66.1 driving the image's
  Chromium, WebGL through SwiftShader). It saves desktop (1440×900) and mobile (390×844) JPEGs; `--full` adds the
  whole page, scrolled through first so scroll animations play. Files go to `/workspace/.cf-previews`, outside the
  repository. It also prints what a picture can't show: horizontal overflow against the device's width (a phone
  zooms a too-wide page out, so `innerWidth` alone hides it) with the elements causing it, console errors, page
  errors and failed requests.
- **The agent looks.** The task prompt tells it to start the app, run `cf-preview`, view the screenshots with
  `file_editor view` and fix what looks wrong, then check again. `ModelRef.vision` (profile `vision: true`;
  `claude-acp` has it) sets the SDK's `supports_vision` override; LiteLLM doesn't know gateway names, so without
  the override the SDK strips every image.
- **The bridge passes images.** An image part becomes an ACP image block at its place in the prompt, if the agent
  says in `initialize` that it takes images. Only the newest 3 per prompt go through, because every request carries
  the whole history; older ones become a note. Only inline data URLs are sent; a remote URL is never fetched.
- **The user sees them.** After the agent stops, the runner keeps the newest 8 screenshots as artifacts
  (`previews/`; signature-checked, at most 3 MB each, never failing a run). `RunResult.previews` lists them and the
  task card's `previews` names them. The new tool `get_preview` (task owner only, listed names only) returns one,
  and Superfill shows them as thumbnails on the card. The API reads the artifact files itself (`ArtifactFiles`),
  because it never imports the runner.
- **Approve from the card.** A task waiting for approval has `actions: ["approve"]` on its card. Superfill shows an
  "Approve and push" button and asks once more before calling `approve_task`. Empty `previews` and `actions` are left
  out of the card, so cards look as before 1.8.0.

## D-25. The saved diff still applies: redaction touches only added lines, and no prose rule (2026-12-24)

A fresh review of D-21 found that `redact_tokens`, applied to the whole saved diff, kept the log scrubber's
bearer/token/basic rule. That rule takes the word after "token", "basic" or "bearer" for a credential, so ordinary
code and comments changed: `# the token returned by the API` became `# the token [REDACTED] by the API`, and `var
token interface{}` became `var token [REDACTED]{}`. On a context or removed line, `git apply` (and `--3way`) then
refused the whole patch, and a resumed task silently started from scratch, losing all saved work. On an added line
the resumed code was broken. Delivered pull requests were never affected; they come from git in the sandbox.

- `redact_patch` replaces token shapes only in added lines. Context and removed lines are the repository's own
  text. A private key block in an added file is replaced line by line, so the hunk keeps its line count.
- `redact_tokens` (code) has only shapes that cannot be ordinary code: `sk-`, `sk_live_`/`sk_test_`, `gh*_`,
  `github_pat_`, `AKIA`/`ASIA`, `xox*-`, JWTs. The bearer/token/basic rule and a private-key rule are in
  `redact_text` (logs, events, free text) only.

Tests: `packages/core/tests/test_redact_patch.py`; `test_resume.py::test_saved_work_next_to_prose_about_tokens_still_applies`
(on the old code the same patch fails `git apply` and `--3way`: "patch failed: auth.py:1").

## D-26. Finish markers are found with markdown around them (2026-12-24)

The review of D-22 found that `INCOMPLETE:` and `QUESTION:` were matched with `startswith` on the upper-cased
summary. So `**INCOMPLETE:** npm test fails`, `` `INCOMPLETE:` … `` (task.md itself shows the marker in backticks)
and `## INCOMPLETE: …` were taken as a finished change: committed, checked and offered for push, which is exactly
what D-22 was meant to stop. The same applied to `QUESTION:`.

- A marker is found at the start of the finish message, in any case, with the markdown that models put around it
  (`*`, `_`, `` ` ``, `#`, `>`), and with spaces before the colon (`**INCOMPLETE**:`). It must still come first and
  have its colon, so "Incomplete orders are now cancelled" or "Done. INCOMPLETE: …" are not markers.

Tests: `packages/runner/tests/test_finish_markers.py` (12 of its 22 cases failed before).

## D-27. cf-preview names what failed, ignores the browser's own favicon request, never hangs (2026-12-24)

Building coding eval C10 (a UI task judged by cf-preview reporting no problems) showed that Chromium asks every site
for `/favicon.ico` by itself, on the desktop page. cf-preview reported the 404 as `console error: Failed to load
resource: … 404 (Not Found)`, without a URL. So the agent was told about a problem it could not find and did not need
to fix, and no site without a favicon could ever look clean. The review of D-24 found the rest.

- A "Failed to load resource" console message is reported with its URL (`failed to load <url> (…)`), and dropped when
  the same URL already has its `HTTP <status>` line.
- The favicon request is a `note:` line, not a problem.
- `--only` must be `desktop` or `mobile`. Anything else prints the usage and exits 2 (it used to do nothing and exit
  0).
- Every `page.evaluate` (measuring, scrolling, the overflow probe) has a 15 s limit. If one viewport fails, cf-preview
  says so and still does the other; the exit code is 1.
- `ignoreHTTPSErrors`: a local https dev server with a self-signed certificate can be previewed.

Not changed: the default file name comes from the path only, so two servers' home pages (`:3000/` and `:8000/`) both
save as `home-*`. Use `--name`.

Tests: `packages/sandbox/tests/test_preview_docker.py` (docker). On the image before this change, 2 of its 5 tests
failed (the favicon test and `--only tablet`). The sandbox image must be rebuilt (`sandbox-image/build.sh`).

## D-28. The bridge sends only images Claude takes (2026-12-24)

The review of D-24 found that the bridge passed any `image/*` data URL of any size. Claude refuses svg, bmp and
tiff, and images over 5 MB. The SDK's file editor views `.bmp` files and reads images with no size limit. A refused
image stayed among the newest three in every rebuilt prompt, so each retry failed the same way until three newer
images arrived.

- `images_of` keeps an image only if it is jpeg, png, gif or webp, its first bytes match its declared type (a
  mislabelled file is left out), and it is at most 5 MB decoded. Anything else becomes `[image omitted]` at its
  place, as a remote URL already did.
- `max_images=0` sends no image (`sorted(...)[-0:]` used to keep all of them).

Not changed: the 3-per-prompt cap does not bound what a continued Claude session has already seen. Past 20 images,
the API wants each image at most 2000 px, and full-page shots are 1440×6000. If that happens, the session is dropped
and rebuilt with 3 images.

Tests: `packages/acpmodel/tests/test_protocol.py` (7 new cases failed before). A running bridge keeps its old code
until it is restarted.

## D-29. Previews are chosen in the sandbox, one file at a time (2026-12-24)

The review of D-24 found that collecting the agent's screenshots listed `.cf-previews` by name and downloaded each
entry before checking it. A directory named `x.png` made the download raise, and the outer handler then dropped
**every** preview. A symlink (`link.jpg` → a file elsewhere in the sandbox; repository content is untrusted) was
followed out of the folder. A huge file was copied to the worker whole before the 3 MB check.

- The sandbox picks the candidates: only regular files, not symlinks, at most 3 MB, newest first, at most 8.
- Each file is downloaded on its own. One failure costs that file, not the others. Collecting previews still never
  fails a run.

Test: `test_runner.py::test_one_odd_entry_does_not_lose_the_screenshots` (failed before: `IsADirectoryError`, no
previews).

## D-30. A usage limit says when to retry, and the doctor says to wait (2026-12-24)

Overnight, `cf doctor --profile opencode-acp` failed "Model answers" with OpenCode's free-model limit (HTTP 429), and
its hint said "Check the model name in the profile against the endpoint's model list". That sends the user the
wrong way: the model name was fine. The wait ("Try again in about 75 min") existed only in the error text.

- The ACP bridge's 429 carries `Retry-After` (seconds, rounded up) when the agent said how long to wait (D-23's
  `retryAfterMs`). Clients that honour the header (the OpenAI SDK, LiteLLM) can read it.
- `cf doctor` answers a 429 with "The model's usage limit is reached. Try again in about N min, or use a model or
  provider with quota left." It uses `Retry-After` when it is there. Other failures keep the model-name hint.

Tests: `test_bridge.py::test_the_http_429_says_when_to_retry`, `test_doctor.py::test_a_usage_limit_says_wait_not_check_the_model_name`
(all failed before). A running bridge needs a restart to send the header.

## D-31. The OpenCode guard also stops a tool call between prompts (2026-12-24)

The review of D-23 found the guard (an agent-started tool call cancels the reply) placed after "no prompt running →
ignore the update". A tool call that OpenCode started while no prompt was running passed with no log line. Now it is
cancelled (`session/cancel`) and logged as a warning. The lockdown config stays the real protection: cancelling is
asynchronous, so a tool may already have run. Test: `test_client.py::test_a_tool_call_between_prompts_is_cancelled_too`
(failed before).

## D-32. A sandbox whose port Docker never shows is replaced once (2026-12-24)

Final harness run, P4: `create_task` failed with `sandbox_create_failed` ("Docker did not publish the sandbox's
port"), while the sandboxes before and after it started in under 5 s. Docker Desktop's log shows the container was
created and started at once, but each inspect then took about 3 s and never showed the published port. About 30
large downloads (other tasks' `npm ci`) were in flight through Docker Desktop's network forwarder. `_read_url` counted
20 attempts, meant as 2 s, which took 62 s. Then one transient Docker hiccup failed the whole task.

- The wait for the port is a deadline (`PORT_WAIT_S`, 20 s), not a number of attempts.
- A container that exited is reported as `sandbox_exited` with its exit code, not as a missing port. It is not
  retried.
- When the port never appears, the container is removed and started once more under the same name. Only a second
  miss fails the task (`sandbox_create_failed`, "twice").

Tests: `test_docker_provider.py::test_a_port_docker_never_published_is_retried_once_with_a_new_container`,
`test_a_container_that_exited_is_reported_as_exited_not_retried`, and the adapted
`test_unpublished_port_removes_the_container` (all three failed before).

## D-33. Commands in the sandbox do not inherit the nodump preload (2026-12-23)

Building coding eval C13 (a C ring buffer whose hidden tests run under AddressSanitizer), every ASan build in the
sandbox image aborted at start: "ASan runtime does not come first in initial library list". The Dockerfile sets
`LD_PRELOAD=/usr/local/lib/codefactory-nodump.so` with `ENV`, so every process inherits it, and ASan refuses to start
under any preload. A C or C++ user's `make test SANITIZE=1`, or any sanitizer build, could never pass in a sandbox.

- `nodump.c` still makes the agent-server non-dumpable (D-20, F2). Only pid 1 (tini) and the agent-server keep
  `LD_PRELOAD`: tini must pass it to the agent-server, and the agent-server to its own (PyInstaller) child process.
  Every other process removes it from its environment in the library's constructor, before `main` reads the
  environment, so nothing the agent runs inherits it.
- The agent's shell is not a child of the agent-server. It runs in a tmux session: the tmux server is a daemon whose
  parent is tini, and the SDK copies the agent-server's environment, `LD_PRELOAD` included, into the session
  (`set-environment`). So the rule depends on the process itself, not on its parent.
- The entry is removed from the `environ` array directly, not with `unsetenv()`. Bash defines its own `unsetenv`,
  which takes precedence over libc's and does nothing before bash's `main` has built its variable table. dash uses
  libc's, which is why a check through `/bin/sh -c` alone passed.
- Rejected, and caught by the test: dropping the variable in every process except the agent-server. tini loads the
  library too, so it dropped the variable before starting the agent-server, and the agent-server ran unprotected.
  An image built that way was `codefactory-sandbox:local` for about six minutes on 2026-12-23. No task ran in that
  time; only the test's own sandboxes did.
- Rejected, and found by re-running C13: dropping it only in children of the agent-server (by the parent's `comm`).
  That covered the command endpoint but not the tmux terminal, where the agent still hit the ASan error.
- Rejected: setting `LD_PRELOAD` only on the agent-server's command line. The entrypoint is inherited from the base
  image (D-3), and an override would have to follow its changes.

Test: `test_docker_live.py::test_agent_commands_run_without_the_preload`. It checks the agent-server's command
endpoint and a tmux session given `LD_PRELOAD` the way the SDK gives it: the shell and its child have no `LD_PRELOAD`,
and an ASan program runs. It also checks that every agent-server process still refuses to have its environment read.
It failed before the change, with `preload=/usr/local/lib/codefactory-nodump.so`, and the tmux part failed with the
parent rule and with `unsetenv()`. The sandbox image
must be rebuilt (`sandbox-image/build.sh`).

## D-34. The ACP profiles do not condense (2026-12-23)

The coding evals on `claude-acp` showed that every task past about 30 events was condensed: 6 of 58 tasks
(C7, C9 twice, C9 final, P2, C15). Each of them paid 30–44% of its cache writes for it, $3.14 of the $12.84 those runs
cost. The condenser (`build_condenser`, 30 events or 40K tokens, `c32c758`) was tuned for an endpoint that receives
the whole history on every step. The ACP bridge works differently: it keeps one model session per conversation and
sends only the new messages, which the session has cached. A condensed history matches no session, so the bridge
asks for a summary in one new session and replays it into another. The agent then continues from a summary instead
of its working memory. The ACP agent (Claude Code, OpenCode) already compacts its own context when it nears the
model's limit.

- `profiles/claude-acp.yaml` and `profiles/opencode-acp.yaml` set `condenser: false`. Other profiles are unchanged:
  for an endpoint that receives the whole history, condensing still saves input tokens.
- Not changed: the thresholds in `codefactory.agent.llm`, and the contracts. A profile-level threshold would be an
  additive contract field; `false` is enough while the bridge is the only ACP endpoint.
- Watch: if the bridge restarts mid-task, the whole uncondensed history is replayed into a new session. That was
  already true for a condensed history, but the history is now longer.

Test: `test_parts.py::test_profiles_on_the_acp_bridge_do_not_condense` (failed before: `condenser` was true for
both). Live: C9 twice after the change, PASS both times, in one session each, at $0.37 and $0.38. Before the change
the three C9 runs took 3 sessions each and cost $0.58, $0.54 and $0.44 (testfactory
`evals/results/2026-12-23-c9-no-condenser-1`, `-2`).

## D-35. A reply that invents tool results is never used (2026-12-23)

In the final harness run, C11's second model reply took 118 s and 16,945 output tokens. The model wrote a tool call
as bare JSON, without `<tool_call>` tags, then a `[tool_result id=… name=terminal]` line (the bridge's own format for
real results) with invented output, and went on simulating the whole task: edits, test runs, "18 tests pass". The
bridge found no call and passed it on as a message. After the finish reminder, the agent finished with that summary.
The task failed only because the diff was empty (`no_changes`), and the summary said the work was done. Worse: a
`<tool_call>` written after an invented result would have run, chosen on the strength of output that never existed.

- `protocol.parse_reply`: a line starting with `[tool_result` outside any `<tool_call>` block marks invented results.
  Everything from that line on is dropped and never run. Calls before it run, and the model hears that the rest was
  dropped (a `[harness]` note). With no call before it, the reply is unusable and the model is asked again with the
  reason.
- A tool call to a known tool written as bare JSON, without tags, is an error that gets a correction, never a message.
- `client.AcpClient`: the streamed reply is cancelled as soon as such a line starts outside an open call, so the model
  does not spend minutes on fiction.
- The bridge on :8791 must be restarted to use this.

Tests: `test_protocol.py::test_a_reply_that_writes_its_own_tool_results_is_never_used` (the C11 reply's shape),
`test_calls_before_an_invented_result_run_and_the_rest_is_dropped_with_a_note`, `…_without_tags_is_an_error…`, and
`test_client.py::test_a_reply_that_starts_writing_tool_results_itself_is_cancelled`. All failed before; two cases
that must not trigger (the line inside a call's heredoc, prose that mentions it) pass.

## D-36. Live apps: the user opens the app the agent built, running, at a link of its own (contracts 1.9.0, 2026-12-25)

The user asked for this, with Devin's live preview as the model: remote coding needs the real app, not only the
screenshots of D-24. Until now the sandbox was destroyed when the task ended, and only the agent-server's port was
published, so nothing could be opened.

- **The agent shares the app with `cf-live`** (`sandbox-image/live/cf-live.mjs`, in the image), like Devin exposing a
  port: `cf-live 3000 --title "Portfolio" -- npm run dev`. It starts the app in its own session, so the app outlives the
  agent's terminal (a background job started in the agent's tmux dies when the session closes), records the command,
  and runs a forwarder from the sandbox's **live port 9000** to the app on 127.0.0.1 or ::1. Any app port works, and
  so does an app that listens only on localhost (Vite's default). One app per task; running it again restarts it.
  The task prompt tells the agent to start web apps this way and take its screenshots from the same app.
- **The runner keeps it running.** After the checks (a build can upset a dev server), `cf-live --ensure --json` starts
  again whatever stopped, and the provider's new `live_url()` says where this host reaches port 9000 (published on
  127.0.0.1 like 8000, or the sandbox's network address in allowlist mode). `RunResult.live` names it, and clean-up
  keeps that sandbox instead of destroying it. Only when the caller asks (`keep_live`): the worker does, `cf run` and
  the evals do not. Only a succeeded task's app is kept. The model's access is revoked before, as always.
- **The worker gives it a link and stops it.** `TaskRecord.live` (`LiveState`, migration 0002: `tasks.live`,
  `tasks.live_token`) holds a 128-bit random token, the app, `expires_at` (30 minutes after last use) and `ends_at`
  (3 hours after start). A run cut short records it already expired. A user's third live app expires their oldest
  (`live_per_user`, 2). The reaper's new sweep removes the sandbox of every live app that expired, ended or whose task
  was cancelled, then marks it stopped; the sandbox TTL (4 h) stays the backstop.
- **The live gateway serves it** (`apps/live`, `python -m codefactory.live`, port 8781). The token is the first label
  of the host: `https://<token>.<domain>/` (`CF_LIVE_URL_TEMPLATE`, a wildcard domain with TLS in front). A host of its
  own per app, never Superfill's: the app is agent-written code and must not run on an origin that holds a Superfill
  session, and apps that load `/assets/...` keep working, which a path prefix would break. HTTP streams both ways and
  WebSockets are proxied (dev-server live reload); `Host` and `Origin` are rewritten to `localhost:<port>` because
  Vite and Next refuse other hosts; hop-by-hop headers go; redirects to localhost become the public origin. Every use
  moves `expires_at` (at most once a minute). A stopped app answers 410 with a plain page. The gateway only reads the
  store and never touches Docker (import-linter contract); the upstream address comes from the worker, never from the
  request.
- **The user sees it on the task card.** `TaskCard.live` (url, title, port, `expires_at`) while it is live; `get_task`
  data has it too, and the summary names the link. Superfill shows it like Devin's row: "Portfolio preview ·
  localhost:5173 · Open", with "stops in N min if unused", and "Live preview ended" afterwards. It accepts only https
  links (or http on `*.localhost` in development).

Not yet: Kubernetes (`live_url()` returns None until the sandbox Service and NetworkPolicy expose port 9000 to the
gateway); a way to start an expired app again (run the task again); more than one app per task.

Tests: `cf-live` in a container (it survives `tmux kill-server`, `--ensure` restarts a crashed app, an app on ::1 only
works, 20 parallel requests); contracts (`LiveState.active`, strict token and upstream, a card without `live` is
unchanged); store contract on memory and Postgres (`set_live` keeps `updated_at`, lookup by token, listing until
stopped); runner (kept and reported; not without `keep_live`; not for a failed task; nothing shared, a dead app or
garbage output gives none); worker and reaper (link and expiry, per-user limit, cut short, the sweep); API (card,
data, summary, gone once expired or stopped); the gateway's 22 tests; Superfill's card and poller tests.

## D-37. What building DemoCrm from Superfill showed, and what changed (2026-12-25)

The user built DemoCrm in phases from Superfill on claude-acp (Phase 0: 52 steps, $2.72; Phase 1: 73 steps, $3.88;
Phase 2: 87 steps, $5.00). The bridge was clean (one ACP session per task, no errors in 158 requests). Found:

- **Run the app without changing it.** "Show me DemoCrm running" had no tool: a change task with no change fails. New
  tool `run_app` (repository, branch, instructions; risk read, long-running): a question task whose agent installs
  and starts the app with `cf-live` and says how to use it. The runner keeps a question's live app too (only when the
  agent answered). Its card is the task card with the live link and the agent's notes as detail.
- **"I can't show images in this chat."** Asked for a screenshot of the dashboard, the model said so, although the
  task card shows them. The summary of a task with screenshots now names them and says that `get_task` shows them;
  Superfill's `get_task` description says the same.
- **The file editor in a big build.** Phases 1 and 2 each lost steps to `create` in a missing folder (F8 again,
  despite the prompt line) and to `create` on an existing file. The prompt now says to make all new folders in one
  command first, and to change existing files with `str_replace` or rewrite them in the terminal. The real fix is
  still to pin beats 75f25e9b (a beats push and an agent-server image rebuild: the agent-server is a frozen binary,
  so the sandbox image cannot patch it).
- **The budget.** Phase 2 used the whole $5.00 of the claude-acp profile and only just finished; a bigger phase stops
  as `budget_exceeded` (resumable). Left for the user to decide.
- **Several things at once.** One task ran at a time (`CF_WORKER_SLOTS=1`, `CF_PER_USER_RUNNING=1`), and in Superfill
  a chat that followed a task locked every other chat. The local `.env` now has 2 and 2; Docker Desktop has about
  8 GB, so more than two builds at once needs more memory there. Superfill's chat view keeps each chat's answer
  running on its own (switching chats or starting a new one no longer waits or stops it).

Superfill (same day): a GitHub chat offers Code Factory's tools too, so "build X in my repo" starts a task instead of
the model saying it cannot; the confirmation card of approve, resume and cancel says which task it is.

## D-38. Each user's settings, defined and stored by Code Factory, shown on Superfill's plugin page (2026-12-25)

The user asked for a plugin page with settings, the budget per task first, "fetched from Code Factory" so that new
settings need no Superfill change.

- **Code Factory defines the form.** `codefactory.core.user_settings` lists the fields (key, group, label, help, type
  boolean/number/select/text/list, default and constraints), checks a value against its field, and resolves the values
  in force (the saved value if still valid, else the default). It lives in core so the API, the worker and the live
  gateway read it alike. The fields depend on the server: the profile choices are this server's profiles (not mock,
  not a placeholder model such as `SET-ME-…`), the budget's default and time default come from the default profile,
  the budget's maximum is `CF_USER_MAX_BUDGET_USD` (25).
- **Two card-only tools** on the signed `/tools` route, never offered to the model: `get_settings` returns
  `SettingsForm` (fields, values in force, `updated_at`); `save_settings` takes `{values}`: a key left out keeps its
  value, null goes back to the default, every value is checked and nothing is saved if one is wrong
  (`invalid_settings`, "Budget per task: must be at most 25"). Stored per user in `user_settings` (migration 0003).
- **Settings for now:** Pull requests (ask before pushing, pull request or branch, checks to run), Agent (model
  profile, budget per task, time per task), Live apps (keep a web app running, idle minutes).
- **Applied to new tasks.** `create_task`, `explain_code` and `run_app` get the user's profile and limits
  (`LimitOverrides` budget and time). In `create_task` the user's approval, delivery and checks replace the built-in
  defaults; Superfill sends every default, so a value counts as the model's own choice only when it differs from the
  default (`require_approval: false`, `deliver: branch`, non-empty checks), and then it wins. (Since D-45 that is no
  longer enough to skip the approval: when the model asks for `require_approval: false`, Superfill always shows the
  user a confirmation card first, because text the model read may have asked for it.) `resume_task` takes the
  user's current profile, budget and time: raising the budget is how a task that ran out of budget gets enough to
  finish, and switching the model is how it goes on with another one. (It first kept the original profile; a user who
  switched from Claude to Codex saw the resume still run on Claude. The saved work is a patch any model can continue.) The worker records a live app already expired when the user turned live apps off,
  and uses their idle time; the gateway extends by their idle time too.

Tests: core (fields from a profiles folder, every check, changes and resets, stale values fall back, live choice);
store contract on memory and Postgres; API (the form for a new user, saving and its errors, per user, a new task
using the settings, the model's choice winning, questions and live runs, a resume getting the new budget); worker
(live apps off, own idle time); gateway (own idle time).

## D-39. Where a task's time goes, and three optimizations (2026-12-25)

Measured on the DemoCrm phases (events.jsonl): a task takes 6-17 minutes, and 95% of it is the agent; of that, the
model writes (about 70%) far more than commands run. Sandbox start 5-11 s, repository copy 3 s, checks 16-20 s.
Each sandbox uses about 0.6 GB at rest (limit 4 GB), so memory is not the constraint; Docker Desktop's 8 GB is, for
more than two builds at once. Changed:

- **A package cache per user and repository** (per user until 2026-12-29: a hostile repository's code could leave a
  poisoned package for the user's next one). Installs took 13-32 s each, several times a task (and `npm ci` again in the checks),
  always from an empty cache. GitHub tasks now mount `cf-cache-<sha256(user, repository)[:16]>` at /opt/cf-cache, labelled
  `codefactory.component=package-cache`, with npm, pnpm, yarn and pip pointed at it. One volume each, never
  shared: a sandbox could otherwise plant a package for another user. A Next.js install went from 12 s to 5 s on the
  second run. Only an image labelled `codefactory.package_cache=1` (which makes /opt/cf-cache for the sandbox user)
  gets the mount: on an older image the mount is root-owned and every install would fail, which the new worker on the
  old image nearly did. Local runs (`cf run`, evals) get none. `CF_PACKAGE_CACHE=false` turns it off.
- **A restart that loses nothing.** A worker restart sent DemoCrm Phase 3 back to the queue, and it started over. The
  first SIGTERM now finishes: no new task, running ones end as they would (at most `CF_WORKER_FINISH_S`, 45 min),
  then exit. A second signal stops at once, as before.
- **A faster model to choose.** `claude-acp-fast` (Sonnet) next to `claude-acp` (Opus), chosen in the user's settings.
  `CF_USER_PROFILES` limits the choice to models the deployment can run (a Vizhi or OpenCode profile without its
  service would fail every task).

## D-40. Codex CLI and Antigravity CLI as models over ACP (2026-12-25)

**Context.** Users have a ChatGPT plan or a Google account as well as Claude, and wanted to pick Codex or Antigravity
for their tasks on Superfill's plugin page.

**Decision.** The ACP model bridge (D-19) takes two more agents, each on its own port and profile:

- `codex-acp` (port 8793, `CF_CODEX_BRIDGE_URL`): codex-acp (`@agentclientprotocol/codex-acp`), signed in with the
  user's `codex login`. It runs in a Codex home of the bridge's own (`CF_ACP_CODEX_HOME`, default
  `~/.cache/codefactory/acp-codex-home`) that links only the user's `auth.json`, so none of their AGENTS.md, MCP
  servers, skills, plugins or history come in. `CODEX_CONFIG` turns off every feature that brings a tool (shell,
  unified exec, image view and generation, browser and computer use, subagents, goals, apps, plugins, hooks, web
  search); the read-only mode makes what is left (`apply_patch`) ask for a permission the bridge refuses. Sessions are
  ephemeral.
- `antigravity-acp` (port 8794, `CF_ANTIGRAVITY_BRIDGE_URL`): `agy acp`, signed in with `agy login`, started with an
  app-data folder of its own (`~/.gemini/cf-acpmodel`) and no default customizations. Its default mode asks before
  every command, edit and read outside the (empty) working folder; the bridge refuses.

Both take the system prompt appended to their own (`systemPrompt` mode `append`, the only mode they accept) and the
model by session config option; `name[effort]` also sets the reasoning effort. Profiles write the model `acp-<name>`
(`acp-gpt-6-luna`, `acp-gemini-helium`): the bridge drops the prefix, and the OpenHands SDK, which sends any
`gpt-6*` model to the Responses API, sees no model family it knows. Neither reports a cost ($0, the plan's own limits
apply), so the budget never stops these tasks; iterations and time do.

Profiles have an optional `label` (contracts, additive), shown as the profile's name on the plugin page.

**What the first runs showed, and what changed.**
- Codex's model uses only its own function tools: to the bare protocol it answered "the terminal tool isn't
  available". The session's instructions now say plainly that the listed tools are harness tools called by writing
  text (`HARNESS_TOOLS_NOTE`, also at the end of a Codex session's first prompt), and for Codex and Antigravity a plain
  reply that says a listed tool is unavailable is asked again with the call written out. Five single-step runs: four
  made the call; one still answered in plain text after two corrections. Codex is less reliable on this protocol than
  Claude or Gemini; giving it the harness tools as MCP tools (native function calls) is the follow-up.
- An agent that starts a tool of its own is no longer a 502: its tool is cancelled before it runs, and the bridge asks
  for the call as text (a correction); only an agent that keeps doing it fails the request.
- Adding `label` to profiles made the running worker (older code) refuse every profile ("label: Extra inputs are not
  permitted") until it was restarted: profiles and the code that reads them change together; restart the worker and
  API when a profile field is added.


## D-41. A pull request's base branch comes with its clone, and a merge is delivered as a merge commit (2026-12-25)

Both "resolve the merge conflicts of PR #6" tasks failed in under a minute. Continuing on a pull request's branch,
`GitHubRepoSource` cloned only that branch (`--single-branch --depth 50`), and the agent has no access to GitHub, so
the base branch it had to merge was not there and could not be fetched. The work was then rebuilt from scratch on
`main` instead ($4.64, 13 minutes). Two more faults sat behind it: `commit_change` starts with `git reset --soft`, which
git refuses in the middle of a merge (the agent leaves its merge staged, uncommitted, as told), and delivery always
made one single-parent commit, so even a working merge would have reached GitHub squashed, which does not resolve a
pull request's conflicts (GitHub still merges from the old merge base).

- Continuing on a work branch, the clone also fetches the base branch (the default branch when none is named) as
  `origin/<base>`, while the token is still in the sandbox, and deepens both until they share a merge base
  (`--deepen=500`, then `--unshallow`). A base that cannot be fetched (deleted) is logged and the task runs without it.
  `RepoBaseline` gained `base_branch` and `base_tip`; the agent's note says how to merge it and not to commit.
- `commit_change` forgets an unfinished merge before its soft reset. When the agent merged `base_tip` (left staged,
  or committed), `merged_parent` finds it and the commit is a merge commit with `base_tip` as its second parent.
- `bundle_change` leaves the second parent out of the bundle (a prerequisite, already on GitHub). `push_bundle` reads
  the bundle's prerequisites, fetches the merged commit too (at most one besides the base), accepts at most two
  parents, and keeps the second parent when it replays the change onto a branch that moved.
- No contract change: `DeliveryResult` is the same, and `base_sha` is still the commit's first parent.

## D-42. Native CLI agents: the Codex CLI as the whole agent, signed in with the server's CLI login (2026-12-25)

Through the Beats SDK (D-40) a CLI is only the model: it must write each tool call as text in our format. Claude does;
Codex often did not ("the terminal tool isn't available"), took no screenshots, and once answered a run_app task with
no tool call at all. A profile can now say `engine: native`: the CLI is then the agent, with its own tools, inside
the task's sandbox. Beats stays the default engine; Codex gets a native profile (`codex-native`), Claude stays on Beats
until a native Claude passes the coding evals, Gemini/Antigravity come next.

The CLI must run in the sandbox: probed over ACP with the client's `fs`/`terminal` capabilities offered, Claude Code,
codex-acp and agy all ran their tools themselves, on the machine they ran on (this one). So the login goes in, which
the user chose over API keys (every user already has the login). What protects it (`codefactory.agent.native`):

- Only `auth.json`, never the CLI's history, config, memories or skills; and with an empty refresh token: the copy
  cannot renew the login, so it can never rotate (and break) the login of this machine, and it lapses with its
  access token. A login that would lapse before the task could end is refused with a message to renew it.
- Into a fresh 0700 folder in `/dev/shm` (memory, never the container's disk), after the clone, before anything the
  agent runs exists; deleted as soon as Codex has started (it keeps the login in memory: verified with a real run).
  Codex's memory is not readable by the agent's commands (`/proc/<pid>/mem` denied, verified).
- Codex's config switches off what is linked to the account (apps, plugins, memories, memory import, history).
- Before the run ends the repository is searched for fragments of the login (a fragment cannot sign in); a change
  that holds one fails with `native_login_leaked` and is never delivered. Events are scrubbed of the login's values.
- When the run ends, however it ends, Codex's process group is stopped and the folder removed, and checked to be
  gone, before `wait` returns: the checks and a live app never run next to it. A failed removal fails the run.
- Off unless `CF_NATIVE_LOGINS=true`; every user of the server then uses the server's login (per-user logins are a
  follow-up). In `allowlist` network mode the CLI's hosts are added for native profiles. No model proxy grant.

Verified end to end: a real Codex run in a real sandbox changed a site to gold & white in 62 s, using cf-live and
cf-preview itself (screenshots on the result); afterwards `/dev/shm` was empty, no Codex process was left, and no
fragment of either token was anywhere in the container or the run's artifacts. Codex reports no cost: the budget never
stops a native run; the step limit (Codex's commands and file changes) and the time limit do.

## D-43. What running the factory for a day showed, fixed (2026-12-25)

Fixes for what a day of real tasks (the phases of a CRM, a shop's app, Superfill chat) showed. Each comes with a test.

- **Context compaction (claude-acp).** Phases grew to 180–205k tokens and every step re-read all of it: half of the
  day's model cost ($32 of $64), and 2 of 9 phases stopped at the $5 budget. Claude Code compacted on its own only near
  its limit (twice all day). The bridge now sends `/compact` to a Claude session whose context passed
  `--compact-at` (110k), in the background while the agent's command runs; the next step waits for it and continues
  the same, now small, session (verified over ACP: 60,525 → 983 tokens). Its cost is counted with the next reply, so
  the task's budget sees it. A failed compaction starts a new session with the whole history.
- **Chat turns continue their session.** 81 of 109 Superfill chat calls replayed the whole conversation into a new
  session (about $9 of cache writes that day, a few seconds a reply): Superfill rebuilds each turn from what it stored,
  with a new system message (date, recalled memories), no tool messages, and a turn's text as one assistant message.
  When the exact match misses, the bridge now matches on the conversation alone (user messages and each turn's joined
  assistant text) and sends the session the new message, after a note with the system message's new lines (a change
  over 8,000 characters starts a new session instead).
- **Failed and hung replies.** Three replies hung about 3 minutes each and failed with a bare `acp_error` (10 minutes
  of a phase). The reason is now logged; a reply that streams nothing for 120 s is given up (`model_stalled`); a failed
  or stalled reply is asked once more in a fresh session with the whole history before the agent's step fails.
- **Codex through Beats.** More ways of saying "the tools are not available" are caught ("this session does not expose
  the terminal…", "in a session where those tools are available", "no terminal access") and corrected.
- **Native CLIs.** Each Codex command was counted twice (the command and its `exec` wrapper): a live run stopped after
  12 of its 25 steps. Counted once now, and the wrapper is not shown. Native CLIs get their own step limits
  (`native_answer_max_iterations` 60, `native_change_max_iterations` 200): they work in many small commands. The worker
  built its own beats engine, so native tasks went to the beats agent, which sent the CLI's model name to the model
  gateway; every runner now uses `build_engine`, and the beats engine refuses a native profile.
- **Screenshots.** When the agent leaves an app running (cf-live) but took no screenshots, Code Factory takes them
  (`cf-preview … --name app`), so the card shows the result.
- **Which model did what.** Superfill's badge reads "chat · <model>", and a task card names its coding agent by the
  plugin page's label (`TaskCard.agent`, additive).
- **Expo.** Agents passed `--host 0.0.0.0` to Expo, which takes only lan, tunnel or localhost; the task and run_app
  prompts now give the Expo web command for cf-live.
- **Small ones.** pnpm 12 ignores `npm_config_store_dir` (the per-user pnpm cache never worked, and npm warned on every
  run): `pnpm_config_store_dir`. The reaper's sweep failed whole on a 404 (a container removed while listing):
  listing ignores removed containers, and each step runs on its own. The image no longer keeps npm's download cache
  (210 MB). Worker slots 3 (8 GB of Docker memory holds 3 tasks with builds).
- **A resume no longer throws away work that conflicts.** A redesign (36 files) failed to push because a rename was
  pushed meanwhile on some of the same lines; its resume then discarded everything ("could not be restored; starting
  fresh"), since any conflict in the 3-way merge did. The merge is now kept: what merged cleanly is in place, the
  conflicting files keep their markers, and the agent is told which files to resolve, keeping both sides.
- **A usage-limit notice is a usage limit.** Antigravity's free quota ran out and it answered "⚠ Individual quota
  reached … Resets in 157h1m50s" as its reply, so two tasks "finished without changing anything". The bridge now
  answers such a short notice with 429 (`rate_limited`, Retry-After from "Resets in …"), and the quota error no
  longer names the Vizhi gateway: it says to pick another model or wait for the reset.

## D-44. Machines: users' own computers run their tasks (2026-12-29)

A user can run Code Factory tasks on their own computer, directly on it or in a container, instead of on Code
Factory's workers: `curl -fsSL <gateway>/install.sh | sh`, `codefactory login`, `codefactory up` (or
`codefactory run --id <task>` for one task). Everything else stays as it was: tasks are created in Superfill, the user
approves there, and Code Factory pushes.

**Login: a device login in Superfill, a key on the machine.** `codefactory login` makes an Ed25519 key, sends only the
public half to Superfill (`POST /api/cli/device`, RFC 8628 style) and shows a code and the key's fingerprint
(`SHA256:…`, as OpenSSH shows keys). The user opens `/cli/activate` signed in, checks both, and approves; approving
needs a second factor or, without one, a sign-in from the last 10 minutes (Superfill's step-up). Superfill then calls
Code Factory's `register_machine` (signed, as every tool), and the command's polling gets the machine's id once. No
secret is ever issued: the private key (0600 in a 0700 folder) is the machine's only credential, so nothing on the
server, in Superfill's database or in transit can be replayed as the machine. Superfill users never hand out tokens.

**Connection: a WebSocket the machine opens.** The machine gateway (`python -m codefactory.worker.machines`, the only
internet-facing part, behind TLS at `CF_MACHINE_PUBLIC_URL`) sends a one-time challenge naming its own public address;
the machine refuses an address other than the one it was approved for, then signs
`codefactory-machine-auth/1 · address · machine id · nonce`. A relaying server or a captured signature gets nowhere.
The machine connects outward only (no port opened on it), sends no Origin and no cookie; the gateway refuses any
request with an Origin (no browser page can open it), limits failed connects per address, messages per connection and
their size (2 MiB), pings every 20 s and checks every heartbeat that the machine is not revoked: a removed machine is
cut off within seconds, and connecting again replaces the earlier connection.

**Work: the same lifecycle, a remote runner.** Jobs get a `machine_id`: Code Factory's workers never claim a
machine's job, and a machine claims only its own. For each runner connection the gateway runs a `Worker` of the
machine's jobs whose `TaskRunner` is a `RemoteRunner`: the job goes to the machine, which runs the real `TaskRunner`
there, and leases, cancels, approval, retries and the final status stay exactly the cloud's. The machine asks for what
a run needs, and the gateway answers only for the task it is running for it: a read-only GitHub token for that task's
repository (the push happens on Code Factory after approval), a model-proxy token for that task's profile and budget,
an earlier attempt's diff to resume. It sends back events (redacted again), the delivery bundle, screenshots, check
logs and the diff (named artifacts only, 64 MiB at most); a result counts as deliverable only when its bundle
arrived. A machine that disconnects stops its tasks; they go back to the queue and continue when it is back. Tasks on a
machine do not count against the user's cloud limit (`per_user_running`): they use none of Code Factory's capacity.

**Where a task runs.** `create_task` and `explain_code` take `machine` (a name or id, or "cloud"); the plugin page's
"Run tasks on" setting is the default. A saved choice whose machine is gone falls back to the cloud. Apps that a task
leaves running on a machine open there (D-59). The task card names the machine and, while waiting, how to start it.

**Two ways to run tasks on a machine.** *docker* (the default when Docker runs): each task in a sandbox container on
the machine, the same image as the cloud's. *host*: each task in a folder of its own (0700), with an agent-server
process group started for it on 127.0.0.1 with a session key (its hash only), a fixed environment (the user's tokens
in their shell stay out), and everything deleted afterwards. On a bare computer host mode asks first (`--yes`); in the
Code Factory machine image (`deploy/machine.Dockerfile`, the sandbox image plus `codefactory`) the container is the
isolation and host mode is the default. Native CLIs use the machine's own login (their user's own).

**Installer.** The gateway serves `/install.sh` (uv, then `uv tool install`) and a PEP 503 index of the command's
wheels with `constraints.txt` (uv.lock's versions). The index is named first, so uv never takes a `codefactory-*` or
`openhands-*` package from PyPI (no dependency confusion). `deploy/build_machine_dist.sh` builds it; the worker image
carries it.

**Hardening (2026-12-29).** Two independent reviews, live attacks and failure injection (`evals/machines/`) changed:

- *The machine image.* `codefactory` is root there, its key readable by root only. Each running task has a user of its
  own (`cf-agent-1` to `-8`): home, temporary files and work are closed to other tasks; when it ends, every process of
  its user is killed (detached and forking ones included) and its files in shared folders go, before the user is used
  again. Root owns what tasks share and the folders around their work, so no task can swap one for a link while root
  works there. No program has a setuid bit. The build fails when a task could write to anything shared.
- *The user's computer does not trust the server with its files.* Task ids are plain, a run is a GitHub task of its own
  id without hidden checks, the machine keeps to its own number of slots, and its CLI logins are used only with
  `--share-cli-logins`. In host mode on a bare computer the agent is the user, which is what the question says.
- *What a machine may do.* One model token and one GitHub token per run, events in sequence, bounded uploads, a
  delivery only on the task's own branch. Every start has a run id: what an earlier run still says never counts for
  the next one.
- *Nothing hangs, nothing loops.* A machine that shows no start in 120 s, or does not stop a cancelled task in 90 s,
  loses its connection (which makes it stop everything). A run ends 15 min after its time limit at the latest. A
  machine that says it is busy gets the task again later. A task may be started 5 times; planned restarts do not
  count. After a gateway crash a machine's task starts again when it is back.
- *Being busy is no way to start again for free* (independent review, 2026-12-29). A busy machine's refusal is not
  counted as a start, and each start has a model budget of its own: a machine that spent the budget and then said it
  was busy got the task again, 40 budgets in 20 minutes. It now counts only while the machine got nothing for the task
  and said nothing of it; so a task costs at most its 5 starts.
- *Workspace secrets never go to a machine.* The gateway decrypted them for every task though no machine may use them
  (checks get them only with the allow-list network, D-17). It no longer has the vault's key, and the protocol has no
  field for them.
- *One runner per machine.* A second copy is refused while the first one answers; revoking cuts a machine off at once
  (LISTEN/NOTIFY). Failed connects slow an address down, they never lock it out.

Not done yet: several gateway replicas (one machine's connection must land on one process; one replica with
`Recreate` for now), creating tasks from the command line.

## D-45. Sandboxes reach the internet, not the private network they run in (2026-12-29)

**What was found.** From a sandbox (open network mode, the default) every service on the host answered: with Docker
Desktop even those listening only on 127.0.0.1 (Superfill, the API, the CLI bridges). On a cloud Docker host the same
holds for the internal network and the metadata service, which hands out the host's credentials. The code in a
sandbox is chosen by an agent that reads untrusted repositories.

**Decision.** Private, link-local, multicast and host addresses are refused for every Docker sandbox in open mode; the
internet stays open, because agents need registries and documentation. What stays reachable on private addresses: the
sandbox's DNS server (port 53) and `NetworkPolicy.private_allow`, which the runner fills with the model endpoint and
`CF_SANDBOX_PRIVATE_ALLOW` (an internal npm registry, for example). `CF_SANDBOX_PRIVATE_NETWORK=open` turns it off.

**How.** iptables rules in the sandbox's own network namespace, set by a helper container that joins it with
`NET_ADMIN`, applies them and exits (about 0.5 s). The sandbox has no capabilities, so the agent cannot change them; the
helper needs nothing on the host. It is done before the sandbox is handed out, and fails closed: a sandbox whose rules
were not set is removed. Docker's own network options were not enough: an internal network has no internet at all,
and `/etc/hosts` entries only hide names, not addresses.

**In the machine image** the agent shares the container's network with `codefactory`, so the rules apply to the agent's
user only (`-m owner`). Setting them needs `docker run --cap-add NET_ADMIN`, which the root process has and the agent
does not; without it `codefactory up` refuses to start (`--allow-private-network` to go on without). Host mode on a
bare computer cannot have this: there the agent is the user, which is what its question says.

Kubernetes sandboxes use NetworkPolicies (`KubernetesOptions`). A host's own public addresses are blocked too when the
worker can see them (`own_addresses()`); behind a NAT it cannot, so list them in `CF_SANDBOX_BLOCK`.

**A Git server of your own** (`CF_GITHUB_GIT_URL`) is reachable on a private address, on its port only. A user's machine
gets its address from the server for cloning, but never as an exception in the machine's firewall: a server must not
open the user's network by naming an address in it.

**Allow-list mode follows the same rule** (2026-12-29). An entry means ports 80 and 443 of a public address; `host:port`
allows that port, on a private address too. Before, listing the model proxy's host opened every service on it. The
egress proxy connects to the address it checked, so a name cannot be pointed inside in between.

**Kubernetes refuses the same networks** (2026-12-29): the NetworkPolicy now takes its list from the same place, with
`CF_SANDBOX_BLOCK` added; before, it left out the metadata services of Oracle and Azure and ignored that setting.

**IPv6 is tried on a real network** (2026-12-30, `test_firewall_docker.py`). With IPv6 the other computers of a home or an office
have public addresses, so the whole network the worker's computer is in is refused, not only its own address. IPv6 addresses that
hold an IPv4 one (6to4, Teredo, the second NAT64 range) are refused too, and a name server with an IPv6 address stays reachable. A
worker in a container cannot see that network: name it in `CF_SANDBOX_BLOCK` when Docker has IPv6 turned on.

## D-46. What a sandbox can take from its host has a limit (2026-12-29)

**What was found.** The worker trusted a sandbox to be small. Everything in it runs as the agent's user, so a hostile
repository, or one careless command, decided how much the worker read and how much of the host's disk was left. Measured:
200 MB of command output took 337 MB of the worker's memory; a sandbox saw, and could fill, the whole disk that every
other sandbox and Docker itself (and, on one host, Postgres) live on; nothing capped the container's log either, which
the agent's user can write to.

**Decision.** Each has a limit far above what real tasks use (at most 250 records, 3 MB of them, 201 events), and past
it the run goes on without the rest, or ends with a reason of its own:

| What | Limit | Past it |
|---|---|---|
| Output of one command | the first 6 MB and the last 1 MB are kept | cut in the middle; the exit code is still the true one |
| One answer of the agent-server | 64 MB, 300 s, not compressed | the command or file fails |
| One file read from the sandbox | 100 MB | refused |
| The list of changed files | one command's output | `change_too_large` |
| Events of one run | 20,000, each 32 KB of data; 100 MB of raw records | not stored; the agent is stopped (`event_flood`) |
| Disk, with the package cache | `CF_SANDBOX_DISK_MB`, 20 GB | the sandbox is removed, the task fails: `sandbox_disk_limit` |
| The sandbox's own log | 20 MB | the oldest lines go |

**How the disk limit works.** No single file can be over it (`ulimit`, at once). The rest is measured every 15 s while
a task runs, and at every sweep of the reaper while its live app stays up: Docker reports what a container has written
(about 40 ms). The package cache is a volume, which Docker does not count, so a helper container reads its size (0.2 to
1 s, every minute): a process in the sandbox could be stopped or misled by what runs there. On Kubernetes the kubelet
does this (`ephemeral-storage`), and the runner asks what ended the sandbox (D-49). A quota in the filesystem would be
exact, but Docker has one only on XFS with project quotas. So a task can be over the limit for up to 15 s: give Docker's
data a disk of its own in production (`deploy/README.md`).

**Package caches** are removed after a run that left one over half the limit, and 30 days after they were made. There
is one per user and repository, and nothing removed them before.

**Not limited:** a task running directly on a user's machine (`codefactory up` without Docker), where the agent is the
user. Its events and answers have the same limits.

Tests: unit tests of every limit; with a real sandbox, a check that prints 150 MB (exit code kept, no memory growth), one
that kills everything in its sandbox, one that fills the disk, and a cache whose folders were closed to everyone.

## D-47. Live links: a share per app, a site of their own, and a deployment that serves them (2026-12-29)

**What was found.** The live gateway (D-36) stands on the internet in front of code an agent wrote, and trusted it:
all apps shared 100 connections, so one that never answered stopped every other user's link; a visitor who left did not
end what they had opened; a WebSocket message from an app was held whole whatever its size; UTF-8 in a cookie or a file
name broke every request. And nothing in `deploy/` served the links: a deployment gave its users addresses on their own
computers (`*.live.localhost`).

**Decision.**
- **A share per app** of the gateway: 100 requests at once, 400 more waiting for their turn (a page of a dev server asks
  for hundreds of modules), then a 503 page; 100 WebSockets; 16 MB per WebSocket message. What a visitor opened ends
  when the visitor leaves.
- **A site of its own.** Live apps belong on a registrable domain that is not Superfill's. Browsers treat pages below one
  domain as one site: an app could set cookies for Superfill and send requests with the user's session. The worker warns
  (`live.shares_a_site`), comparing the last two labels.
- **No address, no live apps.** With the default link template and a Superfill that is not on this computer, the worker
  keeps no sandbox and `run_app` says what to set (`live_apps_off`).
- **Deployed with the least it needs:** `deploy/k8s/live-gateway.yaml` and the Compose profile `live` get the database
  address and no other secret; on Kubernetes a NetworkPolicy lets it reach the database and the sandboxes' port 9000,
  and each sandbox's own policy admits only it there (live apps did not work on Kubernetes before).

**The same for the other processes:** each gets only the secrets it reads. All of them used to get all: the key that
signs users' identities (`CF_SUPERFILL_SECRET`) is now only in the API, and the API holds none of the keys that open
GitHub, the models and the vault. A test compares the manifests with that list.

Tests: hostile apps in front of the real gateway over real sockets (`apps/live/tests/test_hostile_apps.py`); the
manifests; the settings.

## D-48. The agent attacks what it builds (2026-12-29)

**What was found.** Three new projects were built from an order and an empty repository, then attacked by hidden tests
(testfactory N1 to N3: a notes service with accounts, a WebSocket chat, a file drop). The chat worked, had tests, and
one request from anybody ended it: `GET //` made `new URL(req.url, …)` throw. A second hole (a connection reset while it
is refused) was in it, and also in our own reference solution. The agent's instructions did not contain the word
security, and gave it no way to find out.

**Decision.** `cf-attack` in the sandbox image, and a paragraph in the task prompt.
- `cf-attack <port> --request '…' --login '…' --ws … --say '…' -- <command>` starts the app and sends it what an
  attacker would: addresses that are no address, odd headers, every field of each request missing, of the wrong type or
  far too long, bodies of 300 MB, slow clients, resets, broken WebSocket frames, endless guessing. It asks after each
  attack whether the app still answers, starts it again when not, and names the attack, the cause and the line. About
  500 attacks in 2 to 35 s. **PROBLEM** (exit code 1): it stops, leaks a file or a stack trace, answers 500, keeps
  whatever it is sent. **LOOK AT**: open to any website, no limit on guesses, for the agent to judge.
- **Websites** (the same day; testfactory N4, a booking site). The first version sent JSON to everything, so a site with
  forms and a cookie was hardly attacked. It now fills in a form as a browser does, with the hidden fields of its page,
  and also tries: a form on another website or a sister site, another sign-in, a planted cookie, a sign-out that does not
  end the session, `?next=` to elsewhere, markup in every field and where it comes up later, uploads that are pages,
  formulas in a CSV, a sign-in that tells who exists. `--other` is a second account: what works for it too is listed.
  `--once` sends twenty at the same moment. A request that does not work as given is named, since nothing is known then.
  It finds nothing wrong in the reference site.
- The prompt says what a service on the internet needs, and to run it before finishing.
- It knows nothing about what the app is for. Who may see what stays the business of the app's own tests, which the
  prompt also asks for.

It attacks only `127.0.0.1`. It is not run by Code Factory itself: it needs a working example of each request, which the
agent has and the runner does not.

Tests: a small server and a small site with one switch per hole must be found out for each, and be clean without
(`packages/sandbox/tests/test_attack_tool.py`).

**Measured, and extended again (the same day).** Of the 26 holes of the booking site the first version found 1, the one
for websites 18 (an earlier count of 21 was wrong). Most of the rest were no matter of what the app is for. The owner
had cancelled the booking before the second account tried to, so nothing showed that it could: the second account asks
first now. `$ID` is the thing the first account has just made: without it nobody can ask for someone else's note by its
id, the most common hole of all. The tool also looks at how passwords are kept, whether a field like `role=admin` makes an administrator, whether a second
sign-up takes an account over, and whether what was saved survives a crash. It signs in again when an attack signed it
out: before that, everything after the app's own `POST /logout` was refused and proved nothing.
Of the 38 holes of the two web projects it finds 35 (N4: 24 of 26, N1: 11 of 12), with no false alarm on the safe
versions. The other three depend on what the app is for: that is what its own tests are for.

**Services used with a key (the same day).** For testfactory's N5 (prepaid credit for shops, with payment events and
callbacks) the agent wrote a service that shut an address out after 20 wrong keys, the right key included: one till
with an old key stops a whole shop. The tool could not have told it: it knew only sign-ins, and found 5 of that
project's 34 holes. Now `--header 'Authorization: Bearer …'` is who asks and `--other-header` a second customer's key,
and it also tries: the right key after fifty wrong ones; everything without a key and with the other's; a number below
zero, a part of one, or `true` where a whole number was given (LOOK AT); an address the app is told to call, in ten
spellings of "this computer" (PROBLEM when it calls, SSRF); keys kept as they are, or written to the log.
The second attempt had neither flaw, and two others: a refund without an amount gave everything back, and a misspelt
address turned the callbacks off, both invented by the agent. So the tool also names a number or an address that may be
left out (LOOK AT), and the prompt says to refuse what is missing instead of guessing. The third attempt passes every
hidden test. It finds 15 of the 35 holes of that project, without a false alarm on the safe version. The other 20 are
about money, signatures and callbacks: that is what the project's own tests are for.

**WebSockets, files and links (the same day).** The two oldest projects had never been counted. Of the chat's 15 holes
the tool found 7, of the file drop's 14 it found 5. It now also tries:
- on a WebSocket: websites whose address only begins like the app's own, `Origin: null`, a connection on which nobody
  signs in, 1,000 messages in one go, a message that grows without an end, a message that says it is from someone else,
  a message without the ones that must come before it (sign in, join);
- at a sign-in: `constructor` and `__proto__` as a name, no password for someone who does not exist (nothing equals
  nothing), a password that is `true`, a list or an object, SQL;
- with files (`PUT /files/a.txt hello`, `PUT /files/me.zip @me.zip`): an upload that breaks off, one that comes back as a
  page, a zip whose names or links lead out of its folder, one of 200 KB that becomes 200 MB;
- with links that open for whoever has them: another secret, a later end, another file.

Now it finds 14 of 15 and 10 of 14. The other five: markup that only a script puts into the page, and four rules that
only the order states. No false alarm on any of the five safe versions. Writing the test servers for it found two real
flaws in them: a sign-in broken off half way ended the server, and so did a password that was an object.

## D-49. The Kubernetes manifests are proven on a cluster, and a task says what ended its sandbox (2026-12-29)

**What was found.** `deploy/k8s` and the Kubernetes provider had only been tested against a fake API. On a real cluster:
- The README's own steps never finished: the migrations Job, applied first, needed a service account and a ConfigMap that
  come with everything else.
- A task over its disk or memory limit said that a connection was lost. And there one command over the memory limit ends
  the **whole** sandbox, not only that command as on Docker: the kubelet tells the kernel to kill all of a container.
- Once the sandbox was gone the agent's SDK asked it again every second for the rest of the task's time limit, in a
  thread of its own, long after the task had failed; and the task failed 65 s late, for waiting on a server that was gone.
- Memory and CPU of a sandbox were fixed in the code (4 GB, 2 cores), whatever the size of the nodes.
- On Docker it was no better than believed: the kernel kills the **largest** process, and next to twenty test runners
  that is the agent-server. Measured at 1 GB: the sandbox ended every time.

**Decision.**
- `evals/deployments/k8s.py` starts a cluster in a container (k3s, which enforces NetworkPolicy), follows the README,
  runs tasks with a scripted model, attacks the deployment from inside, and removes it. It changes the manifests only
  where `kubernetes/kustomization.yaml` says: images, storage for one node, and small limits so that they are reached. It costs nothing and
  takes about eight minutes.
- Every provider answers **`stopped_by`**: `disk`, `memory`, `other` (its server restarted, a command ended it) or
  `gone`. The runner asks every 15 s while the agent works, and once more when a run failed, since the connection breaks
  a moment before Kubernetes knows why. The task then fails with `sandbox_disk_limit`, `sandbox_memory_limit` or
  `sandbox_stopped`, and a sentence that says what to do. The reaper ends the live app of a sandbox that stopped, but
  not of one that is `gone`: with several Docker hosts it may be on another.
- **A sandbox that is gone is not asked again.** Every request to it then gets "410 Gone" from our own client
  (`agent/bounded.py`), which the SDK takes for final. The task ends within a few seconds and nothing of it is left.
- **Commands die before the agent-server.** Every process in the sandbox except the agent-server raises its own
  `oom_score_adj` as it loads (`sandbox-image/nodump`), and what it starts inherits that. Measured after it, at 1, 2 and
  4 GB: the agent-server survived all 18 times; once the agent's terminal went too, which the SDK makes anew.
- **`CF_SANDBOX_MEMORY_MB`** and **`CF_SANDBOX_CPUS`** set the size of a sandbox. The deployment text asks for the
  kubelet setting `singleProcessOOMKill`, with which only the command dies.

| | What the harness proves on the cluster |
|---|---|
| K0 to K3 | the README's steps work; only signed requests; a task runs and its live link opens, a guessed one does not |
| K4 to K6 | a sandbox reaches the internet and the model proxy, not the cluster, the node, the cloud's metadata or another sandbox; only the worker reaches its agent-server, only the live gateway its app |
| K7 to K9 | the live gateway reaches the database and the apps; the worker's account can only manage sandboxes; inside a sandbox: no root, no capability, no token, no secret |
| K10 to K13 | a full disk and too much memory say so; a killed worker's task is finished by the next; nothing is left behind |

## D-50. The Compose deployment is proven on a server, and a dead worker's sandbox is removed (2026-12-29)

**What was found.** `deploy/docker-compose.yml` had been read and parsed by tests, never used on a server. On one:
- The worker's model proxy listened on **every** address of the server. Every other port was closed to the network; this
  one answered from another computer. It hands out nothing without a run's own token, but a sandbox's way to the model is
  no service for the network. The same on a developer's Mac.
- The machine gateway restarted for ever when `CF_MACHINE_PUBLIC_URL` was not set, though machines are optional.
- A worker that was killed left its sandbox behind for more than an hour (the cluster showed it: K13). The next attempt
  of the same task started beside it, and on a small server there is no memory for both.

**Decision.**
- **The model proxy listens where sandboxes reach it and nowhere else** (`sandbox/host.py`): the address of Docker's
  bridge on Linux, `127.0.0.1` with Docker Desktop. On Kubernetes it is the pod's own address, which the NetworkPolicy
  closes. If the address cannot be learnt it listens on all of them and logs `model_proxy_on_every_address`, since
  without the proxy no task runs. `CF_MODEL_PROXY_BIND` decides instead when it is set.
- **`machine-gateway` starts with `--profile machines`** only, like the other optional parts.
- **The reaper removes abandoned sandboxes**: those of a task whose worker is gone, before the task is tried again; and
  any sandbox of a task that has not been running for two minutes, unless its live app is still up. A sandbox of a task
  this database does not know (`cf run`, the warm pool) is left until its own time is over.
- `evals/deployments/compose.py` proves it all on a throwaway server: a container with a Docker of its own, and a second
  one as "another computer in its network".

| | What the harness proves on the server |
|---|---|
| C0 to C3 | the README's steps work; only signed requests; a task runs and its live link opens, a guessed one does not |
| C4 to C6 | a sandbox reaches the internet and the model proxy, not the server or its network or another sandbox; from outside not one of the 65,535 ports is open |
| C7, C8 | each process: not root, no capability, a read-only disk, only its own secrets; a sandbox: no Docker socket, no secret |
| C9, C10 | a full disk says so; a command over the memory limit dies and the agent goes on |
| C11, C12, C14 | a killed worker, a restarted server and an update in the middle of a task: the task is finished, the data is there |
| C13 | a user's computer installs `codefactory` from the machine gateway |
| C15, C16 | nothing is left behind; the allow-list opens the listed hosts and nothing else |

## D-51. The live gateway has a database user that can only look up live apps (2026-12-29)

**What was found.** Of all processes the live gateway is the most exposed: anyone may open a link, and behind it runs
code an agent wrote. It had no other secret (D-47), but its database address was that of the tables' owner. Whoever broke
into it could have read every prompt, answer and machine, approved a task that waits for approval, and dropped the tables.

**Decision.**
- The store has two methods for it, `live_link` (id, owner and live app for a token) and `keep_live` (move the end of an
  app forward, in one statement, never for one that was stopped). It no longer loads the whole task.
- `CF_LIVE_DATABASE_URL` names the same database with a user of its own. `codefactory.store.migrate` makes that user and
  sets its rights each time: read four columns of `tasks` and the users' settings, write one column (`live`). Rights it
  may have had before are taken away. The password is sent as Postgres stores it, so no log of statements holds it.
- Compose and Kubernetes use it. Without the setting (development) the live gateway uses `CF_DATABASE_URL`.

**What is left.** Whoever breaks into the live gateway can still see and change where live links lead, which is what the
process does. The machine gateway faces the internet too, and needs nearly all of the tables: it keeps the owner's user.

Tests: with that user on a real Postgres, the two methods work and 40 other statements are refused; both deployment
harnesses try nine of them from inside the running live gateway.

## D-52. No text can hold a server up, and no value can lose a result (2026-12-29)

**What was found.** Six regular expressions took quadratic or cubic time. The redaction of secrets needed 37 s for 4,000
characters (`key-key-key-…`), in every process that logs or stores what an agent wrote; one was in a public address of
the machine gateway. A zero byte in a check's output made Postgres refuse the row, so a finished change was lost. A
number no float can hold, or 100,000 opening brackets, ended loops that only expected "not JSON".

**Decision.**
- A pattern is linear, or it is code. `test_regexes_linear.py` finds every constant pattern in the source and measures
  it on texts made from its own characters, so a new slow one fails the tests.
- What is stored is made storable at the column (`CleanText`, `CleanJSON`): zero bytes and half characters are replaced.
- JSON from outside is read with `parse_json`, whose only error is `ValueError`; a test keeps `json.loads` out of the
  rest. Outside numbers have bounds in the contracts.

## D-53. The live gateway remembers nothing about its visitors (2026-12-29)

**What was found.** It sent all requests with one HTTP client, whose cookie jar kept what any app had set. A visitor
without a cookie got the session of the visitor before, also at another user's app, since all apps are "localhost" there.

**Decision.** It uses the transport below the client, which has no jar, no redirects and no defaults of its own: what
goes on is what the visitor sent. The model proxy has a jar that keeps nothing. What breaks off is broken off for the
visitor too, never shown as complete. `CONNECT` and `TRACE` are refused, and a message in chunks loses its
`Content-Length`.

## D-54. Frames and memory of WebSockets are limited below the protocol library (2026-12-29)

**What was found.** A limit on messages does not see pings, pongs and empty pieces, and the libraries handle them all at
once: three connections stopped the machine gateway for 1.7 s. And 16 large messages per connection wait for a peer that
does not read: four connections of one app made the live gateway hold 780 MB, so any user could end it for everybody.

**Decision** (`core/websockets.py`, for both gateways).
- Frames are counted per connection in windows of 10 s, control frames on their own (200), data in slices of 4 KB.
- A ledger holds what waits for all connections of the process. Over 64 MB it ends the largest connection of whoever
  holds the most: an attacker with many small ones cannot get an honest large one ended. Who that is, is said by the
  gateway (D-69).
- Compression is off. Our machine client never used it, and 16 KB could unpack to 16 MB.

**What is left.** The limits are per process and per connection. Many addresses at once are the job of what stands
in front (the ingress, a CDN).

**How it was found.** `evals/fuzz/fuzz.py`: real processes, a throwaway Postgres, eight kinds of hostile traffic at once,
and the questions whether anything failed, waited, grew, or showed another user's data.

## D-55. What libraries log is written, and redacted, by us (2026-12-29)

**What was found.** Redaction was on our own log lines only. What uvicorn, asyncio, SQLAlchemy and the agent SDK say
through Python's `logging` went to the same stream as it was: tracebacks, other servers' answers, SQL values. A key in
such an answer stood in the worker's log in plain text, and the lines were not JSON.

**Decision** (`core/logging.py`). `configure_logging` takes the root logger over. A library's line becomes a
`library_log` line of ours: same format, same redaction, with the task's id. Handlers a library installs at import are
removed. The database engines hide statement values in their errors, which hold what users wrote.

**Also found: a token at the start of a line was not seen inside JSON.** There a new line is a backslash and the letter
n, and a pattern that wants no letter before `ghp_` took that n for one. A tool call's arguments are JSON in a text, so
the raw records of a run could keep such a token; Superfill, which searches the JSON of a tool's result, gave it to the
model. The patterns now know where a word can begin (`_begins`): after an escape, a terminal colour, or an encoded
character of an address. The value of a `name=value` ends before the backslashes of its closing quote, so JSON inside a
text stays JSON. New shapes: Google sign-ins, GitLab, npm.

The same line of a library is written ten times a minute and then counted: uvicorn has one for every request it cannot
read, and anyone can send a thousand a second.

## D-56. Connections that ask for nothing are ended (2026-12-29)

**What was found.** uvicorn has no time limit for a request's headers or body, and none on the number of connections.
With the usual limit of 1,024 open files, 1,000 connections that sent half a request ended the API for everybody, for as
long as they were held. The proxy in front catches this for the public ports; a sandbox reaches its worker's model
proxy directly.

**Decision** (`core/servers.py`, for every server we run). Headers have 20 s, a body 30 s and then at least 512 bytes a
second, an answer may lie unread for 2 minutes. The time an application takes to answer has no limit. When the server is
full, the connection that has asked for nothing the longest makes room for a new one; one that is being served never
does. The model proxy also limits each address (256). The process raises its own limit on open files to what it is
allowed, at most 65,536.

**How it is checked.** `idle-connections` in the fuzzer: 2,048 connections of six kinds against each service, started
with a limit of 1,024 files. Without the change every service stops answering.

**Added 2026-12-30.** A WebSocket that had ended was noticed only by the timer that looks for closed connections nobody reads, two
minutes later. Until then all of it was kept, and then it was logged as one we had ended. In four minutes of fuzzing the machine
gateway grew by 246 MB. The end of a WebSocket now ends its timer. Found by looking at the memory after 240 s instead of 45, and by
counting what is left after rounds of the same work; `test_servers.py` counts too.

## D-57. The model proxy passes on only what cannot change the model or its price (2026-12-29)

**What was found.** It checked `model` and passed the rest of the body on. Providers and gateways take more: `models` and
`fallbacks` name other models, `service_tier` a dearer class, `n` a hundred answers, `api_base` another address, and
tools like `web_search` and `mcp` run at the provider. A sandbox could also stop its worker, and with it all other
tasks, for 2 s with a few wrong requests of 8 MB; make one call that cost six times its budget; and, when only the
provider knows the price, hang up before it was told.

**Decision** (`packages/modelproxy`).
- The body's fields are an allow-list (`request.py`); of the tools only functions go on. What is left out stands in the
  log once per task. The profile's `max_output_tokens` is a limit, not a wish.
- A body has at most a million commas and brackets. After 30 wrong requests in a minute a task's requests are not read.
- A call whose prompt alone costs more than what is left of the budget is not made; calls under way count.
- After a hang-up it reads on for the price, at most a minute; the call still counts as one of three under way.
- An answer that breaks off says so in the stream. The provider's key is taken out of its answers, if it is one: a
  model server on one's own computer takes "none" or "x", and taking those out changed the code that the model wrote
  (the Compose run found `inde[REDACTED].html`).

- Half of an emoji (a tool cut a text there) becomes a replacement character. Providers refuse the whole request for one,
  and as it stays in the conversation, every further step of the task would fail.

The ACP bridge behind it checks the shape of messages and tools at its door: a third of oddly shaped requests ended as
internal errors before.

**How it is checked.** `model-proxy` in the fuzzer: a hostile sandbox in front, a provider behind that keeps the bill and
looks at what came through. The tasks must be charged what was billed.

## D-58. The egress proxy looks at the name, not only at the address (2026-12-29)

**What was found.** In the allow-list mode a sandbox could reach anybody who shares an address with an allowed name, as
half of the internet does at a CDN: a tunnel to `www.cloudflare.com:443` and a TLS handshake for another site, or a plain
request with another `Host`. And as all sandboxes with the same list share one proxy, one of them could end the network of
all: 3,600 tunnels or 2,400 half requests were more than its memory. Refused requests wrote 100 MB of log in 10 s, with no
limit on the disk; some of them wrote lines that looked like ours.

**Decision** (`sandbox-image/egress-proxy/proxy.py`, version 3).
- Through a bare name, port 443 carries only TLS whose handshake asks for an allowed name, and port 80 only HTTP, for the
  host that was checked. An entry with a port (`ssh.github.com:443`) promises nothing about what is spoken there, so it is
  not looked into: that is the way to allow SSH, or TLS without a name.
- A request that two parsers could read differently is refused (bare line ends, folded lines, two lengths).
- Each address has at most 100 connections, 8 name lookups and 200 log lines a minute; memory per connection is bounded,
  in the kernel too. A removed sandbox's connections end within seconds, before the next one gets its address.
- A connection is idle when neither direction moves. Before, a download of more than ten minutes was cut in half.
- Logs of the proxy and of every Compose service have a limit (`local` driver).

**What stays open.** A name inside TLS that only the server can read: the `Host` of a request, which CDNs compare with the
handshake's name, and Encrypted Client Hello. Browsers send a fake one with every handshake, so refusing it would refuse
browsers.

**How it is checked.** `egress-proxy` in the fuzzer: what goes out is read by OpenSSL and h11, and a name that they see must
be on the list. The version before had 586 findings in 25 s.

## D-59. An app that a task leaves running on the user's own computer opens there (2026-12-29)

**What was missing.** On a machine (D-44), `run_app` always went to the cloud, and an app that a task left running was
thrown away with its sandbox. Somebody who runs Code Factory on their own computer wants to open the app there.

**Decision** (contracts 1.11.0).
- Nothing goes through Code Factory: no tunnel, no public link. In Docker mode the machine keeps the task's sandbox, whose
  app port is published on 127.0.0.1 only, and the link is `http://app-<16 hex>.localhost:<port>/`. Browsers take every
  name below `localhost` for this computer. Each app has a name of its own, so it never sees the cookies of the user's
  other local apps. The card says on which computer the link opens, and opens it nowhere else.
- The link is the only thing the server stores (`RunResult.local_app`), and only when it has exactly that form: a machine
  cannot put another address on the user's card. The server never connects to it. Sandbox id and address stay on the machine.
- The command that ran the task owns its apps. They end with it (Ctrl-C), after the time the server allows
  (`CF_LIVE_MAX_S`; the machine never keeps one longer than 12 hours), when they use too much memory or disk, or when a
  third one comes: each holds a sandbox. They outlive a lost connection. What a killed command left is removed by its next
  start. `codefactory run --id` keeps the app until Ctrl-C when somebody watches (a terminal), and not in a script.
- `run_app` takes `machine`. In host mode there is no sandbox that could stay, so an app ends with its task: asked for by
  name, such a machine is refused with a reason (`machine_without_docker`); as the user's default, the app runs in the cloud.
- A user who turned live apps off gets none on their machines either.

- The machine tells the server which apps run: when it connects, on every change and once a minute (`apps_running`). A
  link whose app ended leaves the card; the port behind an old one may be another app's by then.
- `codefactory` before 0.2.0 cannot keep an app. `run_app` refuses such a machine by name and says how to update it
  (`machine_outdated`); as the user's default, the app runs in the cloud.
- Nothing else on the user's computer removes sandboxes, so the command does: one that a task of its own left behind
  (Docker did not answer, a clean-up was cut short) goes within seconds of the task's end, or as soon as Docker answers.
  It never touches those of another `codefactory` process.

**What the user should know.** The app is code from a repository, running in its sandbox but opened in their browser, like
any dev server they start themselves. The network cannot reach its port, with one exception: Docker Engine before version
28 on Linux lets computers of the same local network reach ports that are published on 127.0.0.1 only. What runs on the
user's own computer can reach it, and that includes other web pages in their browser: a page can send requests to
`127.0.0.1:<port>`, and one that re-points its own name to that address (DNS rebinding) can read the answers. The app is
the user's own test copy with example data; an app with real data does not belong in it.

**How it is checked.** `W1` in `evals/machines/harness.py`: a gateway, `codefactory up` as a user starts it, a real sandbox
and `cf-live` with a scripted model. The link opens, not on the computer's network address; it outlives a restarted gateway;
nothing is left after Ctrl-C, nor after `kill -9` and a new start.

**Independent review (2026-12-29)** of this decision's code found ten things, none of which lets one user reach another.
Changed: a terminal that is closed no longer interrupts the clean-up it causes (a log line that cannot be written is only
lost); a Code Factory worker on the same computer leaves a machine's sandboxes alone (it removed kept apps after two
minutes); `codefactory status` and other commands no longer make the machine look online, nor forget how it runs tasks;
an app whose package cache cannot be measured is still held to its disk limit, and one with more files than can be counted
in a minute, three times in a row, counts as over it; a task that runs again keeps its new app; a machine that asked for a
GitHub token has begun the task, also before GitHub answers; a short model key is taken out of error messages again.

**Found on the way.** Every task, in the cloud too, ended 5 s late: the SDK waits that long for the thread of its event
socket, which looks at its stop flag only when another message comes. The session no longer waits for it.

## D-60. A machine that does not read, says too much or was removed holds up nobody (2026-12-29)

**Context.** An independent review of the machine gateway attacked it with a registered machine that means harm. Nothing let
one user reach another's data. But one machine could hold up or stop the gateway for everybody, and removing it did not end it.

**Decision.**
- **Closing comes first, saying goodbye second.** The gateway sent the goodbye and then ended the connection. To a machine
  that does not read, the goodbye never went out: a removed machine kept all it may do (approving changes included) for as
  long as it liked, and a planned stop waited for it until it was killed. Now nothing counts that a machine says after the
  decision to end it; it is told within 5 s, or not at all. One that takes a message for longer than 60 s is ended.
- **Nothing large is held for a machine.** Stored changes are read in parts; two large answers at a time per connection;
  lists come without the steps' details; a result is cut to what is shown of it before it is stored. Each kind of upload
  has its own limit (a change 6 MB, a screenshot 3 MB and really an image, a check's output 16 MB).
- **A change with more file names than can be shown is refused** (`change_too_large`), not shortened: the user approves by
  that list.
- **An event larger than an honest runner sends is cut before it is searched for secrets.** Searching 2 MB took a second,
  in which nobody else was answered. A machine that sends many events waits as long as they took.
- **The result is the last word.** A late "running" took it back, and the task ran for ever.
- **Tasks never wait for a machine that is gone.** Those that go back to the queue after it was removed fail with that
  reason, at the next sweep. A removed machine takes no task.
- **A stranger cannot fill the door.** An address had one place for connections that have not signed in yet once it had
  failed often; a stranger who held it kept every machine behind the same proxy out. Now a new connection always gets a
  place: that of the silent one that waited longest. Failures only make the refusal slower.

**How it is checked.** `apps/worker/tests/test_machine_gateway_limits.py`: each of these against a real gateway, with a
connection that really stops reading.

## D-61. The `codefactory` command on a computer nobody prepared (2026-12-29)

**Context.** An independent review ran the command as a new user would, with a server and a repository that mean harm. A
task never got out of its container or folder. But the command was only ever tried on the computer it was written on: a new
user's first task could not run at all, and in host mode the agent saw more of the user than it needed.

**Decision.**
- **Docker mode downloads the image tasks run in** (`CF_MACHINE_SANDBOX_IMAGE`), before the machine says that it takes
  tasks. Every task failed for want of it. An image tagged `:local` is refused and never looked for: on Docker Hub a
  stranger could own that name.
- **A task in host mode has its own home.** The agent's shell read the user's `~/.bashrc` and with it their tokens. Libraries
  of the agent-server also look for a `.env` in every folder above their own, so a `~/.env` reached everything the agent
  runs; `host_agent_server` turns that off for the agent-server alone, and a project's own `.env` still works. This keeps
  accidents out, not an attacker: in host mode the agent can read what the user can read, and the command says so and asks.
- **What a task started ends with it,** also what its terminal left running in a session of its own.
- **git does not read the user's settings** when it takes, applies or commits a change. A global ignore file hid files of the
  change from the review; `diff.noprefix` or colours made a patch nobody can apply.
- **What cannot be sent is said, once.** A result over 2 MB, or half an emoji in an event, ended the connection; the task
  started again five times, at full cost. Results are cut on the machine as on the server, an event always goes out under
  its number, and a result that still cannot be sent fails the task.
- **A broken connection is not a second copy.** After a cut the server still held the old connection, and the command ended
  with "already running somewhere else". One that was connected before now waits for it.
- **The new login first, then the old one goes.** A typo in the address removed a login that worked.
- **What others wrote cannot write to the terminal,** in error messages either; and a user sees an error, not our code.
- **The installer asks for `first-index`.** A user's own uv settings can turn it off, and then a look-alike on PyPI with a
  higher version was installed. The script runs only when it arrived whole.

**How it is checked.** `test_images.py`, `test_host_agent_server.py`, `test_process_provider.py`, `test_remote.py`,
`test_cli.py`, `test_installer.py` (the script in a real shell).

## D-62. Keys: what the user gives, what the agent writes, what a check misses (2026-12-29)

**Context.** Three things about keys went wrong in silence. A user who writes "our key for the mail service is …" had that key
in the commit message, the branch's name and the pull request, because those repeat the request. An agent that wrote a key
into the code had it masked in the saved diff, so whoever approved the change could not see that a real one was about to be
pushed. And a check that needs a workspace secret failed with a message of its own when the secret was not given.

**Decision** (contracts 1.11.0: `DiffStats.keys`).
- **The request is repeated without its keys** (`core/keys.py`, `mask_keys`): in the commit message, the branch, the title,
  the pull request, and in what the agent says about its work. Told by shape (`sk-…`), by the words around it ("the password
  is …"), by an address (`postgres://user:password@…`), or as a long run of letters and digits that is no commit or checksum.
  The agent gets the request as it was written.
- **A key in the change is named before it is approved,** as `file:line`, on the card, in the task's steps and in the pull
  request; also a `.env` or a key file, and a key from the request that has no shape of its own. It is a warning, not a
  refusal: tests are full of tokens that open nothing, and only the user knows.
- **Checks without their workspace secrets say so first,** and why: on a user's machine (D-44), without `CF_VAULT_KEY`, or
  with another one.
- **`--pass-env NAME`** gives the tasks of one's own computer a variable of the shell, by name only. Its value is masked in
  all the command writes or sends (`hide_values`), and `AWS_REGION` is not: "eu-west-1" would become "[REDACTED]" in code
  that is resumed. Names that change which code the sandbox's own programs load are refused.

**Not covered.** A password without a digit that stands in the request like any other word; what the agent sends elsewhere
while it works.

**How it is checked.** `test_keys.py`, `test_keys_in_change.py`, `test_passed_env.py`, and with the real agent `A4` and `W2` in
`evals/machines/harness.py`.

## D-63. The first minute with a machine is tested as a person meets it (2026-12-29)

**Context.** Every part of the login had tests, and nobody had typed what Superfill's page says. The page's Docker
command ends in `--restart unless-stopped`, and `codefactory up` ended when nobody was logged in or when the machine was
removed. Docker then started it again and again (8 times in 20 seconds, later once a minute, for ever), and a removed
machine knocked on Code Factory each time.

**Decision.**
- **In the machine image, `up` stays when there is no login:** it says why, waits for one in its volume, and goes on with
  it by itself. So the two commands work in either order. It asks Code Factory again after an hour. It still ends when it
  is already running somewhere else, and on a user's own computer it ends as before.
- **`evals/machines/harness.py --browser`** copies the commands from the page and runs them: B1 on a clean Linux without
  Docker, B2 with the machine image. A Chromium approves, looks, denies and revokes. It also checks what a page must not
  do: show a request to somebody who is not signed in, let a sign-in of half an hour ago add a machine (by the page or by
  the API), run a machine's name as markup, put an error in the console, be wider than a phone.

## D-64. A second reader of D-60 to D-62: what looked done and was not (2026-12-29)

**Context.** Somebody who had not written those changes reviewed them with one task: break them, and prove it. Sixteen
defects came back, each with a program that shows it. Most had one cause: a rule was right, and was applied to less than
it said. Then a run of `cf-attack` against Code Factory's own four services, and the tests in a Linux container without a
git identity and without an init, found the rest.

**Decision** (contracts 1.11.0: `DiffStats.keys_unsearched`).
- **All of a change is searched for keys, in the sandbox** (`keys_in_change.py`): `git diff --text | grep`, and only what is
  found comes back. The saved diff is not searched any more: it ends after 5 MB, and it leaves out what the repository's own
  `.gitattributes` calls binary, and UTF-16. When the search does not come to its end, the card and the pull request say so.
  What a change removes is no key in it, and one file cannot push the others off the list.
- **A key is told by the usual ways to say one** (`keys.py`): "the password for the admin user is …", "admin / …", `curl -u`,
  a plural, a password in an address. **An ordinary word is none:** with `postgres:postgres` in a request every "postgres" in
  the pull request was replaced, and in the saved code too.
- **Everywhere:** the checks' commands in a pull request, file names in events, and an output that was cut first and masked
  second, so that a token across the cut was shown without its first letter.
- **`--pass-env`** masks a token as the tools show it: as the user name or in the path of an address, percent-encoded, in
  base64 with a user name before it, in a file of several lines. What the agent reads of it still goes to the model, and
  so through Code Factory; the guide said it did not.
- **An update that breaks off leaves the old command** (`installer.py`). `uv tool install --force` removes first. Our packages
  have the same version number in every release, so an update names them to be installed again. A package of ours that the
  gateway lacks is answered with an empty page, not with "not found": uv would then ask PyPI, where anyone can have that name.
- **Docker may go away while `codefactory up` runs.** It asks for Docker before it connects again. A task that comes meanwhile is
  given back, which does not count as one of its attempts.
- **Host mode:** Maven, Gradle and git over ssh ask the system for the user's home, not `HOME`; they are told. After `kill -9`
  everything the task started ends with the next start, also what had left its folder.
- **The task prompt names only what is there.** An agent working directly on a user's computer was told to run `cf-live`,
  `cf-preview` and `cf-attack`, which only our image has, and to leave an app running that ends with its task. The runner now
  looks which commands the sandbox has (`task.md` has the words for both cases). `cf-attack` needs only Node, so host mode gets
  it: a server built there is attacked too before it is done.
- **A broken request is not an error of ours** (`servers.py`). A body that ends early, or bytes that are no HTTP after our answer,
  wrote a traceback each into the log of all four services.

**Not covered.** A key the agent splits or encodes in the code. A repository's own hostile code can also hide one from the
search, as it runs in the same sandbox. A password that is an ordinary word is masked in an address only.

**How it is checked.** The reviewer's cases are tests now: `test_keys.py`, `test_keys_in_change.py` (with real git and grep),
`test_mapping.py`, `test_passed_env.py`, `test_installer.py`, `test_cli.py`, `test_executor_safety.py`, `test_process_provider.py`,
`test_servers.py`, `test_prompt_llm_toolcheck.py`; `broken-requests` in `evals/fuzz`.

## D-65. A task never fills the user's disk (2026-12-30)

**Context.** On Code Factory's workers a task may write 20 GB (D-46). On a user's own computer in host mode it had no limit at
all, and in Docker mode 20 GB is more than many laptops have left. A command that writes without end (a log, a loop) then
fills the disk under everything else the user has open.

**Decision.**
- **A task starts only while 4 GB are free, and a running one is stopped when 2 GB are left**, whoever fills the disk
  (`machine/room.py`). It is looked at four times in a second: a laptop's disk takes more than 2 GB in one. Looked at are the
  disks of `~/.codefactory` and, on Linux, of Docker's own folder.
- **Without room no task is taken and none is lost.** `codefactory up` says why, leaves Code Factory, and comes back by itself when
  there is room; the task waits. Typed on a full disk it ends and says so. In the machine image it waits.
- **The 20 GB hold in host mode too:** the task's folder is measured once a minute (`ProcessSandboxProvider.disk_used`).
- **Kept apps** are stopped at the same mark.
- **What is over is ended at once.** A host-mode task was ended politely: its agent-server had five seconds, and the command that
  filled the disk had them too. Everything is killed first now, and then the files go.
- **A removal that has begun is never cut off.** The runner's watch removes a task that is over its limit, and is cancelled when the
  run ends; in host mode the task's files and programs then stayed for good.

**How it is checked.** `W3` in `evals/machines/harness.py`: a real `codefactory up` on a small disk of its own, a task that runs
`cat /dev/zero > big`, then a disk with too little room for the next one. `test_room.py`, `test_process_provider.py`, `test_runner.py`.

## D-66. A task in host mode ends nothing of the user's (2026-12-30)

**Context.** The worst defect of the machines so far. At the end of a host-mode task everything it left running is ended, told by
its environment, its sessions and its folder. A Mac gives an application that is opened (`open -a …`, a link, a dev server that
shows its page) the environment of whoever opens it, and runs **all** applications of the user in one session, 1. So one
opened application made session 1 the task's, and at its end every program the user had open was killed: the editor, Docker,
everything. A reviewer suspected it, and the program that proved it did exactly that to the computer it ran on.

**Decision.**
- **What is a task's own is decided in one place** (`of_the_task` in `process_provider.py`), on a table of processes, so that it is
  tested without ending anything. Never a process of session 1, never one started from an application the task opened, never
  one that is older than the task, never `codefactory` itself.
- **Applications the agent opens get the user's surroundings**, not the task's (an `open` of our own in the task's `PATH`): their
  home would be gone after the task. `BROWSER=none` keeps dev servers from opening windows at all.
- **`kill -9 -1` as a user** is for the machine image, whose users exist only for tasks. It is refused for root, for oneself and
  without root.
- **`cf-attack` on a user's computer attacks only what it started itself.** Port 3000 may be the user's own program.
- **The tests that end real processes refuse to end anything that is older than the test**, and fail then.

**How it is checked.** `test_process_provider.py` (the Mac of that day as a table of processes), `test_attack_tool.py`, and once by
hand with a real application: it stays, what the task started is gone, no other program is touched.

## D-67. The search for keys gives up nothing quietly (2026-12-30)

**Context.** The reader of D-64 looked at the new search again and found three changes with a real key it did not name. A fourth
came up with the test for them.

**Decision.**
- **What was given comes first, and the short before the long.** `grep` gets 200 values at most, because the one of macOS needs a
  tenth of a second more for each. A certificate given with `--pass-env` has a hundred lines with several forms each, and pushed a
  short token out of the list. Now the values themselves come before their forms (JSON, address, base64).
- **A found place is cut at 40,000 characters.** A source map inside a file is one line of several megabytes that begins like a
  token. It used up what the search may return, and the files after it were not searched. Now a sign-in token must have its full
  stop to be looked at, which a source map has not. What is cut all the same counts as "not completely searched".
- **The repository's own `diff.interHunkContext` and `diff.orderFile` no longer count.** The first one gave wrong line numbers.
  The second one, with a file that is not there, made the whole task fail ("Could not compute the diff").
- **A private key in base64 is one**, as Kubernetes keeps it in a secret, and so is a PGP key. Certificates and public keys are not.
  It is told by "PRIVATE KEY" anywhere in the run, because a certificate or an empty line often stands before it, and when `base64`
  has wrapped it, all of its lines are masked. The first version saw only a key at the very beginning, and masked one line.

**How it is checked.** `test_keys_in_change.py` and `test_logging.py`.

## D-68. A database that goes away ends no task (2026-12-30)

**Context.** A run costs minutes and money, and a push cannot be taken back. Both were written down with one call to the
database. When exactly that call failed (Postgres restarts, a network breaks for a second), the finished task became "failed", or
the job stayed behind and the reaper ran everything again. A pull request could be open on a task that said it had failed.

**Decision** (`worker.py`, `reaper.py`, `store`).
- **The outcome of a run or a push waits for the database**, for up to ten minutes (10 s when the worker is told to stop). Each
  write is right a second time, because its answer can be lost after it was carried out.
- **Before a run or a push nothing has happened yet:** the job goes back to the queue. That is no attempt of the task.
- **A lease that ran out while nobody could reach the database is still the worker's**, as long as nobody else took the job. The
  reaper takes one back only if it is still out at that moment, and removes the sandbox after that, not before.
- **A run job whose task is already waiting for approval, or being pushed, is only removed.** The reaper used to start it again.
- **A change to push without asking is approved by whoever finds it** when its worker died between writing it down and approving.
- `store.unreachable(error)` tells a database that is away from a request that is wrong.

**How it is checked.** `test_worker_faults.py`: each call fails before or after it was carried out, and a database that goes and
comes back at random under 24 tasks, a worker and a reaper. No task may be lost, and none may run twice. Eleven of these tests fail
on the version before. `test_database_outage_docker.py` kills a real Postgres (`-m docker`).

## D-69. Whose memory a WebSocket uses is said by the gateway (2026-12-30)

**What was found.** The ledger of D-54 took the group from the request: the `Host` line and the path. On the machine gateway every
connection has the same path, so all users were one group, and the largest connection in it was ended. **One user who held 60 MB
stopped the uploads of everybody.** On the live gateway a visitor could write another port in `Host` and count as a new group each time.

**Decision** (`core/websockets.py`, `belongs_to`).
- The gateway names the group when it knows it: the user of the machine after the sign-in, the running app of a visitor. A
  connection of the gateway to the app counts for the same app.
- Until then it is the address of the peer, never something the peer wrote.
- **Before the sign-in a connection to the machine gateway may hold 64 KB**, one short message. More ends it at once.

**How it is checked.** `test_machine_gateway_limits.py` (one user holds much while another uploads; strangers) and
`test_gateway.py` (visitors who choose their `Host`). The attacks of the reviewer who found it no longer cut anyone else off.

## D-70. On a user's computer `cf-attack` attacks only what it has started itself (2026-12-30)

**What was found.** In host mode the task's app and the user's own programs share the ports. `cf-attack` asked the port for a page and
took it for free when none came within 1.5 s. A dev server that compiles its first page needs longer. The task's app then could not
start, the user's one answered, and **the attacks went to the user's own app, with their data in it**.

**Decision.**
- A port is taken as soon as something accepts a connection, on 127.0.0.1 or ::1. It is not asked anything.
- After the app has started, and before each kind of attack, `cf-attack` looks up which processes listen on the port (`/proc`, on
  macOS `lsof`). If one of them was not started by this command, it stops. That includes an app in a container of its own.
- An app that listens on `localhost` may be on ::1 only, as with Vite on a Mac. It is attacked there; before, it "did not answer".

**How it is checked.** `test_attack_tool.py`: a slow program of the user on either address, and one that takes the port while the
task's app starts. All of them fail on the version before.

## D-71. Whose a process is, is told by where it comes from (2026-12-30)

**What was found**, all in the rule of D-66 and none of it met in practice:
- An application that the task opened was spared because its environment said so. macOS hides the environment of its own applications
  (Terminal, Finder). A Terminal the task had opened was not recognised, and the user's programs in it would have been ended.
- When the agent-server had ended by itself, its number was still used. A program of the user that got the number would have been
  ended with the task.
- After the clock was set back, everything looked older than the task, so nothing of it was ended. On a Mac `ps` prints an age
  like `00:-45` then, and the removal of the task failed.
- `bash -lc` puts the system's `PATH` first again: the task got the system's `open` there, and not ours.

**Decision** (`process_provider.py`).
- **Everything below an application of the user is the user's**, unless this process is in between. So is what is in a session with it,
  and an application's helper that has left it. No environment is read for that.
- A number of a process counts only while the process runs.
- The beginning of a task is kept on the clock and on a counter that nobody can set. The difference tells how far the clock was moved.
- The task's home has a `.profile` that puts its own `PATH` first again, also for login shells.

**What is left.** An application that is opened past our `open` (`osascript`, or `/usr/bin/open` with its full path) and starts a
server that leaves both its parent and its session, like `tmux` does, looks like the task's own. That server is ended.
A browser that a test started and left behind (`chrome-launcher`, on a Mac) stays, because nothing tells it from the user's own. And
so does what a task started without its environment, in a session and a folder of its own (D-74).

**How it is checked.** `test_process_provider.py`: made-up process tables, 3,000 random ones among them, in which everything is said
to be the task's. The tests that end real processes come after them, and only end what they have started.

## D-72. What another server answers may be anything (2026-12-30)

**What was found** by giving every reader of another server's answer (GitHub, Superfill's token broker, the login, the machine
gateway, the Kubernetes API, the model in the doctor) an empty body, a proxy's error page, JSON of another kind, and 100,000 brackets:
- One 502 from Superfill while the user was still typing the code ended `codefactory login`. A deployment is enough for that.
- 100,000 brackets were a `RecursionError`, and the page of a load balancer in front of the Kubernetes API a `JSONDecodeError`. Neither
  is one of our errors, so the task failed with "internal error" and was not tried again.
- A token whose expiry had no time zone was taken, and failed later when it was compared with the clock.
- A login that said "ask again in 10^12 seconds" waited that long.
- `codefactory login --server https://[::1` ended with a traceback. And a token with a `[` in it, inside an address given with
  `--pass-env`, was not hidden.

**Decision.**
- Answers are read with `codefactory.core.text`: `parse_object` (empty for anything that is no object), `parse_json` (only
  `ValueError`), `parse_time` (no time without its zone). Addresses are taken apart with `core.split_url` (no parts for anything that
  is no address). Tests look through the source and refuse `response.json()`, `json.loads` and `urlsplit` elsewhere.
- A login goes on asking after a 5xx, until the code expires. It asks at least once a minute, and for an hour at most.
- A repository that was renamed or moved is told as that (`repo_moved`), not as "HTTP 301".

**How it is checked.** `test_github_api.py`, `test_broker.py`, `test_login.py`, `test_remote.py`, `test_kubernetes_provider.py`,
`test_urls.py` and `test_text.py`: each status with each body gives one of our errors, never the token in it.

## D-73. Each call of a task fails once, in a test (2026-12-30)

**What was found** by making each of the 70 calls of a normal task (sandbox, repository, agent, model access, artifacts, sinks) fail
once, and by stopping the task or the worker at each of them:
- When a check's log, `task.json` or `result.json` could not be written, the finished task failed with "internal error", or the runner
  raised instead of giving its result.
- A worker that ended during a task's clean-up did not wait for it. The sandbox stayed until the reaper came. One with a running app
  stayed until its time was over, although nobody had its link.
- A cancellation that came while the agent's last events were read was swallowed.
- On a user's machine, the same with the 45 calls of a task there: an unexpected error while its app was opened, while its files were
  sent, or before it began ended the task without a word to Code Factory, which went on waiting for it. And when the result itself
  could not be sent, the app stayed although nobody was told of it.
- A program that never set up its log (the ACP bridge) wrote each local variable of a crash to it, keys too.

**Decision** (`runner.py`).
- What is only a record beside the work is written if it can be. The diff and the bundle still have to be: nobody can approve what
  they cannot see.
- A machine reports every end, and keeps an app only once Code Factory has its link.
- Without a set-up, the log is written as with one: redacted, and without local variables.
- A clean-up is waited for, also when the cancellation comes in the middle of it. A second cancellation does not wait.

**How it is checked.** `test_each_call_fails.py` (runner) and `test_executor_faults.py` (machine), `test_logging.py`. With `CF_FAULTS_ALL=5` each call fails in five ways instead of one.

## D-74. What the second review found (2026-12-30)

A reviewer that had not seen the work read the changes since D-62 again and wrote a proof for each finding. All eleven are fixed.

**The outcome of a task.**
- An error inside our own code was taken for "the database is away", and the worker waited for it. Only the database's own errors count
  now. "Read-only" is one of them: that is what a database says while another one takes over.
- A worker that had lost its task could still write its outcome over the new one. It renews its claim first, and writes only if it
  still holds it. The reaper says "queued" before it removes the sandbox, not minutes later.
- A machine's task was started although its record could not be read. It is told as not started.
- Found afterwards by our own test with a database that comes and goes: a worker gave a job back, the answer got lost, and it took the
  same job again while its first try went on. That one gave the job back once more, although it was running, so it ran twice. Each
  start of a job has its own claim now, not only its worker.
- A question to the database waits for an answer for one minute at most.

**Keys.**
- A private key in base64, wrapped to lines of 76 letters or shown in a diff, in a log with a time before each line, or quoted: the
  lines after the first stayed readable. Fifteen ways of showing one are tested, with four kinds of keys.
- `--pass-env`: a password stayed readable by itself when user and password had a space or a comma between them, in Go's and ODBC's
  connection strings, in XML, and in base64. On the other hand, `argon2id` in an `AUTH_CONFIG` was hidden everywhere: it was replaced in
  the saved change, which then "seemed to contain a key". In a value that is called a setting, only what is called a secret or looks
  like one is hidden.
- Requests: more ways to say what a key is, and "password" in ten languages. A table with 25,000 columns took 11 s and takes 0.1 s.

**Programs on the user's computer.**
- A program out of an application that is not open (Postgres.app's `postgres`, a Gradle daemon on Android Studio's Java) was taken for
  the application's helper and was never ended. It is the task's now, if it has the task's environment.
- The user's own `tmux` or `screen`, started in the folder of a task to look at its work, was ended with the task. What shows an
  environment that is not the task's is the user's now, and so is what keeps terminals open there.

**What is left.** `password correct-horse-battery-staple` and "the password is correct horse battery staple" stay readable in a request:
nothing tells them from "password reset-mail-is-sent-twice". A four-digit PIN stays too: it would be replaced in every other number.

**How it is checked.** Each has a test that failed before. The rules for keys are also compared with the ones before on 60,000 paragraphs
of documentation: no paragraph is masked that was not before.

## D-75. A task can begin an empty repository (2026-12-30)

**What was found.** The first thing somebody does with a new repository on GitHub is to ask for an app in it. It has no commit and no
branch. The task failed with "Could not read the cloned commit", or, with a base branch named, "Could not clone".

**Decision.**
- Such a repository gets a first commit in the sandbox, without files, on the branch the user named or the one GitHub has for it. The
  agent's change is measured against it, as against any other. The agent is told that it begins the repository, and to add a README
  and a `.gitignore`.
- That commit is always the same: author, date and message are fixed, and so is its id. After the approval, the server makes it once
  more by itself and pushes it to the base branch, then the change. Nothing is pushed before the approval, and nothing has to be
  believed about what came out of the sandbox.
- If somebody has begun the repository meanwhile, the change goes on top of their commit. If both have written the same file
  differently, the push stops, as for any other branch that moved (D-18).

**What we did not do.** Put the whole app straight on the main branch: a pull request shows it first, as every other change.

**How it is checked.** `test_github_source.py`, `test_delivery.py` (a pull request, straight to main, two tasks at once, begun meanwhile
by somebody else, tried again), `test_delivery_stage.py` from the clone to the branch, and `test_delivery_docker.py` with the
sandbox's own git.

## D-76. Why GitHub did not take a push (2026-12-30)

**What was found.** When a push was refused, the task card showed the last three lines of git's output: "failed to push some refs". What
GitHub had to say stood further up: a key its own scan had found, with the file and the line; a file in `.github/workflows` that the App
may not change; a file over 100 MB; an archived repository; a rule of the repository.

**Decision.** `refusal` (`repo/delivery.py`) knows these answers and says what it is, where it is and what to do about it. None of them is
tried again by itself. The work is kept, so "resume" goes on from there once it is allowed.

**How it is checked.** `test_delivery.py`: GitHub's own words for each, and a real push that a hook refuses with them.

## D-77. The saved change is exact, and a native CLI really stops (2026-12-30)

**What was found.** Tests for the branches that no test had reached showed faults that a run only shows now and then.

**The agent-server does not give a command's output exactly.** It decodes each piece of at most 8 KB that it reads by
itself, so a letter of several bytes (₹, é, ─, every letter of Tamil or Hindi) across two pieces becomes `U+FFFD`.
Every change over 8 KB with such text was reviewed and saved with broken letters; a task that went on from it either
threw the earlier work away (the patch did not fit) or put the broken letters into the files. The pull request itself
was always right: it is made from a git tree and copied out as a file.

- `codefactory.agent.read_exactly` sends an output through `base64`. The diff, the list of files, the files of a
  resumed attempt and a native CLI's events are read this way. The output of checks is not: a wrong letter in a log
  harms nothing, and a check that runs out of time still shows what it said until then.
- A change of a file in another encoding (Latin-1) cannot be saved as text. It is shown, ends with `…[not UTF-8]`, and
  is not applied again, as a change that is too large.

**A native CLI was not stopped** at the step limit, only the shell around it: Codex worked on beside the checks, with the
login in its memory. In the sandbox, `kill -TERM -- -<group>` is an error (`dash` takes a group only after `-s`); on a
Mac there is no `setsid`, so Codex had no group. A number is used only
while it is still the process we started (its start time), and never 0 or 1: on a user's own computer a wrong number is
a program of theirs (D-66).

And in the same session (`codefactory.agent.native`):

- The search for the login in the change counted a search that failed or ran out of time as one that found nothing, and
  skipped `node_modules`, which is part of a change once a file in it is added. It now looks at what git follows and at
  what it would add, and a search that fails stops the delivery (`native_leak_check_failed`).
- One failed look at Codex's progress ended the run. Six in a row do now, over about a minute.
- An event line longer than 2 MB was read again and again until the time limit; it is left out now. What Codex wrote in
  its last second was lost if it was more than that.
- A folder that could not be removed at the first try failed the run. It is tried three times.

On a user's machine:

- One file that Code Factory refused kept all the others back: without the saved change, "resume" began from nothing. Each is sent on
  its own now.
- After one slow answer Code Factory was not told any more which apps still run, so a link could stay for an app that is gone. It is
  told again after ten minutes.
- A machine container that was killed and started again could leave a task's folder behind for good: whether the command that made it
  still runs was told by its process number, and in a container the same few numbers come back. The folder is locked while it is in
  use now; the system lets go of the lock however the command ends (harness, L3).

**How it is checked.** `test_exact_diff.py`, `test_exact.py` and `test_native.py`; `test_engine_docker.py` reads letters across the
server's pieces and stops a CLI that does not listen, both in the real sandbox. `LocalAgentWorkspace`, which most tests run on, now
decodes as the server does and uses the shell the server uses.

## D-78. The agent is told what a clone does not bring (2026-12-30)

**What was found.** In a repository with Git LFS the images are short text files, and the folders of submodules are empty. The agent
was not told, so to it they are broken: it can replace a logo, or add an image that then lies in the repository itself instead of LFS.

**Decision.** The task's text names the submodules and the LFS rules it finds, says that nothing there is broken, and that such files
are not to be changed or added. If the task needs that, the agent says so at the end.

**What we did not do.** Fetch LFS files, or upload new ones: the push would have to send them to another service with the user's
access, and the commit would not be the one that was reviewed. When somebody needs it, that is the place to begin.

**How it is checked.** `test_parts.py`.

## D-79. A model may think for minutes without a word (2026-12-30)

**What was found.** The largest order of the eval (N6, a service with roles, mails and Markdown from nothing) failed without a line
written: "The model did not respond in time". Planning it took the model three minutes. Current models leave the text of their
thinking out, the ACP adapter passes nothing on meanwhile, and our bridge gave a reply up after 120 s of silence. Six tries, thirteen
minutes, every one of them a working model.

**Decision.**

- The bridge asks the adapter for the model's own stream (`emitRawSDKMessages`). Its messages come about once a second and count as
  signs of life; what they say is not looked at. Agents that have no such stream (Codex, Antigravity, OpenCode) get 240 s.
- Whoever makes an answer gives up before whoever waits for it: bridge 600 s, model proxy 840 s, the agent's client 870 s, egress proxy
  900 s. It was the other way round (900, 600, 300), so an answer that took more than five minutes was thrown away while it was being
  written, and asked again from the start. A test compares the numbers.
- The model proxy sends a blank every 25 s while an answer that is not streamed is made. JSON allows it, and what stands between a
  user's machine and the gateway no longer breaks the connection off. An error after that comes in the body, with its status as the
  code, which clients read as well.
- When a task ends or a chat is closed, the model stops. It worked on for nobody before. A sandbox that hangs up by itself still
  pays for the whole answer.
- A refusal of the model (its safety rules) is the error `model_refused`. The adapter gives it as text, "API Error: …", and a task
  ended well with that as its summary. It is not asked again.

**How it is checked.** `test_client.py` and `test_bridge.py` of the bridge, `test_long_answers.py` (also with the client the agent
uses), `test_model_access.py` for the order of the limits, and N6 with the real model: 28 of 28 hidden tests.

## D-80. The least a call costs counts everything that goes on (2026-12-30)

**What was found.** Fuzzing: a task with 0.20 USD left made a call of 4 USD. The proxy refuses a call that costs more than what is left,
by the least it can cost, but it counted only the texts in messages and tools: not the other fields (an answer's schema), not names (a
tool's parameters), and nothing that began with `data:`, picture or not. Letters of several bytes counted as one.

**Decision.** One token for eight bytes of every field that goes on, names and empty values too; only a picture's data is left out.
That is still half of what text usually has, so no honest call is refused for it.

**How it is checked.** `test_hostile_sandbox.py`, and the target `model-proxy` of the fuzzer on six seeds.

## D-81. An interrupted task goes on from what was done (2026-12-30)

**What was found.** A task whose computer lost its connection, for a moment or because the lid was closed, went back to the queue
(D-44) and began from nothing: an hour's work gone, up to five times. The same after every restart of a worker. The change was even
saved each time, by the step that collects it when a run is stopped, and nobody read it. `codefactory logs -f` ended at the first
lost connection too.

**Decision.**

- A task that starts again puts its own saved change into the fresh checkout, and the agent is told what is there and that the
  interruption had nothing to do with the work. It uses what `resume_from` uses, so a branch that moved is merged. When a task
  resumes another and was itself interrupted, its own change is used: it contains the other one.
- On a machine the change waits on that computer, in the task's folder, readable by its user only; the rest of the folder is
  removed as before. It goes when the task ends, when the machine is removed, on logout, or after seven days (the task was
  cancelled meanwhile).
- The task is still stopped when the connection ends. Keeping it alive without Code Factory would mean an agent without a model,
  and nobody who could stop it. The agent's conversation is lost, its work is not.
- A crash of the worker or a power cut saves nothing; what an earlier start saved is still used.
- `logs -f` connects again and goes on after the last step it showed, as long as the error can pass.

**How it is checked.** `test_executor_faults.py` breaks the connection at every call a task makes after its agent began, starts it
again and looks at what the second agent finds; `test_resume.py`, `test_logs.py`; L10 of the machines harness takes a
machine off the network in the middle of a task.

## D-82. What helps for a moment has an expiry too (2026-12-30)

**What was found**, by looking at a computer after many test runs: two containers that measure a package cache, created and never
started, days old. A process that is killed between creating and removing one leaves it, and Docker does not drop a volume that any
container names, so the cache of that repository stayed for good. And on users' own computers nobody dropped old caches at all:
only the reaper did, which runs with the worker.

**Decision.**

- Such a helper (this one, and the one that sets a sandbox's firewall) carries an expiry of ten minutes, in the label a sandbox has.
  Whoever removes expired sandboxes removes it, without knowing what it is.
- `codefactory up` in Docker mode does the same whenever it connects: expired helpers, and caches older than 30 days that no
  container uses. It takes at most 30 s, and a failure is no reason not to work.

**How it is checked.** `test_docker_provider.py`, `test_runtime.py`.

## D-83. The deployed API has the profiles and the screenshots (2026-12-30)

**What was found**, by going through the steps for a real server: the API's image had no profiles and the API no way to the tasks'
files. On a developer's computer it runs in the repository, where both are. Deployed, the plugin page would have offered no model
and shown a budget and a time limit that nobody had set, `CF_USER_PROFILES` would have done nothing, and no task card would have
had a picture ("That screenshot is no longer stored"). Tasks themselves ran, so C2 and K2 passed.

And since D-101 the API did not start at all with Compose: it is given an empty `CF_USER_TOKENS_KEY`, so that it never has the
worker's, and took that for a broken key. Only a deployment shows that, and none had been made since.

**Decision.** An empty key of that pair is no key. The profiles are in the API's image, the same files as in the worker's (`CF_PROFILES_DIR=/app/profiles`). The API mounts
the workers' volume read-only and only for screenshots: what it answers with is a name from the task's own list. It could read
other tasks' files there if somebody took it over; their changes and events are in its database already.

**How it is checked.** `test_deploy_manifests.py`, `test_user_tokens.py`; C17 and K14 of `evals/deployments` ask the deployed API as
Superfill does. C18 puts the README's Caddy in front and connects a user's computer through it.

## D-84. A public repository, and an installer that needs no gateway (2026-12-30)

**Why.** The code becomes public: anybody may use it, nobody may sell it. And a user should be able to install the command from one
address that is always there, not only from a deployment's gateway.

**Decision.**

- **PolyForm Noncommercial 1.0.0**, unchanged, in `LICENSE.md`; whose it is and the licence of the OpenHands packages in `NOTICE`. The
  usual open source licences all allow commercial use, and Creative Commons' noncommercial ones are not made for software.
- **Contributions come with a licence for us that allows commercial use** (`CONTRIBUTING.md`). Without it we could not use them in
  Superfill: they would be noncommercial for us too.
- **`install.sh` in the repository installs from the latest GitHub release.** It is the gateway's script with another source, written by
  `deploy/build_release.py`; a test fails when the two are apart. A release is one archive with the packages, an index of them,
  constraints and the licences. The script checks its checksum, keeps it in `~/.local/share/codefactory` and gives uv that folder
  as the first index, so our names are never looked for on PyPI (D-44).
- **A tag makes a release** (`.github/workflows/release.yml`), after the command was installed on Linux (both processors) and macOS. It also
  publishes the sandbox image for both, which Docker mode downloads (`CF_MACHINE_SANDBOX_IMAGE`).

**What the first tries showed.** With a space in the home folder's name uv took half of the index's address and looked for our packages
on PyPI. When the script installed uv itself, it did not say that the command was not in the user's PATH, and fetched uv again the
next time. On Alpine it ended after minutes in a compiler's error; now it says at once that Alpine does not work.

**How it is checked.** `test_installer.py`, and by hand on Debian, Ubuntu (Intel), Fedora and macOS.

## D-85. Users' computers only: a server that runs no task (2026-12-30)

**Why.** The first real use is on users' own computers, with a server that already runs Superfill under Coolify. The deployment we had
needs the server's Docker for the worker. Whoever has that socket is root there, and has Superfill's data.

**Decision.**

- **`CF_CLOUD_TASKS=false`.** The worker takes no task. It pushes what users approved, ends what waited too long, and never asks for
  Docker. The API refuses to start with it when no address for machines is set, since nothing would then run a task.
- **"Cloud" then means the user's own computer:** their only one, or the only one that is connected. With several, the answer asks which. With none, it
  says how to add one, and no task is left waiting for a computer that may never come. `run_app` never falls back to a cloud that is not there.
- **`deploy/docker-compose.laptops.yml`** is that server: database, API, worker, machine gateway. No Docker socket, no published port, a memory limit
  each. Only the API is in Superfill's network, only the gateway has a domain. Services are called `codefactory-…`: Docker answers a
  service's name in every network it is in, and a shared one may have another `postgres`.
- **Secrets have names of their own there,** without `CF_`, and each service names the ones it gets. Coolify adds its whole `.env` to every
  container, and where a file has `CF_SUPERFILL_SECRET: ""` it puts the real value back (read in its `applicationParser`). The way
  `docker-compose.yml` keeps secrets from a process would have given the gateway on the internet the secret with which one can act as any user.
- **A release does not wait for a Mac.** GitHub found no macOS runner for v0.2.0 and gave up, so it was never published. A Mac on which the
  command does not work still stops a release. Each release also publishes the machine image.

**A first start that failed.** Docker fills a new volume from the image of each container created with it. Three of ours were created at once, and
one start of `docker-compose.yml` ended with "file exists". It happened once, on a busy computer, and 125 further tries did not bring it
about again. The migration, which is created before the others, now has the volume as well, so only one container ever fills it.

**What CI had against us.** `make test` failed on GitHub and never here, since we run the folders side by side and it runs them in one process. A
server that one test started with uvicorn's own log settings left them to all later tests. And one test removed a machine before it had
been welcomed, which ends another way. CI now names the failed tests as annotations, which can be read without a login.

**How it is checked.** `evals/deployments/laptops.py`: the file changed as Coolify changes it, behind Traefik with Coolify's labels. A computer connects, does a
task, and after the approval its change becomes a pull request on a stand-in for GitHub; no token that can push is asked for
before. After an update it connects again by itself. `test_deploy_manifests.py` fails when a service could get a secret it does not need.

## D-102. Claude with your own login, on your own computer (2027-01-01)

A user's computer can be the model of the Beats agent for tasks on a `claude-acp` profile: `codefactory up --use-claude-login`.

```
sandbox -> per-task model proxy (the computer) -> ACP bridge (in the codefactory process) -> claude-agent-acp (stdio)
```

- **The login stays on the computer.** Unlike Codex native (D-42), nothing of it is copied into the sandbox. The sandbox gets
  a token for this task's model and budget, on the one `host:port` its firewall opens for it.
- **One listening port.** The bridge is called in-process, so it listens nowhere. The proxy binds loopback (Docker Desktop) or
  Docker's own bridge address (Linux), never every address; when that address is not known, the option is refused.
- **Claude as a model only.** No tools, no settings files (so no hooks or plugins of the user's), no MCP servers, an empty
  folder, and an allow-list of environment variables. The server names the model from a fixed set, never the program.
- **Off by default, Docker mode only.** One bridge and proxy per task, gone when the task ends.
- **The server** needs no change beyond offering the profile (`CF_USER_PROFILES`). Without the option, a `claude-acp` task
  asks the server for its model as before.

**Then open, closed by D-106:** the npm package was pinned but npm chose its dependencies on the computer.

## D-103. `codefactory update`, and a notice when there is one (2027-01-01)

Users had to find the install command again to get a new version, and could not tell that there was one.

- **`codefactory update`** runs the install script of the Code Factory this computer is logged in to: what the first install
  ran, from the same address, without redirects.
- **A notice.** `codefactory up` and `run` compare a hash of each installed package's code with `/dist/build.txt`, which
  `deploy/build_machine_dist.sh` writes, and say once per build that there is another version. The version numbers do not
  change with each deployment, so they are not used. No protocol change: an older server has no `build.txt`, and nothing is said.
- **Not automatic.** A server that was taken over would otherwise put its code on every connected computer. An opt-in
  automatic update can come later.

**Not noticed:** a deployment that changes only third-party dependencies, and none of Code Factory's own code.

## D-104. Claude Code as the whole agent, on a user's own computer (2027-01-01)

Beside Claude as the model of the Beats agent (D-102), users asked for Claude Code as the agent itself.

- **The unmodified program, run directly:** `claude -p --output-format stream-json` in the task's sandbox, read and
  stopped as the Codex CLI is (D-42). Not through ACP or the Agent SDK: one runner for both CLIs, and no adapter.
- **No credential in the sandbox.** Unlike Codex native, nothing is copied in. Claude Code gets a pass for the task and
  the address of a pass-through in the `codefactory` process, which swaps the pass for the real API key or token and
  forwards to `api.anthropic.com` only. Verified with a fake Anthropic: Claude Code sends the same headers there as it
  would to Anthropic, so only the credential is changed.
- **What a pass is good for** (the task's code can read it): the task's one model, until the task ends, within the
  budget when billed to an API key; no tools that run at Anthropic, no paid extras, and no file or image by address,
  which would have led around the sandbox's network rules.
- **Tightened in review, before the merge (2027-01-02).** Only the `anthropic-beta` values Claude Code was recorded to
  send go on; a tool added in the middle of a conversation must be the task's own; context may be cleared but not
  compacted by Anthropic, which is billed apart. A call is counted before it is sent, at the most it can cost, and
  corrected from its usage, so hanging up does not make it free; of a task with a budget, one call gets at most 32,000
  output tokens and no more than the budget still covers. `--pass-env` refuses the Claude credential itself. A new Claude
  Code version in the image means recording its requests again: a beta it needs and is not listed is dropped.
- **The user chooses what pays:** `--use-anthropic-key` (`ANTHROPIC_API_KEY`) or `--use-claude-login`
  (`CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`). Code Factory reads only these variables, never a Keychain or a
  login file.
- **Terms.** Anthropic asks products to use API keys and forbids them to route requests through subscription credentials.
  The owner decided to offer the subscription as each user's own opt-in, as OpenHands does, with the API key beside it,
  and to say so: `codefactory up` warns, and `MACHINES.md` says it. D-102 has the same question and the same answer.
- **Shipping the sandbox image** now ships Claude Code. Anthropic allows preinstalling it in a product to those who have
  accepted its Commercial Terms.

**Not done.** Not yet run against the real Anthropic API, with a key or a token. A user's token is not renewed.

## D-105. `codefactory up` as a service (2027-01-02)

After a reboot a computer took no tasks until its user started `codefactory up` again.

- **A service of the user's account,** not of the system: a LaunchAgent on macOS, a systemd user unit on Linux. No root,
  and it has the user's rights and logins and no more.
- **No secret is written.** The service keeps where programs and Docker are (`PATH`, `DOCKER_HOST`, ...) and no other
  variable: no `--pass-env`, API key or setup token. So Claude Code as the whole agent (D-104) does not run in it. Saving
  a key for the service is left open until somebody needs it.
- **Docker mode unless asked otherwise.** Host mode needs `--yes`: after a reboot nobody is there to be asked.
- **Containers** have their restart policy instead.

## D-106. The Claude bridge from a lock file (2027-01-02)

`npx -y claude-agent-acp@0.119.0` fixed one package; npm chose the 117 under it on each computer, on the day.
`codefactory` now ships `claude_bridge/package-lock.json` and installs it with `npm ci --ignore-scripts`: every package
at one version, checked against its checksum, and none runs a script at install. The bridge is started with `node`.
Updating the bridge means making a new lock file in that folder (`npm install --package-lock-only`) and reading what
changed. The CLIs in the sandbox image are still pinned at their top package only.

## D-107. Checks without a push, and a public note (2027-01-02)

Another service (`redbeats`, security review) gives Code Factory tasks whose prompt describes an unfixed flaw.

- **`deliver: "nothing"`** in `create_task`: the change is made and the checks run, and nothing is pushed, whatever the
  user's settings say. `require_approval` cannot do this: a user may have turned approval off.
- **`public_note`**: the branch name, commit message, pull request title and body are made from it. The prompt, the
  agent's answer and the check commands are left out of GitHub. Such a task always waits for approval before it pushes,
  whatever the user's settings say. With `deliver: "nothing"` as well, its checks get none of the repository's stored
  secrets: they may run a script that a model wrote to demonstrate a flaw.

Both are new and optional. A task without `public_note` is sent to a machine as before; one with it needs a machine of
this version, and an older one refuses it instead of publishing the prompt.

## D-108. A sandbox starts without unpacking its agent-server (2027-01-02)

Waiting for the sandbox was the largest part of a task that is not the model. The agent-server is one PyInstaller file:
every start unpacked 310 MB into `/tmp` before a line of it ran.

- **Unpacked once, in the image.** `sandbox-image/launcher/openhands-agent-server.c` gives the program's bootloader the
  environment its own parent process would have, pointing at the unpacked folder. Sandboxes write kilobytes at start
  instead of 325 MB, which also was that much of each task's disk limit. The image is about 310 MB larger.
- **A compiled launcher with the server's name,** not a script: `nodump.so` keeps its preload, and with it the server
  unreadable to the agent, only for a process of that name.
- **It leans on PyInstaller's own variables,** which may change. The image build starts the server and fails if it
  unpacked itself again. Without the folder the launcher just starts the server, as before.
- **Also:** the readiness probe backs off to 0.25 s instead of 2 s, and a command's output is asked for after 10 ms,
  doubling to 100 ms, instead of after 100 ms.

Measured with `evals/perf/bench.py` (real sandbox and agent-server, a scripted model).

**Not done.** Kubernetes' readiness probe is unchanged. Not built or run on x86-64.


## D-109. The ACP bridge reads the calls Claude nearly wrote right (2027-01-02)

The evals showed the bridge refusing whole replies, every call in them, which the model then wrote again.

- **Arguments beside `name`** instead of under `arguments`, also with the brace that would have closed it. Taken only
  when every key is a parameter of that tool and none it requires is missing. Without the stray brace such a call was
  accepted with *no* arguments: a `finish` lost its summary, or its question to the user.
- **A mention of `<tool_call>`** in the model's own words before the call, and the format quoted back.
- **`str_replace` called as a tool:** it goes to the one tool that has that command.
- **Not guessed:** JSON that is broken inside a string (an unescaped quote in a command) is still refused.

Over the 275 replies of two eval runs on `claude-acp-fast`: refused by the old parser 14, by the new one 6, none newly
refused; two `finish` calls that had lost their message keep it.

## D-110. Claude is asked for `<invoke>` blocks; harder eval tasks (2027-01-02)

All 11 eval tasks passed every time, so they could not show whether a change helped or harmed.

- **Four harder tasks** on a new, larger fixture, `hire-desk`.
- **`--call-format`** (`CF_ACP_CALL_FORMAT`): `invoke` by default for Claude, `json` for the other agents, which were
  not tried with it. Asked for JSON, `claude-sonnet` still wrote `<invoke>` in 81 of 97 replies that made calls, so
  this mostly makes the instructions match the model. A value there needs no escaping.
- **The `<invoke>` reader was cutting values short** at the first `</parameter>`: a file about the format would have
  been written in part. A closing tag now ends a value only where the next parameter or the end of the call follows.

Measured on the four new tasks, three runs each, both formats side by side on `claude-acp-fast`: passed 11/12 (json)
and 12/12 (invoke), one reply refused in each, median 93 s and 94 s, median cost $0.196 and $0.170. Too few runs to
say one is better; nothing says `invoke` is worse.
