# Run Code Factory on your own computer

`codefactory` is a command that lets your own computer do the work of your Code Factory tasks. You still create tasks in
Superfill, approve the change there, and Code Factory still pushes it. The coding agent, the repository's copy, the
builds and the tests run on your side.

This page is for two readers: whoever uses a machine (the first half), and whoever deploys Code Factory for others (from
[Setting it up](#setting-it-up)). Why things are as they are: [DECISIONS.md](DECISIONS.md) D-44 and D-59 to D-82.
[`machines-overview.html`](machines-overview.html) shows it on one page, with pictures.

## Start

```bash
# for this user only, no root; run it again to update
curl -fsSL https://raw.githubusercontent.com/fillbeats/codefactory/main/install.sh | sh
codefactory login                                       # opens Superfill; compare code and fingerprint, approve
codefactory up                                          # waits for tasks until Ctrl-C
```

It runs on macOS and Linux (not Alpine), and on Windows inside WSL. That is the latest release on GitHub;
`CODEFACTORY_RELEASE=v0.2.1` before `sh` takes another one. Each deployment also serves the version that fits it, at
`https://<machine gateway>/install.sh`.

The plugin page in Superfill (Code Factory → machines) shows these commands with your addresses filled in, lists your
machines, and removes one. Send tasks to a machine by saying so ("run it on my laptop"), or choose it once under "Run
tasks on".

**One task only.** `codefactory --id <task>` runs one task here, now, with its progress in the terminal: any of your tasks
that still waits, whether for this machine or in the cloud's queue.

**In a container, without installing anything:**

```bash
docker run -it --rm -v codefactory:/var/lib/codefactory <machine image> login
docker run -d --restart unless-stopped --cap-add NET_ADMIN -v codefactory:/var/lib/codefactory <machine image> up
```

`NET_ADMIN` is for the firewall that keeps tasks away from your network. Tasks never get it. The second command waits as
long as nobody is logged in, and again when you remove this machine: run the first one again and it goes on, or remove the
container.

## The three ways to run tasks

| | Where the agent works | It can reach | Use it when |
|---|---|---|---|
| **Docker mode** (`up`, the default when Docker runs) | a new container for each task | the internet | normally |
| **Machine image** (`docker run … up`) | the image's container, a user of its own for each task | the internet | nothing but Docker is installed |
| **Host mode** (`up --mode host`) | a folder on your computer, as you | everything you can | the task needs your computer itself; it asks first |

The first time, Docker mode downloads the image that tasks run in: about 2 GB, once.

Host mode is honest about what it is: the agent can read what you can read, and a repository's content can steer an agent.
Each task has a home folder of its own there, so it does not meet your settings by accident: not the tokens in your
`~/.bashrc` or a `~/.env`, not your git logins or ssh keys, and not your `~/.npmrc`, `~/.m2` or `~/.gradle` either. (By
accident: a program that asks for your real home still finds it.) Without a terminal to ask in, `--yes` says yes.

**Private packages, or anything else a task needs a token for:** name the variable, in any of the three ways.

```bash
export NPM_TOKEN=…
codefactory up --pass-env NPM_TOKEN                     # docker run -e NPM_TOKEN … up --pass-env NPM_TOKEN
```

The agent can read it, and so can every package it installs: give it a token that can only read. It is masked in all that a
task reports and saves. What the agent itself reads or prints is part of its conversation with the model, and that goes
through Code Factory.

**A company network that replaces certificates:** point `SSL_CERT_FILE` at your company's bundle for the command, and in host mode
add `--pass-env SSL_CERT_FILE`, so that the agent trusts it too. Without that a task ends with "the model is unavailable".

## Every day

| Command | What it does |
|---|---|
| `codefactory up --slots 2` | two tasks at once (at most 8, and what the server allows) |
| `codefactory tasks` | your recent tasks |
| `codefactory logs --id <task> -f` | a task's steps, as they happen |
| `codefactory approve --id <task>` / `cancel --id <task>` | as in Superfill. When the change seems to contain a key, it shows where and asks first (`--yes`: approve all the same) |
| `codefactory status` | who this computer is, and whether Code Factory answers |
| `codefactory update` | installs the version your Code Factory has now |
| `codefactory logout` | removes this computer from your account and deletes its key |

- **The app a task builds opens on your computer.** In Docker mode it stays up after the task, at a link like
  `http://app-3f9c….localhost:55012/`, for you only. It ends with the command, after its time, or when a third one comes.
- **The connection breaks, the computer sleeps, the server is updated:** the command reconnects by itself, and so does
  `logs -f`. A task that was running starts again, with what its agent had changed so far already in place. After five
  such starts it is stopped, and you are told.
- **Ctrl-C** stops the running task and removes its containers. What a killed command left is removed by its next start.
- **Logging in again** gives this computer a new key. Its earlier login works until the new one is saved, then it is removed.
- **To update,** stop `codefactory up`, run `codefactory update`, and start it again. `codefactory up` says when your Code
  Factory has another version (D-103); nothing is installed unless you ask. A computer whose `codefactory` has no `update`
  command yet runs the install command once more. With the machine image: `docker pull` it, remove the container and run
  the second command again; the login is in the volume and stays.
- **Run again after a reboot.** `codefactory service install` (add `--share-cli-logins` or `--use-claude-login` if you
  use them) starts `codefactory up` now and again after a reboot or a crash (D-105). `codefactory service status`,
  `restart` (after `codefactory update`) and `uninstall`. On a Mac it starts when you log in; set Docker Desktop to start
  at login. On Linux, `loginctl enable-linger` once starts it at boot. API keys and setup tokens are never saved, so a
  service does not run Claude Code as the whole agent: run `codefactory up` yourself for that.
- **Your CLI logins stay yours.** A task whose agent is Codex uses this computer's login only with `--share-cli-logins`.
- **Claude with your own login.** With `codefactory up --use-claude-login` (Docker mode, Node.js installed, signed in to Claude
  Code), tasks on a Claude profile get their replies from Claude on this computer. The login stays here, and the tasks
  count against your Claude usage limits (D-102). The server has to offer the profile (`claude-acp` in `CF_USER_PROFILES`).
- **Claude Code as the whole agent.** Claude Code works in the task's sandbox with its own tools (D-104). Choose what it
  is billed to; the key or token stays on your computer, and the sandbox gets a pass that is good for one task:
  - **An API key (within Anthropic's terms):** `export ANTHROPIC_API_KEY=…`, then `codefactory up --use-anthropic-key`.
    Billed per use; each task stops at its budget.
  - **Your subscription:** run `claude setup-token` once, `export CLAUDE_CODE_OAUTH_TOKEN=…`, then
    `codefactory up --use-claude-login`.

  Docker mode only. The server has to offer the profiles (`claude-native`, `claude-native-opus` in `CF_USER_PROFILES`).
- **Before using a Claude subscription here:** Anthropic's [terms](https://code.claude.com/docs/en/legal-and-compliance)
  do not clearly allow using it through another product, and they ask developers to use API keys. Anthropic may enforce
  this without notice. The choice, and the risk to your Claude account, are yours.

## How it is kept safe

Three things must hold: nobody but you can use your machine, your machine gets nothing that is not yours, and a task can do
no harm on your computer.

| What could go wrong | What stops it |
|---|---|
| **Somebody steals a login token** | There is none. `login` makes a key on your computer and only its public half leaves it. Approving needs you, signed in, with your second factor or a fresh sign-in; code and fingerprint are shown on both sides |
| **A fake server, or somebody in the middle** | TLS is required for anything but this computer. Each connection signs a one-time challenge together with the server's address, so a signature works once, and only at the address you approved |
| **A web page in your browser connects** | Browsers always say where they come from, and the gateway refuses every connection that does. The command itself waits for no connection; it only makes one |
| **Floods, giant or broken messages, idle connections** | Limits on connections, message size, frames, memory and waiting time, below the WebSocket library; a client that breaks the protocol is cut off |
| **A lost or sold computer** | Remove it on the plugin page: it is cut off at once, in the middle of a task too. The token it cloned its last repository with can only read that one, and ends within the hour |
| **Your machine is taken over** | It gets, for a task it runs, a token that can only read that repository, and a model token with that task's budget. It never gets push rights, other tasks, other users' data or your workspace secrets. The change counts only on the task's own branch, after your approval |
| **The server is taken over** | All it can send is a task, checked here before it starts, never more at once than you allowed. In Docker mode and the machine image a task stays in its container. In host mode it is as strong as you are |
| **A repository tricks the agent** | In Docker mode it is in a container without rights, with limits on memory, disk and time, that cannot reach your computer or your network. When the task ends, its container is removed |
| **A task fills your disk** | No task starts with less than 4 GB free, and a running one is stopped when 2 GB are left, before your other programs notice. `codefactory up` says so and goes on when there is room; the task waits |
| **A key ends up on GitHub** | What you write in a request goes into the commit message and the pull request, without the keys and passwords in it. The whole change is searched, and a key in it is named, with file and line, before you approve |
| **Your app is seen by others** | Its port is open on 127.0.0.1 only, and its name is random, so it does not share cookies with your other local pages |

What remains, so that you know: in host mode the agent is you. Whoever copies the key file (`~/.codefactory/machine.key`,
readable by you only) is your machine until you remove it, and can approve your tasks as `codefactory approve` does. An app
you have running is open to everything on your computer, other web pages in your browser included: keep real data out of it.
With Docker Engine before 28 on Linux, computers in your local network can reach it too.

## Setting it up

The machine gateway is the one part that machines connect to. It is part of both deployments
([deploy/README.md](../deploy/README.md)), off until it has an address.

1. A DNS name with TLS in front of port 8782, for example `https://machines.codefactory.example`. WebSockets must pass,
   with read timeouts of at least a minute: the gateway pings every 20 s. Machines call the model through this address
   too. An answer can take 14 minutes, during which something is sent every 25 s, so nothing in front may limit how long
   one answer takes in all (Google Cloud's load balancer does, after 30 s, until its backend timeout is raised).
2. `CF_MACHINE_PUBLIC_URL` = exactly that address. Machines sign it and refuse any other.
3. `CF_MACHINE_TRUST_FORWARDED=true` when that proxy sets `X-Forwarded-For` or adds to it (the last entry counts), and
   machines cannot reach port 8782 past it. Without it all machines share the proxy's address, and one stranger's failed
   attempts slow all of them down; the gateway logs `machine_proxy_not_trusted` when it sees such a proxy.
4. Push two images where your users can pull them without a login: the machine image, named in `CF_MACHINE_IMAGE`, and the
   sandbox image, named in `CF_MACHINE_SANDBOX_IMAGE` (unset: `CF_SANDBOX_IMAGE`). Docker mode downloads the second one. An
   image tagged `:local` is never downloaded, so with one Docker mode works on your own computer only; the gateway
   says so when it starts (`machine_sandbox_image_not_published`).
   Each release publishes both: `ghcr.io/fillbeats/codefactory-machine` and `ghcr.io/fillbeats/codefactory-sandbox`.
5. Superfill: `CODE_FACTORY_URL` and `CODE_FACTORY_SECRET` as for the plugin. Login is at `<superfill>/cli/activate`.
   The command's default is `https://superfill.fillbeats.com`; another address goes in `codefactory login --server`.
6. One gateway only (one replica). During an update machines reconnect by themselves.

**No tasks on the server at all:** `CF_CLOUD_TASKS=false`. Then a task without a computer named goes to the user's only one, or the only
one that is connected; with several, Superfill asks which. Who has none is told how to add one. The server needs no Docker: see
"Users' computers only (Coolify)" in [deploy/README.md](../deploy/README.md).

| Setting | Default | |
|---|---|---|
| `CF_CLOUD_TASKS` | true | false: the server runs no task itself, only users' computers do |
| `CF_MACHINE_MAX_SLOTS` | 4 | tasks at once on one machine |
| `CF_MACHINE_HEARTBEAT_S` | 20 | ping interval; two missed answers end a connection |
| `CF_LIVE_MAX_S` | 10800 (3 h) | how long an app may stay up, on machines too |

To try all of it on one computer: [RUNNING.md](RUNNING.md), section 5.

## How it is checked

| | |
|---|---|
| `evals/machines/harness.py` | attacks on a running gateway (junk, floods, forged signatures, other users' tasks, a push to main, a second copy), a hostile task in the machine image, an app on this computer |
| `… --live --attack` | real agents on a machine: tasks up to approval, cancel, kill in the middle, resume, repositories that try to steal secrets |
| `… --disrupt` | the gateway is killed in the middle of a task; the database hangs |
| `evals/fuzz/fuzz.py` | random and mutated messages at every service, the machine's own side included; `cf-attack`, the tool our agents get, against our own services |
| `evals/deployments/` | the Compose and Kubernetes deployments, set up as their README says, then attacked; and `laptops.py`: users' computers only, as Coolify runs it |

Results are in the `results/` folder next to each. Run them after a change here.

## Not done yet

- More than one gateway replica.
- Creating a task from the command line (`codefactory create`); tasks come from Superfill.
- Windows: the installer is a shell script, and nobody has tried it under WSL. Checked are macOS and Linux containers.
