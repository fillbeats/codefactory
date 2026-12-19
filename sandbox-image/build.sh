#!/usr/bin/env bash
# Build the Code Factory sandbox image for the host platform.
#
# Reads BEATS_COMMIT and AGENT_SERVER_VERSION from VERSION (D-3) and tags the image twice:
#   codefactory-sandbox:<AGENT_SERVER_VERSION>-<first 8 characters of BEATS_COMMIT>
#   codefactory-sandbox:local                     (the default CF_SANDBOX_IMAGE)
#
# Usage: sandbox-image/build.sh [extra docker build arguments, e.g. --pull or --no-cache]
# Environment (all optional):
#   VERSION_FILE        path to the version file (default: VERSION next to this script)
#   IMAGE_REPO          image name without tag (default: codefactory-sandbox)
#   AGENT_SERVER_IMAGE  base image override, e.g. one built from our beats fork
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
version_file="${VERSION_FILE:-${here}/VERSION}"
image_repo="${IMAGE_REPO:-codefactory-sandbox}"

die() { echo "build.sh: $*" >&2; exit 1; }

[[ -f "${version_file}" ]] || die "version file not found: ${version_file}"

# Read KEY=VALUE lines without sourcing the file.
read_key() { sed -n "s/^$1=//p" "${version_file}" | tail -n 1 | tr -d '[:space:]'; }
beats_commit="$(read_key BEATS_COMMIT)"
agent_server_version="$(read_key AGENT_SERVER_VERSION)"

[[ "${beats_commit}" =~ ^[0-9a-f]{40}$ ]] || die "BEATS_COMMIT in ${version_file} must be a full 40-character commit"
[[ "${agent_server_version}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "AGENT_SERVER_VERSION in ${version_file} must look like 1.2.3"

command -v docker >/dev/null || die "docker is not installed"
docker info >/dev/null 2>&1 || die "Docker is not running or not reachable (start Docker Desktop or the daemon)"

version_tag="${image_repo}:${agent_server_version}-${beats_commit:0:8}"
local_tag="${image_repo}:local"

build_args=(
    --build-arg "AGENT_SERVER_VERSION=${agent_server_version}"
    --build-arg "BEATS_COMMIT=${beats_commit}"
)
if [[ -n "${AGENT_SERVER_IMAGE:-}" ]]; then
    build_args+=(--build-arg "AGENT_SERVER_IMAGE=${AGENT_SERVER_IMAGE}")
fi

echo "Building ${version_tag} (agent-server ${agent_server_version}, beats ${beats_commit:0:8})"
docker build "${build_args[@]}" --tag "${version_tag}" --tag "${local_tag}" "$@" "${here}"
echo "Built ${version_tag} and ${local_tag}"
