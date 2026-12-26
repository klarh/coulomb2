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
    setup = (DEPLOY / "setup.yml").read_text()
    assert 'csp: "{{ coulomb_site_csp }}"' in setup  # (the Cloudflare rule's value: test_deploy_cloudflare)


def test_backups_upload_with_a_write_only_key():
    script = (DEPLOY / "roles" / "backup" / "templates" / "coulomb-backup.j2").read_text()
    uploads = [line for line in script.splitlines() if line.startswith("rclone ")]
    assert uploads and all("--no-check-dest" in line for line in uploads)  # (no read before the write)
    readme = (DEPLOY / "README.md").read_text()
    assert '"Write Only"' in readme and "### The backup bucket in B2" in readme
