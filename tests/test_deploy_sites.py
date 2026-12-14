"""The deploy's front for sites in a bucket serves them as coulomb does (deploy/)."""

import re
from pathlib import Path

from coulomb.host import SITE_HEADERS

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"


def test_the_bucket_front_has_coulombs_sandbox():
    text = (DEPLOY / "vars" / "coulomb.yml").read_text()
    block = re.search(r"^coulomb_site_csp: >-\n((?:  .*\n?)+)", text, re.MULTILINE).group(1)
    assert " ".join(line.strip() for line in block.splitlines()) == SITE_HEADERS["Content-Security-Policy"]
    caddy = (DEPLOY / "roles" / "caddy" / "templates" / "Caddyfile.j2").read_text()
    assert "{{ coulomb_site_csp }}" in caddy and "X-Content-Type-Options nosniff" in caddy and "defer" in caddy
    readme = (DEPLOY / "README.md").read_text()
    assert SITE_HEADERS["Content-Security-Policy"] in readme  # (the Cloudflare rule's value)
