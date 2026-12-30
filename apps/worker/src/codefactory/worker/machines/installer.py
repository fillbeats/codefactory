"""``/install.sh`` and the package index it installs from (D-44).

The script installs the ``codefactory`` command for the current user with ``uv tool install`` (no root, its own
virtual environment, Python fetched by uv when the machine has none). Code Factory's own packages (``codefactory-*``,
and the pinned ``openhands-*`` the agent needs) come only from this gateway's index: it is named first, and with uv's
``first-index`` strategy those names are then never looked for on PyPI, so a look-alike package published there cannot
be installed instead. That is uv's default, but the user's own settings can change it, so the script asks for it. A
name of ours that is missing here (a release that is not complete) is answered with an empty page: "not found" would
send uv to PyPI. Everything else comes from PyPI at the versions in ``constraints.txt`` (uv.lock's).

Run again, the script updates. uv then changes nothing before it has downloaded and unpacked everything, so an update
that breaks off leaves the old command. (``--force``, for a computer that has none yet or a broken one, removes first.)
Our packages keep their version numbers from release to release: they are named to be installed again.

Everything is in a function that the last line calls: a download that breaks off in the middle runs nothing.
"""

from __future__ import annotations

import hashlib
import html
import re
import shlex
from collections.abc import Iterable
from pathlib import Path

PACKAGE = "codefactory-machine"
OURS = ("codefactory-", "openhands-")
CONSTRAINTS = "constraints.txt"
# One way to split a name (anyone can ask for any file name, and the time must not grow with its square).
_FILE = re.compile(r"\A(?P<name>[A-Za-z0-9_.]++)-[0-9][A-Za-z0-9_.+!-]*\.(?:whl|tar\.gz)\Z")
_PROJECT = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

_SCRIPT = """#!/bin/sh
# Code Factory: installs the `codefactory` command for this user (no root needed).
# Then run `codefactory login` to connect this computer to your Code Factory account.
set -eu

GATEWAY={gateway}

say() {{ printf '%s\\n' "$*"; }}
need() {{ command -v "$1" >/dev/null 2>&1; }}

main() {{
  if ! need curl; then
    say "codefactory: curl is needed to install." >&2
    exit 1
  fi

  if ! need uv; then
    say "Installing uv (https://docs.astral.sh/uv/), which installs and updates codefactory..."
    curl -LsSf https://astral.sh/uv/install.sh | sh || true
    # The places where its installer puts it.
    PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
    PATH="${{XDG_BIN_HOME:+$XDG_BIN_HOME:}}${{XDG_DATA_HOME:+$XDG_DATA_HOME/../bin:}}$PATH"
    PATH="${{UV_INSTALL_DIR:+$UV_INSTALL_DIR:$UV_INSTALL_DIR/bin:}}$PATH"
    export PATH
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

  case "$(uv tool list 2>/dev/null)" in
    "{package} "*|*"
{package} "*) HOW="--upgrade{again}" ;;
    *) HOW=--force ;;
  esac

  say "Installing codefactory from $GATEWAY ..."
  # shellcheck disable=SC2086 # several words, all of them written here
  if ! uv tool install $HOW --python 3.12 \\
    --index "codefactory=$GATEWAY/dist/simple/" --index-strategy first-index \\
    --constraints "$GATEWAY/dist/constraints.txt" \\
    {package}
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
  case ":$PATH:" in
    *":$BIN:"*) ;;
    *) say "Add it to your PATH:  export PATH=\\"$BIN:\\$PATH\\"" ;;
  esac
  say ""
  say "Next:"
  say "  codefactory login     # connect this computer to your account"
  say "  codefactory up        # run your Code Factory tasks here"
}}

main "$@"
"""


def install_script(public_url: str, packages: Iterable[str] = (PACKAGE,)) -> str:
    """The installer, with this gateway's address in it. ``packages``: the ones it serves itself."""
    again = "".join(f" --reinstall-package {name}" for name in packages if _PROJECT.fullmatch(name))
    return _SCRIPT.format(gateway=shlex.quote(public_url.rstrip("/")), package=PACKAGE, again=again)


def normalize(name: str) -> str:
    """PEP 503 project name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


class PackageIndex:
    """A PEP 503 "simple" index over the wheels in one folder (``deploy/build_machine_dist.sh`` fills it)."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._hashes: dict[tuple[str, float, int], str] = {}

    def _files(self) -> dict[str, list[Path]]:
        by_project: dict[str, list[Path]] = {}
        if not self._folder.is_dir():
            return by_project
        for path in sorted(self._folder.iterdir()):
            match = _FILE.match(path.name)
            if path.is_file() and not path.is_symlink() and match:
                by_project.setdefault(normalize(match["name"]), []).append(path)
        return by_project

    def projects(self) -> list[str]:
        return sorted(self._files())

    def projects_page(self) -> str:
        links = "\n".join(f'<a href="{html.escape(name)}/">{html.escape(name)}</a><br>' for name in self.projects())
        return f"<!DOCTYPE html>\n<html><body>\n{links}\n</body></html>\n"

    def project_page(self, project: str) -> str | None:
        if not _PROJECT.fullmatch(project):
            return None
        files = self._files().get(project, [])
        if not files and not project.startswith(OURS):
            return None
        links = "\n".join(
            f'<a href="../../files/{html.escape(p.name)}#sha256={self._sha256(p)}">{html.escape(p.name)}</a><br>'
            for p in files
        )
        return f"<!DOCTYPE html>\n<html><body>\n<h1>{html.escape(project)}</h1>\n{links}\n</body></html>\n"

    def constraints(self) -> Path | None:
        """``constraints.txt``: every other dependency at the version the release was tested with."""
        path = self._folder / CONSTRAINTS
        return path if path.is_file() and not path.is_symlink() else None

    def file(self, name: str) -> Path | None:
        """The file of that exact name in the folder, or None (no paths, no links out of the folder)."""
        if len(name) > 255 or not _FILE.match(name) or name.startswith("."):
            return None
        path = self._folder / name
        if not path.is_file() or path.is_symlink() or path.resolve().parent != self._folder.resolve():
            return None
        return path

    def _sha256(self, path: Path) -> str:
        info = path.stat()
        key = (path.name, info.st_mtime, info.st_size)
        digest = self._hashes.get(key)
        if digest is None:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self._hashes[key] = digest
        return digest
