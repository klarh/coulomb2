"""The one command the packaged builds run (see scripts/build.py):

    coulomb serve ...    the server (coulomb-serve)
    coulomb mb ...       the microblog (mb)
    coulomb ...          the core commands
"""

from __future__ import annotations

import sys


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["serve"]:
        from .serve import main as run
    elif argv[:1] == ["mb"]:
        from microblog.cli import main as run
    else:
        from .cli import main as run
        return run(argv)
    return run(argv[1:])


if __name__ == "__main__":
    sys.exit(main())
