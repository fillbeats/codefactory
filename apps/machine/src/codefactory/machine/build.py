"""Which build of each Code Factory package a wheel or an installation holds (D-103).

The version numbers do not change with every deployment, so the code itself is compared: a hash of each package's
``.py`` and ``.json`` files, taken from the wheels a server serves (``deploy/build_machine_dist.sh`` runs this file,
which is why it needs only the standard library) and from what is installed here.
"""

from __future__ import annotations

import hashlib
import re
import sys
import zipfile
from collections.abc import Iterable, Mapping
from importlib.metadata import distributions
from pathlib import Path

PREFIX = "codefactory-"
_LINE = re.compile(r"\A(codefactory-[a-z0-9-]{1,60}) ([0-9a-f]{64})\Z")


def _digest(files: Iterable[tuple[str, bytes]]) -> str:
    total = hashlib.sha256()
    for name, data in sorted(files):
        total.update(f"{name}\0{hashlib.sha256(data).hexdigest()}\n".encode())
    return total.hexdigest()


def _ours(path: str) -> bool:
    return path.startswith("codefactory/") and path.endswith((".py", ".json"))  # .json: the bridge's lock file


def of_wheels(folder: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for wheel in sorted(folder.glob("codefactory_*.whl")):
        with zipfile.ZipFile(wheel) as archive:
            files = [(name, archive.read(name)) for name in archive.namelist() if _ours(name)]
        found[wheel.name.split("-")[0].replace("_", "-")] = _digest(files)
    return found


def of_installed() -> dict[str, str]:
    """Empty for a checkout of the source (an editable install lists none of its files): nothing to compare."""
    found: dict[str, str] = {}
    for dist in distributions():
        name = str(dist.metadata["Name"] or "").lower().replace("_", "-")
        if not name.startswith(PREFIX):
            continue
        files: list[tuple[str, bytes]] = []
        for entry in dist.files or []:
            if _ours(entry.as_posix()):
                try:
                    files.append((entry.as_posix(), Path(str(entry.locate())).read_bytes()))
                except OSError:
                    continue
        if files:
            found[name] = _digest(files)
    return found


def lines(builds: Mapping[str, str]) -> str:
    return "".join(f"{name} {digest}\n" for name, digest in sorted(builds.items()))


def parse(text: str) -> dict[str, str]:
    """What a server sent; lines that are not ``package hash`` are left out."""
    matches = (_LINE.match(line) for line in text.splitlines())
    return {match[1]: match[2] for match in matches if match}


def differs(installed: Mapping[str, str], served: Mapping[str, str]) -> bool:
    """Whether the server serves other code for a package installed here. Unknown on either side: no."""
    return bool(served) and any(served.get(name) != digest for name, digest in installed.items())


if __name__ == "__main__":
    sys.stdout.write(lines(of_wheels(Path(sys.argv[1]))))
