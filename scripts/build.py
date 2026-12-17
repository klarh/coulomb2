#!/usr/bin/env python3
"""Build what coulomb is distributed as, into dist/:

    scripts/build.py wheel    for `uv tool install` / `uvx` / pip (pure Python: runs anywhere)
    scripts/build.py wheel-fast  the same with the hot modules compiled by mypyc, for this
                              OS, CPU and Python version (a C compiler is needed)
    scripts/build.py pyz      one small file; needs Python 3.12+ on the machine
    scripts/build.py nuitka   one compiled executable for this OS and CPU
    scripts/build.py          all three
    scripts/build.py nuitka-portable   the executable, built in a podman container against
                              an old C library (glibc 2.28: RHEL 8, Debian 11, Ubuntu 20.04 on)
    scripts/build.py web [BASE]   the web app with no server, into dist/web/: put the folder
                              on a static host at BASE (default "/", e.g. "/coulomb/")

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
PACKAGES = ("coulomb", "microblog", "chat", "nearby", "gallery", "coulomb_app")


def run(*cmd, **env):
    subprocess.run(cmd, cwd=ROOT, check=True, env={**os.environ, **env})


def wheel():
    run("uv", "build", "--out-dir", str(DIST))


def wheel_fast():
    try:
        run("uv", "build", "--wheel", "--out-dir", str(DIST), HATCH_BUILD_HOOK_ENABLE_MYPYC="true")
    finally:  # (the hook leaves the compiled modules beside the sources, where they'd shadow them)
        for p in ROOT.glob("coulomb/*.so"):
            p.unlink()
        for p in ROOT.glob("coulomb/*.pyd"):
            p.unlink()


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
    run("uv", "run", "--no-project", "--python", "3.13", "--with", "nuitka[onefile]", "--with", "pynacl",
        "--with", "cryptography", *(["--with", "patchelf"] if sys.platform == "linux" else []),
        "python", "-m", "nuitka", "--onefile", "--assume-yes-for-downloads",
        *(f"--include-package={p}" for p in ("coulomb", "microblog", "chat", "nearby", "gallery")),
        "--include-module=coulomb_app.hosted", "--include-package-data=coulomb_app",
        f"--output-dir={WORK / 'nuitka'}", f"--output-filename={name}", str(entry), PYTHONPATH=str(ROOT))
    DIST.mkdir(exist_ok=True)
    shutil.copy2(WORK / "nuitka" / name, DIST / name)


BASE_IMAGE, BUILD_IMAGE = "docker.io/library/almalinux:8", "localhost/coulomb-builder"
CONTAINERFILE = f"""FROM {BASE_IMAGE}
RUN dnf install -y -q gcc gcc-c++ make && dnf clean all
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
"""


def nuitka_portable():
    """Only the sources go into the container (not keys or environments); uv's
    downloads are kept in a volume between builds."""
    subprocess.run(["podman", "build", "-q", "-t", BUILD_IMAGE, "-f", "-"], input=CONTAINERFILE, text=True,
                   check=True)
    DIST.mkdir(exist_ok=True)
    sources = " ".join((*PACKAGES, "scripts", "pyproject.toml", "README.md"))
    run("podman", "run", "--rm", "-v", f"{ROOT}:/src:ro", "-v", f"{DIST}:/out", "-v", "coulomb-uv:/root/.cache",
        "--security-opt", "label=disable", BUILD_IMAGE, "sh", "-ec",
        f"mkdir /work && cd /src && cp -r {sources} /work && cd /work && "
        "uv run --no-project --python 3.13 scripts/build.py nuitka && "
        'cp dist/coulomb "/out/coulomb-linux-$(uname -m)"')


if __name__ == "__main__":
    targets = {"wheel": wheel, "pyz": pyz, "nuitka": nuitka}
    chosen = sys.argv[1:] or list(targets)
    targets["nuitka-portable"] = nuitka_portable
    targets["wheel-fast"] = wheel_fast
    if chosen[:1] == ["web"]:
        sys.path.insert(0, str(ROOT))
        from coulomb_app.static_build import build

        print(build(DIST / "web", *chosen[1:2]))
        sys.exit()
    for t in chosen:
        targets[t]()
