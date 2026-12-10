"""coulomb-app, the command line over the app's API (design C.L.9): every
method is tagged with what it needs; a call is refused unless that's
allowed, and secrets by default; arguments and results are text and JSON;
a passphrase only ever comes from a private file."""

import json

import pytest

from coulomb_app import cli, secrets
from coulomb_app.api import NEEDS
from coulomb_app.controller import CLIENT_METHODS, PROFILE_METHODS, Client
from coulomb_app.profile import Profile

LOC = "https://alice.example/"


def run(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_every_method_says_what_it_needs():
    for name in CLIENT_METHODS | PROFILE_METHODS:
        fn = getattr(Profile if name in PROFILE_METHODS else Client, name)
        assert fn.api["needs"] in NEEDS, name
    with pytest.raises(ValueError):
        from coulomb_app.api import api

        api(needs="everything")
    with pytest.raises(TypeError):
        api(lambda self: None)  # (no default)
    for name in ("add_device_code", "set_box_backup", "replace_controller", "add_destination", "join_with_code"):
        assert cli.methods()[name][0].api["needs"] == "secret", name


def test_methods_help_and_calls(tmp_path, capsys):
    d = tmp_path / "dev"
    a = Client(d).create("Alice", LOC, [])["id"]
    code, out, _ = run(capsys, "methods", "--needs", "post")
    assert code == 0 and "post " in out and "send_message" not in out
    code, out, _ = run(capsys, "help", "post")
    assert code == 0 and out.startswith("post(text: str") and "needs: post" in out

    code, out, _ = run(capsys, "--dir", d, "call", "post", "text=hello from a script")
    assert code == 0
    oid = json.loads(out)
    (tmp_path / "text").write_text("edited\n")
    (tmp_path / "text").chmod(0o600)
    assert run(capsys, "--dir", d, "call", "edit_post", f"eid={oid}", f"text@={tmp_path / 'text'}")[0] == 0
    code, out, _ = run(capsys, "--dir", d, "--identity", a, "call", "timeline", "n:=5")
    assert code == 0 and [p["text"] for p in json.loads(out)] == ["edited"]

    # bad usage, refusals and the app's own errors: said, with their exit status
    assert run(capsys, "--dir", d, "call", "nope")[0] == 2
    assert run(capsys, "--dir", d, "call", "post", "txt=x")[0] == 2
    assert run(capsys, "--dir", d, "call", "post")[0] == 2
    assert run(capsys, "--dir", d, "call", "timeline", "n:=five")[0] == 2
    code, _, err = run(capsys, "--dir", d, "call", "post", "text=  ")
    assert code == 1 and "Traceback" not in err
    code, _, err = run(capsys, "--dir", d, "call", "add_device_code")
    assert code == 4 and "secret" in err
    code, _, err = run(capsys, "--dir", d, "call", "--allow", "read", "post", "text=x")
    assert code == 4
    code, _, err = run(capsys, "--dir", d, "call", "--allow", "everything", "status")
    assert code == 2
    (tmp_path / "open").write_text("x")
    (tmp_path / "open").chmod(0o644)
    code, _, err = run(capsys, "--dir", d, "call", "post", f"text@={tmp_path / 'open'}")
    assert code == 3 and "chmod 600" in err


def test_a_passphrase_only_from_a_private_file(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("COULOMB_MASTER")
    monkeypatch.setattr(secrets.KeyringMaster, "usable", staticmethod(lambda: False))
    d = tmp_path / "dev"
    c = Client(d)
    assert c.master is None
    c.create("Alice", LOC, [], passphrase="correct horse")
    pp = tmp_path / "pp"
    pp.write_text("correct horse\n")
    pp.chmod(0o640)
    code, _, err = run(capsys, "--dir", d, "--passphrase-file", pp, "status")
    assert code == 3 and "chmod 600" in err
    pp.chmod(0o600)
    code, out, _ = run(capsys, "--dir", d, "--passphrase-file", pp, "status")
    assert code == 0 and json.loads(out)["state"] == "ready"
    pp.write_text("wrong horse\n")
    monkeypatch.setenv("COULOMB_PASSPHRASE_FILE", str(pp))
    code, _, err = run(capsys, "--dir", d, "call", "post", "text=x")
    assert code == 3 and "wrong passphrase" in err
    monkeypatch.delenv("COULOMB_PASSPHRASE_FILE")
    code, _, err = run(capsys, "--dir", d, "status")  # (no terminal here to ask on)
    assert code == 3 and "locked" in err
