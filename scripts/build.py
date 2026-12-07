#!/usr/bin/env python3
"""Build what coulomb is distributed as, into dist/:

    scripts/build.py wheel    for `uv tool install` / `uvx` / pip
    scripts/build.py pyz      one small file; needs Python 3.12+ on the machine
    scripts/build.py nuitka   one compiled executable for this OS and CPU
    scripts/build.py          all three

Needs uv. Nuitka also needs a C compiler; it doesn't cross-compile.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST, WORK = ROOT / "dist", ROOT / "build"
PACKAGES = ("coulomb", "microblog", "chat", "coulomb_app")


def run(*cmd, **env):
    subprocess.run(cmd, cwd=ROOT, check=True, env={**os.environ, **env})


def wheel():
    run("uv", "build", "--out-dir", str(DIST))


def pyz():
    """Pure Python (native extensions can't load from an archive): signing is slower
    unless the machine's Python has PyNaCl or cryptography."""
    stage = WORK / "pyz"
    shutil.rmtree(stage, ignore_errors=True)
    for name in PACKAGES:
        shutil.copytree(ROOT / name, stage / name, ignore=shutil.ignore_patterns("__pycache__"))
    DIST.mkdir(exist_ok=True)
    zipapp.create_archive(stage, DIST / "coulomb.pyz", "/usr/bin/env python3", "coulomb.launch:main", compressed=True)


def nuitka():
    WORK.mkdir(exist_ok=True)
    entry = WORK / "coulomb_main.py"
    entry.write_text("import sys\n\nfrom coulomb.launch import main\n\nsys.exit(main())\n")
    name = "coulomb.exe" if os.name == "nt" else "coulomb"
    run("uv", "run", "--no-project", "--python", "3.13", "--with", "nuitka", "--with", "pynacl",
        "--with", "cryptography", *(["--with", "patchelf"] if sys.platform == "linux" else []),
        "python", "-m", "nuitka", "--onefile", "--assume-yes-for-downloads",
        *(f"--include-package={p}" for p in ("coulomb", "microblog", "chat")),
        "--include-module=coulomb_app.hosted", "--include-package-data=coulomb_app",
        "--nofollow-import-to=toga",  # (the GUI app is Briefcase's)
        f"--output-dir={WORK / 'nuitka'}", f"--output-filename={name}", str(entry), PYTHONPATH=str(ROOT))
    DIST.mkdir(exist_ok=True)
    shutil.copy2(WORK / "nuitka" / name, DIST / name)


if __name__ == "__main__":
    targets = {"wheel": wheel, "pyz": pyz, "nuitka": nuitka}
    for t in sys.argv[1:] or targets:
        targets[t]()
