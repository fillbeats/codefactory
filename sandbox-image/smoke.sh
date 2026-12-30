#!/usr/bin/env bash
# Smoke-test a built sandbox image: tools, git defaults and labels, then start the agent-server with the same
# hardening the Docker sandbox driver uses (brief §4.2) and wait until /ready answers.
#
# Usage: sandbox-image/smoke.sh [image]        (default: codefactory-sandbox:local)
# Exit code 0 when every check passes. The container is always removed.
set -euo pipefail

image="${1:-codefactory-sandbox:local}"
name="cf-smoke-$$"
failures=0

pass() { printf '  ok    %s\n' "$*"; }
fail() { printf '  FAIL  %s\n' "$*"; failures=$((failures + 1)); }
tools_out="$(mktemp)"
cleanup() { docker rm -f "${name}" >/dev/null 2>&1 || true; rm -f "${tools_out}"; }
trap cleanup EXIT

docker image inspect "${image}" >/dev/null 2>&1 || { echo "smoke.sh: image ${image} not found; run build.sh" >&2; exit 1; }

echo "Image ${image}"
label() { docker image inspect "${image}" --format "{{ index .Config.Labels \"$1\" }}"; }
version="$(label codefactory.agent_server_version)"
commit="$(label codefactory.beats_commit)"
[[ -n "${version}" && "${version}" != "<no value>" ]] && pass "label agent_server_version=${version}" || fail "label codefactory.agent_server_version missing"
[[ "${commit}" =~ ^[0-9a-f]{40}$ ]] && pass "label beats_commit=${commit:0:8}" || fail "label codefactory.beats_commit missing or not a commit"

user="$(docker image inspect "${image}" --format '{{.Config.User}}')"
[[ "${user}" == "openhands" ]] && pass "runs as user openhands" || fail "image user is '${user}', expected openhands"

echo "Tools (no network)"
# shellcheck disable=SC2016
docker run --rm --network none --entrypoint bash "${image}" -c '
    for tool in python3 node npm pnpm yarn git rg jq curl make gcc g++ unzip tar tini; do
        flag=--version; [ "$tool" = unzip ] && flag=-v; if out="$("$tool" $flag 2>&1 | head -n 1)"; then printf "  ok    %-7s %s\n" "$tool" "$out"; else printf "  FAIL  %s missing\n" "$tool"; fi
    done
    for tool in cf-preview cf-live cf-attack; do command -v "$tool" >/dev/null && echo "  ok    $tool" || echo "  FAIL  $tool missing"; done
    for kv in user.name="Code Factory" user.email=codefactory@localhost init.defaultbranch=main safe.directory=/workspace/project; do
        key="${kv%%=*}"; want="${kv#*=}"
        if git config --system --get-all "$key" | grep -qxF "$want"; then printf "  ok    git %s=%s\n" "$key" "$want"; else printf "  FAIL  git %s is not %s\n" "$key" "$want"; fi
    done
    test -d /workspace/project && test -w /workspace/project && echo "  ok    /workspace/project is writable" || echo "  FAIL  /workspace/project not writable"
' > "${tools_out}" || true
cat "${tools_out}"
grep -q FAIL "${tools_out}" && failures=$((failures + 1))

echo "Agent-server under sandbox hardening"
SESSION_API_KEY="$(head -c 32 /dev/urandom | base64 | tr -d '/+=' | head -c 43)"
export SESSION_API_KEY
start=$(date +%s)
docker run -d --name "${name}" \
    --env SESSION_API_KEY \
    --cap-drop ALL --security-opt no-new-privileges \
    --cpus 2 --memory 4096m --memory-swap 4096m --pids-limit 1024 --ulimit nofile=65536:65536 \
    --label codefactory.managed=true --label codefactory.owner=smoke \
    --publish 127.0.0.1::8000 \
    "${image}" >/dev/null

host_port="$(docker port "${name}" 8000/tcp | head -n 1)"
[[ "${host_port}" == 127.0.0.1:* ]] && pass "port 8000 published on ${host_port}" || fail "port not bound to 127.0.0.1: ${host_port}"

ready=""
for _ in $(seq 1 120); do
    if [[ "$(curl -s -o /dev/null -w '%{http_code}' "http://${host_port}/ready" || true)" == "200" ]]; then ready=1; break; fi
    if [[ "$(docker inspect -f '{{.State.Running}}' "${name}" 2>/dev/null)" != "true" ]]; then break; fi
    sleep 1
done
elapsed=$(( $(date +%s) - start ))
if [[ -n "${ready}" ]]; then
    pass "/ready after ${elapsed}s with all capabilities dropped"
else
    fail "/ready not reached after ${elapsed}s; last log lines:"
    docker logs --tail 30 "${name}" 2>&1 | sed 's/^/        /'
fi

if [[ -n "${ready}" ]]; then
    # /server_info is public in the agent-server; the /api routes need the session key.
    info="$(curl -s "http://${host_port}/server_info")"
    [[ "${info}" == *uptime* ]] && pass "/server_info answers" || fail "/server_info: ${info:0:200}"
    code="$(curl -s -o /dev/null -w '%{http_code}' "http://${host_port}/api/conversations/count")"
    [[ "${code}" == "401" || "${code}" == "403" ]] && pass "/api refuses requests without the session key (${code})" || fail "/api without key returned ${code}"
    code="$(curl -s -o /dev/null -w '%{http_code}' -H "X-Session-API-Key: ${SESSION_API_KEY}" "http://${host_port}/api/conversations/count")"
    [[ "${code}" == "200" ]] && pass "/api accepts the session key" || fail "/api with the session key returned ${code}"
    whoami="$(docker exec "${name}" id -un)"
    [[ "${whoami}" == "openhands" ]] && pass "processes run as ${whoami}" || fail "processes run as ${whoami}"
    docker exec "${name}" sudo -n true >/dev/null 2>&1 && fail "sudo works inside the sandbox" || pass "sudo is blocked (no-new-privileges)"
    docker stats --no-stream --format '  info  idle usage: cpu {{.CPUPerc}}, memory {{.MemUsage}}, pids {{.PIDs}}' "${name}"
fi

echo
if [[ "${failures}" -eq 0 ]]; then echo "smoke: all checks passed"; else echo "smoke: ${failures} check(s) failed"; exit 1; fi
