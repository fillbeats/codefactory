# Sandbox image

Every task runs in a fresh container from this image (D-6). It is the beats/OpenHands **agent-server** image plus a
few tools a coding agent commonly needs. The agent-server inside it is what the SDK in `packages/agent` drives over
HTTP.

## What is in it

| From | Contents |
|---|---|
| Base: `ghcr.io/openhands/agent-server:<AGENT_SERVER_VERSION>-python` | Debian 13, Python 3.13, Node 24 with npm and corepack, git, tini, jq, curl, make, gcc; the agent-server as entrypoint; user `openhands` (UID 10001); `/workspace/project` |
| Added by our `Dockerfile` | `ripgrep`, `unzip`, `build-essential` (g++ and friends); `pnpm` and `yarn` through corepack, downloaded at build time; system git defaults (`user.name "Code Factory"`, `user.email codefactory@localhost`, `init.defaultBranch main`, `safe.directory /workspace/project`); labels with the pinned versions; the agent-server already unpacked in `/opt/_MEI00000001agent0` and `launcher/openhands-agent-server.c`, which starts it from there (D-108) |

The entrypoint is the base's with the launcher in place of the server. The image runs as `openhands`, not root. The base image's Chromium is still there, but
Code Factory keeps the browser tool off (brief §2).

Labels, read by `cf doctor` to compare the image with the installed SDK without starting a container:

| Label | Value |
|---|---|
| `codefactory.agent_server_version` | `AGENT_SERVER_VERSION` from `VERSION` |
| `codefactory.beats_commit` | `BEATS_COMMIT` from `VERSION` |
| `org.opencontainers.image.version` | same as `codefactory.agent_server_version` |

## Build

```bash
sandbox-image/build.sh            # add --pull or --no-cache as needed; they are passed to docker build
sandbox-image/smoke.sh            # check the result
```

`build.sh` reads `VERSION`, builds for the host platform, and tags `codefactory-sandbox:<AGENT_SERVER_VERSION>-<first
8 characters of BEATS_COMMIT>` and `codefactory-sandbox:local` (the default `CF_SANDBOX_IMAGE`). Optional environment:
`VERSION_FILE` (another version file), `IMAGE_REPO` (another image name), `AGENT_SERVER_IMAGE` (another base image,
for example one built from our beats fork).

`smoke.sh` checks the labels, the user, every tool and git default (with no network), then starts the agent-server
with the same hardening the Docker sandbox driver uses (all capabilities dropped, `no-new-privileges`, 2 CPUs, 4 GB
without swap, 1024 processes, port published on `127.0.0.1` only) and waits for `/ready`. It also checks that the
`/api` routes refuse requests without the session key and that `sudo` is blocked.

Measured on an Apple Silicon Mac (Docker Desktop, arm64): image 5.8 GB (the base is 5.7 GB), agent-server ready in
about 5 s, idle at about 420 MB of memory and 35 processes.

## Tools for the agent

| Command | What |
|---|---|
| `cf-preview <url>` | Screenshots (desktop and mobile) and what is wrong with the page (D-24) |
| `cf-live <port> -- <command>` | Keeps the app running for the user, at a link (D-36) |
| `cf-attack <port> --login '…' --other '…' --request '…' -- <command>` | Sends the server or website it built what an attacker would, as nobody and as a second account too, and says what breaks: web pages, JSON, forms, uploads, zips, shared links, WebSockets (D-48) |

## Rules

- **Bump the SDK and the image together (D-3).** `VERSION` holds the one beats commit and agent-server version.
  The SDK in `packages/agent/pyproject.toml` must be installed from the same commit, a unit test checks that, and the
  runner refuses a server whose `/server_info` version differs from the SDK. To upgrade: change `VERSION` and the SDK
  pin in the same change, rebuild, run `smoke.sh` and `make test-docker`, then the evals.
- Add a tool only when agents keep needing it and it is not in the base. Each addition grows every sandbox.
- Do not change the entrypoint or the user. The launcher must keep the name `openhands-agent-server`: `nodump` knows the server
  by it (D-108).

## Notes for the sandbox driver

- The agent-server starts with `cap_drop=["ALL"]` and `no-new-privileges`; it needs no capability back.
- The base image gives `openhands` passwordless `sudo`. `no-new-privileges` blocks it (setuid cannot raise
  privileges), so the agent cannot install system packages. Keep that flag on.
- `/server_info`, `/ready`, `/alive` and `/health` answer without the session key; everything under `/api` needs the
  `X-Session-API-Key` header.
- The base image sets `OH_ENABLE_VSCODE=true`, which starts a VS Code server (code-server and a proxy) that Code
  Factory does not use. With `OH_ENABLE_VSCODE=false` an idle sandbox drops from about 420 MB and 35 processes to
  about 350 MB and 5 processes. The Docker driver defaults it to `false`; `SandboxSpec.env` can override it.
