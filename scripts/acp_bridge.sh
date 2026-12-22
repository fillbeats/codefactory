#!/usr/bin/env bash
# Start the ACP model bridge for the claude-acp profile (packages/acpmodel). Reads CF_ACP_BRIDGE_KEY from .env.
#   scripts/acp_bridge.sh [--port 8791] [--transcripts DIR]
# CF_ACP_AGENT overrides the ACP agent command (default: npx @agentclientprotocol/claude-agent-acp, pinned).
# OpenCode instead (profile opencode-acp, free models): CF_ACP_AGENT="opencode acp" scripts/acp_bridge.sh --port 8792
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ -z "${CF_ACP_BRIDGE_KEY:-}" ]]; then
  CF_ACP_BRIDGE_KEY=$(grep -E '^CF_ACP_BRIDGE_KEY=' .env | cut -d= -f2-)
  export CF_ACP_BRIDGE_KEY
fi
exec uv run python -m codefactory.acpmodel "$@"
