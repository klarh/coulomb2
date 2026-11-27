"""The command lines end to end: two devices of one identity, set up and
published with `coulomb` / `mb` only (file:// locations)."""

from coulomb import cli as ccli
from microblog import cli as mcli


def run(main, capsys, *argv):
    main(list(argv))
    return capsys.readouterr()


def test_two_devices_publish_with_the_cli(tmp_path, capsys):
    site = tmp_path / "site"
    loc = f"file://{site}/"
    lap, phone = str(tmp_path / "lap"), str(tmp_path / "phone")
    iid = run(mcli.main, capsys, "-C", lap, "init", "--name", "Alice", "--location", loc).out.strip()
    run(mcli.main, capsys, "-C", lap, "post", "first #hello")
    assert "wrote" in run(mcli.main, capsys, "-C", lap, "publish", str(site)).out
    assert "first" in (site / "index.html").read_text()

    req = run(ccli.main, capsys, "-C", phone, "join", iid, loc, "--label", "phone").out.split()[-1]
    out = run(ccli.main, capsys, "-C", lap, "device-grant", req, "--admin")
    cert = out.out.split()[-1]
    run(mcli.main, capsys, "-C", lap, "publish", str(site))
    run(ccli.main, capsys, "-C", phone, "refresh")
    run(ccli.main, capsys, "-C", phone, "admin-install", cert)
    run(ccli.main, capsys, "-C", phone, "bootstrap")
    who = run(ccli.main, capsys, "-C", phone, "whoami").out
    assert "(admin)" in who and "(publisher)" in who

    run(mcli.main, capsys, "-C", phone, "post", "from the phone #hello")
    assert "wrote" in run(mcli.main, capsys, "-C", phone, "publish", str(site)).out
    assert "from the phone" in (site / "index.html").read_text()
    assert "from the phone" in (site / "tag" / "hello.html").read_text()

    # the laptop posts again without having seen the phone's round: it merges
    run(mcli.main, capsys, "-C", lap, "post", "laptop again")
    run(mcli.main, capsys, "-C", lap, "publish", str(site))
    home = (site / "index.html").read_text()
    site_text = home + "".join(p.read_text() for p in (site / "page").glob("*.html"))
    assert "laptop again" in home, home
    assert "from the phone" in site_text and "first" in site_text
