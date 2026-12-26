"""The deploy (deploy/vars/coulomb.yml) sets every server and web option coulomb-serve's config
takes (coulomb.serve.CONFIG), each with a default (deploy/group_vars/all/defaults.yml): a new
option is a new Ansible setting too."""

import re
from pathlib import Path

from coulomb.serve import CONFIG

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
# (left to coulomb_config_extra: tenants and a separate signing key are other set-ups than the
# deploy's; Pyodide's CDN and an older version to open archives with are rarely changed)
ELSEWHERE = {("", "signing"), ("", "tenants"), ("web", "pyodide"), ("web", "archive_opener")}


def test_every_server_and_web_option_is_an_ansible_setting():
    mapping = (DEPLOY / "vars" / "coulomb.yml").read_text()
    defaults = (DEPLOY / "group_vars" / "all" / "defaults.yml").read_text()
    missing, undefaulted = [], []
    for section in ("", "host", "web"):
        for key in CONFIG[section]:
            if (section, key) in ELSEWHERE:
                continue
            line = re.search(rf"^\s+{re.escape(key)}: (.*)$", mapping, re.MULTILINE)
            if line is None:
                missing.append(f"{section or '(top)'}.{key}")
                continue
            for var in re.findall(r"\b(coulomb_[a-z0-9_]+)", line[1]):
                if (not re.search(rf"^{var}:", defaults, re.MULTILINE) and var not in ("coulomb_state", "coulomb_root")
                        and not re.search(rf"^{var}:", mapping, re.MULTILINE)):  # (worked out there, from settings)
                    undefaulted.append(var)
    assert not missing, f"not set in deploy/vars/coulomb.yml: {missing}"
    assert not undefaulted, f"no default in deploy/group_vars/all/defaults.yml: {undefaulted}"
