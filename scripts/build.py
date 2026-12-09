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
    scripts/build.py android  the Android app (a debug APK), built by Briefcase in a podman
                              container that holds the JDK and the Android SDK
    scripts/build.py android-release [aab|apk]   the same, a release build signed with your
                              key (default aab, for Google Play; apk to install directly):
                                COULOMB_ANDROID_KEYSTORE   the keystore file (.jks or .keystore)
                                COULOMB_ANDROID_KEY_ALIAS  the key in it (default "upload")
                                COULOMB_ANDROID_KEYSTORE_PASS  its password (else you're asked)
                              Only the keystore file goes into the container, read-only; the
                              password is passed in the environment, never on a command line.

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
PACKAGES = ("coulomb", "microblog", "chat", "nearby", "coulomb_app")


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
        *(f"--include-package={p}" for p in ("coulomb", "microblog", "chat", "nearby")),
        "--include-module=coulomb_app.hosted", "--include-package-data=coulomb_app",
        "--nofollow-import-to=toga",  # (the GUI app is Briefcase's)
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


# --- Android: the JDK and SDK live only in the image (`podman rmi coulomb-android-builder`
# removes them); Gradle's, Briefcase's and uv's downloads, and the build itself, in the
# volume coulomb-android (`podman volume rm coulomb-android`). Versions are Briefcase's:
# change them together. (Chaquopy builds with the same Python: `python3.13` on PATH.)
BRIEFCASE = "0.4.8"
ANDROID_IMAGE = "localhost/coulomb-android-builder"
ANDROID_TOOLS = "15641748"  # (the SDK's command-line tools: the one Briefcase downloads)
ANDROID_TOOLS_SHA256 = "a66d5ef0238fc0162e9c1446602ce0dd41702d4dd7a94d2ce42d12b7f80baf7e"
BUILD_TOOLS = "36.0.0"  # (the Android Gradle plugin's)
ANDROID_PACKAGES = ("cmdline-tools;21.0", "platform-tools", "platforms;android-37.0", f"build-tools;{BUILD_TOOLS}",
                    "emulator")  # (Briefcase installs it before any build)
ANDROID_CONTAINERFILE = f"""FROM docker.io/library/eclipse-temurin:17-jdk-noble
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends git unzip curl ca-certificates \\
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV ANDROID_HOME=/opt/android-sdk UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_INSTALL_DIR=/opt/python \\
    UV_TOOL_DIR=/opt/uv-tools
RUN curl -fsSL -o /tmp/tools.zip \\
      https://dl.google.com/android/repository/commandlinetools-linux-{ANDROID_TOOLS}_latest.zip \\
    && echo "{ANDROID_TOOLS_SHA256}  /tmp/tools.zip" | sha256sum -c - \\
    && mkdir -p $ANDROID_HOME/cmdline-tools && unzip -q /tmp/tools.zip -d /tmp/tools && rm /tmp/tools.zip \\
    && yes | /tmp/tools/cmdline-tools/bin/sdkmanager --sdk_root=$ANDROID_HOME --licenses > /dev/null \\
    && /tmp/tools/cmdline-tools/bin/sdkmanager --sdk_root=$ANDROID_HOME {" ".join(f"'{p}'" for p in ANDROID_PACKAGES)} \\
       > /dev/null && rm -rf /tmp/tools
RUN UV_PYTHON_BIN_DIR=/usr/local/bin uv python install 3.13 && uv tool install --python 3.13 briefcase=={BRIEFCASE}
ENV BRIEFCASE_HOME=/cache/briefcase GRADLE_USER_HOME=/cache/gradle UV_CACHE_DIR=/cache/uv \\
    PIP_CACHE_DIR=/cache/pip
"""


ANDROID_OUT = "build/coulomb_app/android/gradle/app/build/outputs"


def _android_run(then: str, mounts=(), env=()):
    """Build the image, bring the app in the volume up to date with the sources
    (only they go into the container: not keys or environments), then `then`."""
    subprocess.run(["podman", "build", "-t", ANDROID_IMAGE, "-f", "-"], input=ANDROID_CONTAINERFILE, text=True,
                   check=True)
    DIST.mkdir(exist_ok=True)
    sources = " ".join((*PACKAGES, "tests", "pyproject.toml", "README.md"))
    run("podman", "run", "--rm", "-v", f"{ROOT}:/src:ro", "-v", f"{DIST}:/out", "-v", "coulomb-android:/cache",
        *mounts, *(a for name in env for a in ("-e", name)),  # (`-e NAME`: its value from our environment)
        "--security-opt", "label=disable", ANDROID_IMAGE, "sh", "-ec",
        "mkdir -p /cache/briefcase /cache/work && cd /cache/work && "
        f"rm -rf {sources} && (cd /src && cp -r {sources} /cache/work) && "
        "if [ -d build/coulomb_app/android ]; then u='--update --update-requirements'; else u=; fi && "
        "briefcase build android --no-input $u && " + then)


def android():
    """A debug APK into dist/ (the build is kept in the volume, so later ones are quicker)."""
    _android_run(f"cp {ANDROID_OUT}/apk/debug/app-debug.apk /out/coulomb-debug.apk")


def android_release(fmt: str = "aab"):
    """A release AAB (or APK) into dist/, signed with your key: Briefcase builds
    it unsigned; jarsigner signs an AAB, zipalign and apksigner an APK."""
    import getpass

    if fmt not in ("aab", "apk"):
        sys.exit("android-release: aab or apk")
    ks = os.environ.get("COULOMB_ANDROID_KEYSTORE")
    if not ks or not Path(ks).is_file():
        sys.exit("android-release: set COULOMB_ANDROID_KEYSTORE to your keystore file")
    alias = os.environ.get("COULOMB_ANDROID_KEY_ALIAS", "upload")
    if not os.environ.get("COULOMB_ANDROID_KEYSTORE_PASS"):
        os.environ["COULOMB_ANDROID_KEYSTORE_PASS"] = getpass.getpass(f"Password for {ks}: ")
    os.environ["COULOMB_ANDROID_KEY_ALIAS"] = alias
    out = f"/out/coulomb-release.{fmt}"
    made = f"dist/Coulomb-*.{fmt}"  # (Briefcase's, unsigned: one, as the folder is emptied first)
    if fmt == "aab":
        sign = (f"cp {made} {out} && "
                f"jarsigner -keystore /keys/release.keystore -storepass:env COULOMB_ANDROID_KEYSTORE_PASS {out} "
                '"$COULOMB_ANDROID_KEY_ALIAS" > /dev/null && jarsigner -verify ' + out + " > /dev/null")
    else:
        tools = f"$ANDROID_HOME/build-tools/{BUILD_TOOLS}"
        sign = (f"{tools}/zipalign -f -p 4 {made} {out} && "
                f"{tools}/apksigner sign --ks /keys/release.keystore --ks-pass env:COULOMB_ANDROID_KEYSTORE_PASS "
                f'--ks-key-alias "$COULOMB_ANDROID_KEY_ALIAS" {out} && {tools}/apksigner verify {out}')
    _android_run(f"rm -rf dist && briefcase package android -p {fmt} --no-input && {sign} && echo signed: {out}",
                 mounts=("-v", f"{Path(ks).resolve()}:/keys/release.keystore:ro"),
                 env=("COULOMB_ANDROID_KEYSTORE_PASS", "COULOMB_ANDROID_KEY_ALIAS"))


if __name__ == "__main__":
    targets = {"wheel": wheel, "pyz": pyz, "nuitka": nuitka}
    chosen = sys.argv[1:] or list(targets)
    targets["nuitka-portable"] = nuitka_portable
    targets["wheel-fast"] = wheel_fast
    targets["android"] = android
    if chosen[:1] == ["web"]:
        sys.path.insert(0, str(ROOT))
        from coulomb_app.static_build import build

        print(build(DIST / "web", *chosen[1:2]))
        sys.exit()
    if chosen[:1] == ["android-release"]:
        android_release(*chosen[1:2])
        sys.exit()
    for t in chosen:
        targets[t]()
