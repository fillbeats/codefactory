#!/usr/bin/env bash
# Build the egress proxy image used by sandboxes in allowlist network mode (CF_SANDBOX_NETWORK=allowlist).
set -euo pipefail
cd "$(dirname "$0")"
docker build -t "${CF_EGRESS_IMAGE:-codefactory-egress-proxy:local}" .
