"""The deploy's two release slots (deploy/roles/coulomb/files/coulomb-switch):
the data upgraded only as far as the release before can still read it, a
switch of links, a health check, and back to the other slot when the new
release doesn't answer. Run here against stand-in releases, systemctl and
health check."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SWITCH = Path(__file__).resolve().parent.parent / "deploy" / "roles" / "coulomb" / "files" / "coulomb-switch"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs bash")

# A stand-in release: `upgrade --code-level` prints its level (none from before
# steps), other `upgrade` calls are logged, and `--status` prints the data's state.
SERVE = r"""#!/bin/bash
here=$(dirname "$(dirname "$(readlink -f "$0")")")
if [ "$1" = upgrade ]; then
    if [ -f "$here/prestep" ]; then echo "usage: coulomb-serve ..." >&2; exit 2; fi
    if [ "$2" = --code-level ]; then cat "$here/level"; exit 0; fi
    echo "$(basename "$here") ${*:2}${SECRET:+ [secret=$SECRET]}" >> "$WORLD/log"
    case " $* " in *" --status "*) cat "$WORLD/status.json"; exit 0 ;; esac
    case " $* " in *" --trial "*) if [ -f "$here/fail-trial" ]; then echo "step 4 failed" >&2; exit 1; fi; exit 0 ;; esac
    if [ -f "$here/fail-upgrade" ]; then echo "step 4 failed" >&2; exit 1; fi
    exit 0
fi
if [ "$1" = restore ]; then  # (into the state folder, empty: a backup saying "bad" fails half way)
    [ -z "$(ls -A "$COULOMB_STATE")" ] || { echo "not empty" >&2; exit 1; }
    cp "$2" "$COULOMB_STATE/restored"
    echo "$(basename "$here") restore $(basename "$2") ${*:3}" >> "$WORLD/log"
    if grep -q bad "$2"; then echo "not a backup" >&2; exit 1; fi
    exit 0
