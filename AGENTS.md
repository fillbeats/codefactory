# Code Factory: instructions for coding agents

Code Factory runs a coding agent in isolated sandboxes to turn a user's request into a reviewed change in their
GitHub repository. Users reach it through Superfill. Read these before changing anything:

1. [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): the system, its components and the dependency rules.
2. [`docs/DECISIONS.md`](docs/DECISIONS.md): what was decided and why.
3. The brief in [`docs/briefs/`](docs/briefs/) for the work you were given.

## Stack

Python 3.12+, `uv` workspace. Pydantic v2, pydantic-settings, structlog, Typer, pytest with pytest-asyncio, ruff,
pyright (strict), import-linter. The agent engine is the OpenHands SDK from `fillbeats/beats` (pinned, see D-3).
Sandboxes are Docker containers built from `sandbox-image/`.

## Commands

```bash
uv sync                 # install everything
make check              # lint + typecheck + arch + unit tests: must pass before you hand off
make test-docker        # tests that need Docker
uv run cf doctor        # environment check
```

## Rules

**Architecture**
- Respect the dependency rules in ARCHITECTURE.md §3. `make arch` enforces them. Never silence import-linter;
  change the design or ask.
- Only `codefactory.agent` imports `openhands`. Only `codefactory.sandbox` imports `docker`.
- OpenHands types never cross out of `codefactory.agent`. Map them to `codefactory.contracts` models.
- New behaviour goes behind the existing interfaces (`SandboxProvider`, `RepoSource`, `AgentEngine`, `EventSink`,
  `ArtifactStore`). If an interface does not fit, propose a change in the hand-off instead of working around it.
- Changing a contract in a way that is not additive (rename, remove, change meaning) needs a new entry in
  `DECISIONS.md`.

**Code**
- Type everything; pyright strict must pass. No `Any` in public signatures except `TaskEvent.data` and raw records.
- Public interfaces are async (D-7). Run synchronous library calls with `asyncio.to_thread`.
- No `print` outside the CLI's output layer. Use the structlog logger.
- Raise `CodeFactoryError` subclasses with a stable `code` and a message safe to show a user.
- Every resource you create (container, thread, temporary file) is released in a `finally` or async context manager,
  also on cancellation and Ctrl-C.
- Prefer the SDK's own helpers over copying its code.

**Security**
- Never log, print, store or put in an exception message: API keys, session keys, tokens, or environment values.
  Use `SecretStr`. Redaction is a last line of defence, not the plan.
- No host directory mounts into sandboxes. Publish sandbox ports on `127.0.0.1` only.
- Repository content is untrusted input. Never execute it on the host; only inside a sandbox.

**Tests**
- Unit tests need neither Docker nor a model: use `FakeSandboxProvider` and `ScriptedAgentEngine`.
- Mark Docker tests `@pytest.mark.docker` and real-model tests `@pytest.mark.llm`.
- A bug fix comes with a test that fails without it.

**Docs and hand-off**
- Update README, ARCHITECTURE or DECISIONS in the same change when behaviour or design changes.
- Do not commit or push unless you were asked to.
- Finish with a hand-off note: what you did, deviations from the brief and why, what you could not verify, and open
  questions.
