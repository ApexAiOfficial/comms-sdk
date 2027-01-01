#!/usr/bin/env python3
"""Build the package and check what a user gets: run it before a release.

It builds the source distribution and the wheel, runs the source distribution's own tests from its
unpacked folder, and installs the wheel in a new virtual environment, where it must import and its
command must run.

    python tools/check_package.py              # builds into a temporary directory
    python tools/check_package.py --keep dist  # keeps both files there
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import venv
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMPORT = (
    "import apexai_comms as a; "
    "print(a.__version__, a.CONTRACT_VERSION, len(a.models.__all__), a.__file__)"
)


def _run(*command: str | Path, cwd: Path) -> str:
    done = subprocess.run(  # noqa: S603 - this interpreter and files this script made
        [str(part) for part in command], cwd=cwd, capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise SystemExit(f"failed: {command[1:]}\n{done.stdout[-3000:]}{done.stderr[-3000:]}")
    return done.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", type=Path, help="copy the built files to this directory")
    args = parser.parse_args(argv)
    version = re.search(r'"(.+)"', (ROOT / "src/apexai_comms/_version.py").read_text())
    if version is None:
        raise SystemExit("_version.py names no version")
    name = f"apexai_comms-{version[1]}"
    with tempfile.TemporaryDirectory(prefix="apexai-comms-package-") as scratch:
        work = Path(scratch)
        # The wheel is built from the source distribution, as an installer would.
        _run(sys.executable, "-m", "build", "--no-isolation", "--outdir", work, ROOT, cwd=work)
        sdist, wheel = work / f"{name}.tar.gz", work / f"{name}-py3-none-any.whl"
        inside = zipfile.ZipFile(wheel).namelist()
        strays = [n for n in inside if not n.startswith(("apexai_comms/", f"{name}.dist-info/"))]
        if strays or "apexai_comms/py.typed" not in inside:
            raise SystemExit(f"the wheel holds {strays}, or has no type marker")
        print(f"built {sdist.name} and {wheel.name} ({len(inside)} files)")
        with tarfile.open(sdist) as archive:
            archive.extractall(work, filter="data")
        tests = _run(sys.executable, "-B", "-m", "pytest", "-q", cwd=work / name)
        print(f"the source distribution's own tests: {tests.splitlines()[-1]}")
        venv.create(work / "clean", with_pip=True)
        scripts = work / "clean" / ("Scripts" if sys.platform == "win32" else "bin")
        _run(scripts / "python", "-m", "pip", "install", "--quiet", wheel, cwd=work)
        print(f"installed: {_run(scripts / 'python', '-c', IMPORT, cwd=work)}")
        print(f"command: {_run(scripts / 'apexai-comms', '--version', cwd=work)}")
        if args.keep:
            args.keep.mkdir(parents=True, exist_ok=True)
            for built in (sdist, wheel):
                shutil.copy2(built, args.keep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
