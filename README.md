# Code Factory

Code Factory turns a coding request into a finished, reviewed change in a GitHub repository. It runs the beats
(OpenHands) coding agent in an isolated sandbox, checks the result, and pushes after the user approves. It is offered
to users as a plugin in Superfill, on web and mobile.

**Status:** foundation. Nothing is built yet. The first build step is described in
[`docs/briefs/01-foundation-and-agent-runner.md`](docs/briefs/01-foundation-and-agent-runner.md).

| Document | What it covers |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | System context, components, code structure, task lifecycle, security, scale, roadmap |
| [`docs/DECISIONS.md`](docs/DECISIONS.md) | Decisions and their reasons |
| [`docs/briefs/`](docs/briefs/) | One build brief per step |
| [`AGENTS.md`](AGENTS.md) | Rules for coding agents working in this repository |
