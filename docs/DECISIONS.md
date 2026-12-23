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
