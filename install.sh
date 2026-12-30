#!/bin/sh
# Code Factory: installs the `codefactory` command for this user (no root needed).
# Then run `codefactory login` to connect this computer to your Code Factory account.
set -eu

# Another release: CODEFACTORY_RELEASE=v0.2.0
REPOSITORY=https://github.com/fillbeats/codefactory
if [ -n "${CODEFACTORY_RELEASE:-}" ]; then
  FROM="$REPOSITORY/releases/download/$CODEFACTORY_RELEASE"
else
  FROM="$REPOSITORY/releases/latest/download"
fi
FROM="${CODEFACTORY_RELEASE_URL:-$FROM}"
# uv remembers where a tool came from, so the packages stay (about 3 MB).
KEEP="${XDG_DATA_HOME:-$HOME/.local/share}/codefactory"
# As an address: a space in it would end it, and uv would look for our packages elsewhere.
INDEX="file://$(printf '%s' "$KEEP" | sed 's/%/%25/g; s/ /%20/g; s/#/%23/g; s/?/%3F/g')/packages/simple/"
CONSTRAINTS="$KEEP/packages/constraints.txt"

say() { printf '%s\n' "$*"; }
need() { command -v "$1" >/dev/null 2>&1; }

main() {
  case "$(uname -s 2>/dev/null || true)" in
    MINGW*|MSYS*|CYGWIN*|Windows*)
      say "codefactory: it runs on macOS and Linux. On Windows, run this inside WSL: https://aka.ms/wsl" >&2
      exit 1 ;;
  esac
  if [ -e "${CODEFACTORY_ROOT:-}/etc/alpine-release" ]; then
    say "codefactory: it does not run on Alpine Linux, which some packages it needs have no build for." >&2
    say "Use another Linux (Debian, Ubuntu, Fedora...), or its Docker image." >&2
    exit 1
  fi
  if ! need curl; then
    say "codefactory: curl is needed to install." >&2
    exit 1
  fi

  # The places where uv's installer puts it: a shell that was open before does not know them.
  USERS_PATH="$PATH"
  PATH="$PATH:$HOME/.local/bin:$HOME/.cargo/bin"
  PATH="$PATH${XDG_BIN_HOME:+:$XDG_BIN_HOME}${XDG_DATA_HOME:+:$XDG_DATA_HOME/../bin}"
  PATH="$PATH${UV_INSTALL_DIR:+:$UV_INSTALL_DIR:$UV_INSTALL_DIR/bin}"
  export PATH
  if ! need uv; then
    say "Installing uv (https://docs.astral.sh/uv/), which installs and updates codefactory..."
    curl -LsSf https://astral.sh/uv/install.sh | sh || true
    if ! need uv; then
      say "codefactory: uv could not be installed. Install it yourself and run this again:" >&2
      say "  https://docs.astral.sh/uv/getting-started/installation/" >&2
      exit 1
    fi
  fi

  case "$(uv tool install --help 2>/dev/null)" in
    *--constraints*) ;;
    *)
      say "codefactory: $(uv --version 2>/dev/null || echo 'your uv') is too old. Update it and run this again:" >&2
      say "  uv self update        # or the way you installed it (brew upgrade uv, pip install -U uv)" >&2
      exit 1 ;;
  esac

  if need sha256sum; then SUM="sha256sum"; else SUM="shasum -a 256"; fi
  say "Downloading $FROM/codefactory-machine.tar.gz ..."
  mkdir -p "$KEEP"
  rm -rf "$KEEP/new"
  mkdir "$KEEP/new"
  if ! curl -fsSL --retry 3 "$FROM/codefactory-machine.tar.gz" -o "$KEEP/new/codefactory-machine.tar.gz" ||
    ! curl -fsSL --retry 3 "$FROM/codefactory-machine.tar.gz.sha256" -o "$KEEP/new/codefactory-machine.tar.gz.sha256"
  then
    rm -rf "$KEEP/new"
    say "codefactory: the download did not work (see above). Run this again later." >&2
    exit 1
  fi
  if ! (cd "$KEEP/new" && $SUM -c "codefactory-machine.tar.gz.sha256" >/dev/null 2>&1 && tar -xzf "codefactory-machine.tar.gz"); then
    rm -rf "$KEEP/new"
    say "codefactory: what was downloaded is damaged or not complete. Run this again." >&2
    exit 1
  fi
  rm -rf "$KEEP/packages"
  mv "$KEEP/new/packages" "$KEEP/packages"
  rm -rf "$KEEP/new"
  say "Licence: PolyForm Noncommercial 1.0.0, no commercial use without permission ($KEEP/packages/LICENSE.md)."

  case "$(uv tool list 2>/dev/null)" in
    "codefactory-machine "*|*"
codefactory-machine "*)
      HOW="--upgrade"
      for folder in "$KEEP"/packages/simple/*/; do
        HOW="$HOW --reinstall-package $(basename "$folder")"
      done ;;
    *) HOW=--force ;;
  esac

  say "Installing codefactory from $FROM ..."
  # shellcheck disable=SC2086 # several words, all of them written here
  if ! uv tool install $HOW --python 3.12 \
    --index "codefactory=$INDEX" --index-strategy first-index \
    --constraints "$CONSTRAINTS" \
    codefactory-machine
  then
    if [ "$HOW" = --force ]; then
      say "codefactory: it could not be installed (see above). Run this again later." >&2
    else
      say "codefactory: the update did not work (see above). The version you had is still there." >&2
    fi
    exit 1
  fi

  BIN="$(uv tool dir --bin 2>/dev/null || printf '%s' "$HOME/.local/bin")"
  say ""
  say "Installed: $BIN/codefactory"
  case ":$USERS_PATH:" in
    *":$BIN:"*) ;;
    *)
      say "Add it to your PATH:  export PATH=\"$BIN:\$PATH\""
      say "and for new terminals:  \"$(command -v uv)\" tool update-shell" ;;
  esac
  say ""
  say "Next:"
  say "  codefactory login     # connect this computer to your account"
  say "  codefactory up        # run your Code Factory tasks here"
}

main "$@"
