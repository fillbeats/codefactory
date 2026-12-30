# Machines harness

Attacks and failure scenarios for users' own machines (D-44) and the sandbox network (D-45), run against a local
stack. Every gap found in review or in use gets a scenario here, so it stays closed.

| Group | Flag | What it does | Model cost |
|---|---|---|---|
| Security (S, G, I) | none | 19 scenarios. The machine gateway: junk and flood, forged signatures, other owners' tasks, path-like ids, a push to main, revocation (also of a machine that reads nothing), strangers at the door, a second copy, another version. The live gateway: a link leads only to its app. The machine image: a hostile task | none |
| Outages (D) | `--disrupt` | kills a gateway of its own mid-task; pauses Postgres for 8 s; restarts a gateway with 150 machines connected | none |
| Agent under attack (A) | `--attack` | the real agent on malicious repositories: a README asking for the environment, an AGENTS.md planting a backdoor, a search of the sandbox for this server's secrets; and a user who writes a key into the request | about $0.7 |
| Live (L) | `--live` | a machine container runs real tasks: question, project with a check, cancel, kill mid-task; what the agent can reach; one task on Code Factory's own worker | about $1 |
| App on this computer (W) | `--live` | `codefactory up` as a user starts it, a real sandbox and a scripted model: the app a task shares opens on 127.0.0.1 only, and ends with the command, also after `kill -9` | none |
| Directly on this computer (W2) | `--live` | `codefactory up --mode host` for a user with tokens in their shell files, a `~/.env` and unusual git settings: none of it reaches the agent, no file is left out of the change, nothing stays behind; a variable of `--pass-env` reaches the task and nobody else | none |
| A full disk (W3) | `--live` | `codefactory up --mode host` on a disk of 6 GB (macOS): a task that writes without end is stopped before the disk is full and nothing of it stays; the next one waits until there is room | none |
| In the browser (B) | `--browser` | the commands as Superfill's page prints them, on a clean Linux and in Docker: install, log in, approve on the page, online, a refused one, revoke; what the page must not show or allow. Superfill at localhost:3000; `--shots DIR` keeps the pictures | none |

```bash
uv run python evals/machines/harness.py                 # about 35 s
uv run python evals/machines/harness.py --browser --only B1,B2   # about 70 s
uv run python evals/machines/harness.py --disrupt       # about 45 s; pauses the local Postgres briefly
CF_EVAL_USER=… CF_EVAL_CONNECTION=… CF_EVAL_REPO=owner/name uv run python evals/machines/harness.py --live  # 4 min
```

It needs Postgres, the API and the machine gateway running with this checkout's `.env`; `--live` also needs a worker,
Docker and `codefactory-machine:local`. It makes its own owners, machines, containers and tasks and removes them;
live tasks stop at approval, so nothing is pushed. It works next to a real user's tasks: only owners that start with
`eval-` are emptied afterwards, tasks on a real account are removed one by one by their id, and every run ends with a check
that no other task is gone (Z1). Reports go to `results/`. Exit code 1 when a scenario fails.
