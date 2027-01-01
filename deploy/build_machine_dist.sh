#!/bin/sh
# Builds what `curl <gateway>/install.sh | sh` installs (D-44): the wheels of the `codefactory` command and of the
# Code Factory packages it uses, the pinned beats build of openhands-* (D-3), and constraints.txt (every other
# dependency at the version uv.lock has, so a machine gets exactly what was tested). The machine gateway serves the
# folder at /dist/ (CF_MACHINE_DIST_DIR).
#
#   deploy/build_machine_dist.sh [out-dir]        (default: dist/machine)
#
# If github.com/fillbeats/beats is private, export GITHUB_TOKEN (read-only) first; it reaches git only through
# GIT_CONFIG_* variables of this process.
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/dist/machine}"
BEATS_URL="https://github.com/fillbeats/beats"
BEATS_REV="$(sed -n 's/.*rev = "\([0-9a-f]\{40\}\)".*/\1/p' "$ROOT/packages/agent/pyproject.toml" | head -n 1)"
[ -n "$BEATS_REV" ] || { echo "build_machine_dist: no pinned beats commit in packages/agent/pyproject.toml" >&2; exit 1; }

if [ -n "${GITHUB_TOKEN:-}" ]; then
  GIT_CONFIG_COUNT=1
  GIT_CONFIG_KEY_0="http.https://github.com/.extraheader"
  GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "$GITHUB_TOKEN" | base64 | tr -d '\n')"
  export GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0
fi

rm -rf "$OUT"
mkdir -p "$OUT"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "Code Factory packages..."
for package in contracts core sandbox repo agent runner modelproxy acpmodel store; do
  uv build --quiet --wheel --package "codefactory-$package" --out-dir "$OUT" --directory "$ROOT"
done
uv build --quiet --wheel --package codefactory-machine --out-dir "$OUT" --directory "$ROOT"

echo "openhands-* at beats $BEATS_REV..."
git init -q "$WORK/beats"
git -C "$WORK/beats" fetch -q --depth 1 "$BEATS_URL" "$BEATS_REV"
git -C "$WORK/beats" checkout -q FETCH_HEAD
for sub in openhands-sdk openhands-tools openhands-workspace openhands-agent-server; do
  uv build --quiet --wheel --out-dir "$OUT" "$WORK/beats/$sub"
done

echo "constraints.txt..."
uv export --quiet --directory "$ROOT" --frozen --package codefactory-machine --no-dev --no-hashes \
  --no-emit-workspace --no-header --no-annotate \
  | grep -v '^openhands-' | grep -v ' @ ' | grep -v '^-e ' > "$OUT/constraints.txt"

# What `codefactory up` compares its own files with, to say that there is an update (D-103).
python3 "$ROOT/apps/machine/src/codefactory/machine/build.py" "$OUT" > "$OUT/build.txt"

rm -f "$OUT/.gitignore"
ls -1 "$OUT"
