"""What a GitHub release of the ``codefactory`` command has (D-84): the packages in one archive, its checksum, and the
script that installs them.

    uv run python deploy/build_release.py                # builds dist/release from this checkout
    uv run python deploy/build_release.py --no-build     # from the packages already in dist/machine
    uv run python deploy/build_release.py --script-only  # only writes install.sh again, after a change of installer.py

``.github/workflows/release.yml`` runs it for every tag and tries the result on Linux and macOS before it publishes.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

from codefactory.worker.machines.installer import ARCHIVE, CONSTRAINTS, OURS, PackageIndex, normalize, release_script

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "https://github.com/fillbeats/codefactory"
SCRIPT = ROOT / "install.sh"


def missing(folder: Path) -> list[str]:
    """Packages of ours that another one needs and that are not there: uv would look for them on PyPI, where anyone can
    have a package of that name."""
    there = set(PackageIndex(folder).projects())
    needed: set[str] = set()
    for wheel in folder.glob("*.whl"):
        with zipfile.ZipFile(wheel) as archive:
            name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
            text = archive.read(name).decode()
        for line in text.split("\n\n", 1)[0].splitlines():
            if found := re.match(r"Requires-Dist: ([A-Za-z0-9._-]+)", line):
                needed.add(normalize(found[1]))
    return sorted(name for name in needed if name.startswith(OURS) and name not in there)


def build(packages: Path, out: Path) -> Path:
    if lacking := missing(packages):
        sys.exit(f"build_release: not in {packages}: {', '.join(lacking)}")
    shutil.rmtree(out, ignore_errors=True)
    root = out / "packages"
    (root / "files").mkdir(parents=True)
    index = PackageIndex(packages)
    for project in index.projects():
        page = index.project_page(project)
        assert page is not None  # noqa: S101 - it was just listed
        (root / "simple" / project).mkdir(parents=True)
        (root / "simple" / project / "index.html").write_text(page)
    for wheel in packages.glob("*.whl"):
        shutil.copy(wheel, root / "files")
    for file in (packages / CONSTRAINTS, ROOT / "LICENSE.md", ROOT / "NOTICE"):
        shutil.copy(file, root)

    def plain(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mode = 0o755 if info.isdir() else 0o644
        return info

    archive = out / ARCHIVE
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(root, "packages", filter=plain)
    shutil.rmtree(root)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_name(f"{ARCHIVE}.sha256").write_text(f"{digest}  {ARCHIVE}\n")
    shutil.copy(SCRIPT, out)
    return archive


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-build", action="store_true")
    parser.add_argument("--script-only", action="store_true")
    parser.add_argument("--packages", type=Path, default=ROOT / "dist/machine")
    parser.add_argument("--out", type=Path, default=ROOT / "dist/release")
    args = parser.parse_args()
    SCRIPT.write_text(release_script(REPOSITORY))
    SCRIPT.chmod(0o755)
    if args.script_only:
        return
    if not args.no_build:
        subprocess.run([ROOT / "deploy/build_machine_dist.sh", args.packages], check=True)  # noqa: S603
    archive = build(args.packages, args.out)
    print(f"{archive} ({archive.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