fi
exit 2
"""

SYSTEMCTL = r"""#!/bin/bash
# is-active, start, stop, restart: "running" holds the release that runs, if any
case "$1" in
is-active) [ -f "$WORLD/running" ] ;;
stop) rm -f "$WORLD/running"; echo "stop" >> "$WORLD/log" ;;
start|restart) readlink -f "$WORLD/root/current" > "$WORLD/running"; echo "$1 $(basename "$(cat "$WORLD/running")")" >> "$WORLD/log" ;;
esac
"""

HEALTH = r"""#!/bin/bash
r=$(cat "$WORLD/running")
[ -f "$r/healthy" ] || [ -f "$r/release/healthy" ]
"""


class World:
    def __init__(self, tmp: Path):
        self.d = tmp
        self.root = tmp / "root"
        (self.root / "releases").mkdir(parents=True)
        for name, text in (("serve", SERVE), ("systemctl", SYSTEMCTL), ("health", HEALTH)):
            p = tmp / name
            p.write_text(text)
            p.chmod(0o755)
        self.status(floor=0, deferred=[])
        self.env = {**os.environ, "WORLD": str(tmp), "COULOMB_SWITCH_CONF": str(tmp / "none.env"),
                    "COULOMB_ROOT": str(self.root), "COULOMB_CONFIG": str(tmp / "config.toml"),
                    "COULOMB_ENV_FILE": str(tmp / "coulomb.env"), "COULOMB_RUNAS": "",
                    "SYSTEMCTL": str(tmp / "systemctl"), "COULOMB_HEALTH": str(tmp / "health"),
                    "COULOMB_HEALTH_TRIES": "2", "COULOMB_HEALTH_DELAY": "0",
                    "COULOMB_MAINTENANCE_DIR": str(tmp / "maintenance"), "COULOMB_STATE": str(tmp / "state"),
                    "COULOMB_USER": "nobody-here-" + tmp.name}

    def release(self, name: str, level: int | None, healthy: bool = True) -> Path:
        r = self.root / "releases" / name
        (r / "bin").mkdir(parents=True)
        shutil.copy(self.d / "serve", r / "bin" / "coulomb-serve")
        if level is None:
            (r / "prestep").touch()
        else:
            (r / "level").write_text(str(level))
        if healthy:
            (r / "healthy").touch()
        return r

    def status(self, **fields):
        (self.d / "status.json").write_text(json.dumps({"level": 0, "floor": 0, "deferred": [], **fields}))

    def run(self, *args) -> subprocess.CompletedProcess:
        (self.d / "log").write_text("")
        got = subprocess.run(["bash", str(SWITCH), *map(str, args)], env=self.env, capture_output=True,
                             text=True, timeout=60)
        assert "stopped: line" not in got.stderr, got.stderr  # (no failure the script didn't expect)
        return got

    def log(self) -> list[str]:
        return (self.d / "log").read_text().splitlines()

    def slot(self, name: str) -> str | None:
        p = self.root / name
        return Path(os.readlink(p)).name if p.is_symlink() else None

    def running(self) -> str | None:
        f = self.d / "running"
        return Path(f.read_text().strip()).name if f.exists() else None


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_first_install_then_an_upgrade(world):
    a = world.release("a", None)  # (a release from before upgrade steps)
    got = world.run("to", a)
    assert got.returncode == 0, got.stderr
    assert world.slot("current") == "a" and world.slot("previous") is None and world.running() == "a"
    assert world.log() == ["restart a"]  # (a new server: nothing to upgrade)
    assert (a / "coulomb-level").read_text().strip() == "0"

    b = world.release("b", 3)
    got = world.run("to", b)
    assert got.returncode == 0, got.stderr
    cfg = world.env["COULOMB_CONFIG"]
    assert world.log() == ["b --config %s --trial --keep-readable-by 0 --served-by 0" % cfg,  # (first, on a copy)
                           "stop", "b --config %s --keep-readable-by 0 --served-by 0" % cfg, "restart b"]
    assert world.slot("current") == "b" and world.slot("previous") == "a" and world.running() == "b"
    assert "stays as previous" in got.stdout

    got = world.run("to", b)  # (again: nothing to do)
    assert got.returncode == 0 and "already running" in got.stdout and world.log() == []
    got = world.run("to", b, "--restart")  # (a config change: a restart, checked)
    assert got.returncode == 0 and world.log() == ["restart b"]


def test_a_release_that_doesnt_answer_goes_back_to_the_other_slot(world):
    world.run("to", world.release("a", 2))
    bad = world.release("b", 3, healthy=False)
    got = world.run("to", bad)
    assert got.returncode == 1 and "so a runs again" in got.stderr
    assert world.slot("current") == "a" and world.slot("previous") == "b" and world.running() == "a"
    assert world.log()[-2:] == ["restart b", "restart a"]


def test_a_failed_upgrade_leaves_the_running_release(world):
    world.run("to", world.release("a", 2))
    b = world.release("b", 3)
    (b / "fail-upgrade").touch()
    got = world.run("to", b)
    assert got.returncode == 1 and "a is still the release" in got.stderr
    assert world.slot("current") == "a" and world.running() == "a" and world.slot("previous") is None


def test_back_only_while_the_previous_release_reads_the_data(world):
    world.run("to", world.release("a", 2))
    world.run("to", world.release("b", 4))
    world.status(floor=3, deferred=[])  # (a contract step ran: level 2 can't read it)
    got = world.run("back")
    assert got.returncode == 1 and "a release that fixes b" in got.stderr and world.running() == "b"

    world.status(floor=2, deferred=[4])
    got = world.run("back")
    assert got.returncode == 0, got.stderr
    assert world.slot("current") == "a" and world.slot("previous") == "b" and world.running() == "a"
    assert world.log()[1:3] == ["stop", "b --config %s --status --served-by 2" % world.env["COULOMB_CONFIG"]]

    got = world.run("back")  # (and forward again the same way)
    assert got.returncode == 0 and world.running() == "b"


def test_commit_runs_what_waited(world):
    world.run("to", world.release("a", 2))
    world.run("to", world.release("b", 4))
    world.status(floor=2, deferred=[])
    got = world.run("commit")
    assert got.returncode == 0 and "nothing waits" in got.stdout and world.log()[-1].endswith("--status")
    world.status(floor=2, deferred=[4])
    got = world.run("commit")
    assert got.returncode == 0, got.stderr
    cfg = world.env["COULOMB_CONFIG"]
    assert world.log()[1:] == ["b --config %s --trial" % cfg, "stop", "b --config %s" % cfg, "start b"]
    assert "releases before b can't read the data now" in got.stdout


def test_status(world):
    world.run("to", world.release("a", None))
    world.run("to", world.release("b", 1))
    got = world.run("status")
    assert got.returncode == 0
    assert "(level 1)" in got.stdout and "(level 0)" in got.stdout and '"floor": 0' in got.stdout


def test_no_release_from_before_steps_onto_data_that_needs_more(world):
    world.run("to", world.release("b", 3))
    world.status(floor=1, deferred=[])
    got = world.run("to", world.release("old", None))
    assert got.returncode == 1 and "needs code level 1" in got.stderr and world.running() == "b"


def test_steps_that_fail_on_a_copy_change_nothing(world):
    world.run("to", world.release("a", 2))
    b = world.release("b", 3)
    (b / "fail-trial").touch()
    got = world.run("to", b)
    assert got.returncode == 1 and "failed on a copy of the data, so nothing changed" in got.stderr
    assert world.slot("current") == "a" and world.slot("previous") is None and world.running() == "a"
    assert "stop" not in world.log()  # (the server never stopped)

    world.env["COULOMB_TRIAL"] = "0"  # (trials off: straight to the real steps)
    got = world.run("to", b)
    assert got.returncode == 0, got.stderr
    assert not any("--trial" in x for x in world.log()) and world.running() == "b"


def stage(world, rel: Path, config: str, secret: str) -> Path:
    etc = world.d / f"etc-{len(list(world.d.glob('etc-*')))}"
    etc.mkdir(mode=0o750)
    (etc / "config.toml").write_text(config)
    (etc / "coulomb.env").write_text(f"SECRET={secret}\n")
    (etc / "coulomb.env").chmod(0o600)
    got = world.run("stage", rel, etc)
    assert got.returncode == 0, got.stderr
    assert not etc.exists()  # (moved into the deploy, or dropped for the one that has the same)
    return Path(got.stdout.strip())


def test_each_slot_has_its_own_config_and_secrets(world):
    a = world.release("a", 2)
    one = stage(world, a, "port = 1\n", "one")
    assert one.parent.name == "deploys" and (one / "etc" / "config.toml").read_text() == "port = 1\n"
    assert os.readlink(one / "release") == str(a.resolve()) and (one / "bin" / "coulomb-serve").exists()
    assert ((one / "etc" / "coulomb.env").stat().st_mode & 0o777) == 0o600
    assert world.run("to", one).returncode == 0 and world.running() == one.name

    assert stage(world, a, "port = 1\n", "one") == one  # (nothing changed: the deploy that runs)
    two = stage(world, a, "port = 2\n", "two")  # (a config change alone: a new deploy of the same code)
    assert two != one and os.readlink(two / "release") == str(a.resolve())
    got = world.run("to", two)
    assert got.returncode == 0, got.stderr
    # (its steps ran with its own config and secrets)
    assert world.log()[0] == f"a --config {two}/etc/config.toml --trial --keep-readable-by 2 --served-by 2 [secret=two]"
    assert world.slot("current") == two.name and world.slot("previous") == one.name

    got = world.run("back")  # (the config and secrets go back with the code)
    assert got.returncode == 0, got.stderr
    assert (world.root / "current" / "etc" / "config.toml").read_text() == "port = 1\n"
    assert world.slot("previous") == two.name


def test_a_config_that_doesnt_start_goes_back_too(world):
    a = world.release("a", 2)
    world.run("to", stage(world, a, "port = 1\n", "one"))
    bad = stage(world, a, "port = oops\n", "one")
    (bad / "broken").touch()
    world.env["COULOMB_HEALTH"] = str(world.d / "health-unless-broken")
    p = world.d / "health-unless-broken"
    p.write_text('#!/bin/bash\nr=$(cat "$WORLD/running"); [ ! -e "$r/broken" ]\n')
    p.chmod(0o755)
    got = world.run("to", bad)
    assert got.returncode == 1 and "runs again" in got.stderr
    assert (world.root / "current" / "etc" / "config.toml").read_text() == "port = 1\n"


def test_prune_keeps_the_slots_and_what_they_use(world):
    a, b, c = (world.release(n, 2) for n in "abc")
    old = stage(world, a, "x = 1\n", "s")
    world.run("to", old)
    mid = stage(world, b, "x = 2\n", "s")
    world.run("to", mid)
    new = stage(world, c, "x = 3\n", "s")
    world.run("to", new)  # (current: c's, previous: b's)
    got = world.run("prune", "2")
    assert got.returncode == 0, got.stderr
    assert sorted(p.name for p in (world.root / "deploys").iterdir()) == sorted([mid.name, new.name])
    assert sorted(p.name for p in (world.root / "releases").iterdir()) == ["b", "c"]
    again = world.run("prune", "2")  # (nothing more, and that's fine)
    assert again.returncode == 0 and again.stdout == "", again.stderr


def test_the_first_deploy_after_plain_releases(world):
    # (a server set up before deploys: its slots point at bare releases, its
    # config in /etc/coulomb; this is what the first `./run setup` meets)
    old = world.release("old", None)
    assert world.run("to", old).returncode == 0
    got = world.run("prune", "3")  # (no deploys yet)
    assert got.returncode == 0 and got.stdout == "", got.stderr
    new = stage(world, world.release("new", 0), "port = 1\n", "s")
    got = world.run("to", new)
    assert got.returncode == 0, got.stderr
    assert world.slot("current") == new.name and world.slot("previous") == "old"
    got = world.run("prune", "3")  # (the one deploy is a slot, and so is the bare release)
    assert got.returncode == 0 and got.stdout == "", got.stderr
    assert sorted(p.name for p in (world.root / "releases").iterdir()) == ["new", "old"]
    assert world.run("back").returncode == 0 and world.running() == "old"  # (with the old config)


def test_prune_on_a_new_server(world):
    got = world.run("prune", "3")  # (nothing installed at all)
    assert got.returncode == 0 and got.stdout == "", got.stderr
    a = world.release("a", 0)
    world.run("to", stage(world, a, "x = 1\n", "s"))  # (no previous slot yet)
    got = world.run("prune", "3")
    assert got.returncode == 0 and got.stdout == "", got.stderr
    assert (world.root / "releases" / "a").exists()


def test_a_health_check_that_answers_on_a_later_try_says_nothing(world):
    # (curl can't connect for the first moment after a restart; that's not news)
    p = world.d / "health-slow"
    p.write_text('#!/bin/bash\nn=$(cat "$WORLD/tries" 2>/dev/null || echo 0); echo $((n + 1)) > "$WORLD/tries"\n'
                 '[ "$n" -ge 1 ] || { echo "curl: (7) Failed to connect" >&2; exit 7; }\n')
    p.chmod(0o755)
    world.env["COULOMB_HEALTH"] = str(p)
    got = world.run("to", world.release("a", 0))
    assert got.returncode == 0 and "Failed to connect" not in got.stderr, got.stderr
    assert "switched to a" in got.stdout


def test_a_health_check_that_never_answers_shows_its_last_error(world):
    p = world.d / "health-down"
    p.write_text('#!/bin/bash\necho "curl: (7) Failed to connect" >&2; exit 7\n')
    p.chmod(0o755)
    world.env["COULOMB_HEALTH"] = str(p)
    got = world.run("to", world.release("a", 0))
    assert got.returncode == 1
    assert got.stderr.count("Failed to connect") == 1 and "doesn't answer" in got.stderr


def test_a_failure_nothing_expected_says_where(world):
    world.run("to", world.release("a", 0))
    world.run("to", world.release("b", 0))
    p = world.d / "systemctl-broken"
    p.write_text('#!/bin/bash\n[ "$1" != stop ] || exit 5\nexec "$WORLD/systemctl" "$@"\n')
    p.chmod(0o755)
    world.env["SYSTEMCTL"] = str(p)
    got = subprocess.run(["bash", str(SWITCH), "back"], env=world.env, capture_output=True, text=True)
    assert got.returncode != 0 and "coulomb-switch: stopped: line" in got.stderr and "stop" in got.stderr
    assert world.slot("current") == "b"  # (and nothing switched)


def test_down_for_maintenance_and_up_again(world):
    """`down` stops it and keeps it down (the page Caddy serves is the flag the unit won't start
    beside); setting up still works meanwhile, starting nothing; `up` starts it and checks it."""
    a = world.release("a", 1)
    world.run("to", a)
    got = world.run("down", "Moving to a <CDN> & back")
    assert got.returncode == 0, got.stderr
    page = (world.d / "maintenance" / "index.html").read_text()
    assert "Down for maintenance" in page and "Moving to a &lt;CDN&gt; &amp; back" in page and "<CDN>" not in page
    assert world.running() is None and world.log() == ["stop"]
    assert "down for maintenance since" in world.run("status").stdout

    got = world.run("to", a, "--restart")  # (setup again, a config change: no restart while down)
    assert got.returncode == 0 and world.log() == [] and world.running() is None and "starts with `up`" in got.stdout
    b = world.release("b", 2)
    got = world.run("to", b)  # (an upgrade while down: the steps and the switch, no start)
    assert got.returncode == 0, got.stderr
    assert world.slot("current") == "b" and world.running() is None and "restart b" not in world.log()
    for cmd in ("back", "commit"):
        got = world.run(cmd)
        assert got.returncode == 1 and "`up` first" in got.stderr and world.running() is None

    got = world.run("up")
    assert got.returncode == 0, got.stderr
    assert world.running() == "b" and world.log() == ["start b"] and "b answers" in got.stdout
    assert not (world.d / "maintenance" / "index.html").exists()
    got = world.run("up")
    assert got.returncode == 0 and "not down" in got.stdout


def test_up_says_when_it_doesnt_answer(world):
    world.run("to", world.release("a", 1))
    (world.root / "releases" / "a" / "healthy").unlink()
    world.run("down")
    got = world.run("up")
    assert got.returncode == 1 and "doesn't answer" in got.stderr and "`back`" in got.stderr


def test_the_unit_and_caddy_keep_to_the_page():
    deploy = SWITCH.parent.parent.parent.parent
    unit = (deploy / "roles" / "coulomb" / "templates" / "coulomb.service.j2").read_text()
    assert "ConditionPathExists=!{{ coulomb_maintenance_dir }}/index.html" in unit
    caddy = (deploy / "roles" / "caddy" / "templates" / "Caddyfile.j2").read_text()
    assert caddy.count("{{ down_for_maintenance() }}") == 2 and "status 503" in caddy and "Retry-After" in caddy
    assert "COULOMB_MAINTENANCE_DIR" in (deploy / "roles" / "coulomb" / "templates" / "switch.env.j2").read_text()


def test_restore_puts_the_data_back_and_keeps_what_was_there(world):
    """`restore FILE`: the data moved aside (never removed), the current release restores the
    backup into an empty place and upgrades it for itself, then starts and is checked; a restore
    that fails puts the data back as it was and starts it again."""
    world.run("to", world.release("a", 3))
    (world.d / "state").mkdir()
    (world.d / "state" / "state.db").write_text("now")
    backup = world.d / "backup.tar.gz"
    backup.write_text("then")
    got = world.run("restore", backup)
    assert got.returncode == 0, got.stderr
    assert (world.d / "state" / "restored").read_text() == "then" and not (world.d / "state" / "state.db").exists()
    kept = [d for d in world.d.iterdir() if d.name.startswith("state.before-restore-")]
    assert len(kept) == 1 and (kept[0] / "state.db").read_text() == "now" and kept[0].name in got.stdout
    assert world.log()[0] == "stop" and world.log()[-1] == "start a" and world.running() == "a"
    assert any(x.startswith("a restore backup.tar.gz --config") for x in world.log())
    assert any(x.startswith("a --config") and x.endswith("--keep-readable-by 3 --served-by 3")
               for x in world.log())  # (its steps, for the release that runs)

    backup.write_text("bad")
    got = world.run("restore", backup)
    assert got.returncode == 1 and "the data is as it was" in got.stderr
    assert (world.d / "state" / "restored").read_text() == "then" and world.running() == "a"

    world.run("down")
    backup.write_text("again")
    got = world.run("restore", backup)  # (down for maintenance: restored, not started)
    assert got.returncode == 0 and "starts with `up`" in got.stdout and world.running() is None
    assert world.run("restore", world.d / "missing").returncode == 1
