"""Ordering by what a reader weighs (design C.RK): weights, mid-rank percentiles, engagement
that settles after a week, the reference table, and Home ranked within each page."""

import pytest

from coulomb.ids import object_text
from microblog import rank
from microblog.app import App
from microblog.views import post_path

DAY = rank.DAY


def test_weights_and_percentiles():
    assert rank.check_weights({"reactions": 0.5, "length": 0, "rate": -1}) == {"reactions": 0.5, "rate": -1.0}
    for bad in ({"sparkle": 1}, {"length": 2}, {"length": True}, {"length": "1"}, [("length", 1)]):
        with pytest.raises(ValueError):
            rank.check_weights(bad)
    assert rank.percentile([], 3) == 0.5
    for share in (1, 5, 9):  # (yes and no are half apart however common yes is)
        ref = sorted([1] * share + [0] * (10 - share))
        assert rank.percentile(ref, 1) - rank.percentile(ref, 0) == pytest.approx(0.5)
    assert rank.percentile([1, 2, 3, 4], 9) == 1.0 and rank.percentile([1, 2, 3, 4], 0) == 0.0


def _people(world):
    apps = {}
    for name in ("alice", "bob", "carol"):
        apps[name] = App(world.identity(name), world.fetcher)
        apps[name].set_profile(name.title())
    return apps


def _share(world, apps, *names):
    for n in names:
        world.publish_app(apps[n], n)


def test_engagement_settles_after_its_first_week(world):
    """Reactions count at the age they came (age-matched while young); after the first week
    nothing more moves the post's rank, and its author's own don't count."""
    ps = _people(world)
    a, b = ps["alice"], ps["bob"]
    p = a.post("a post")
    a.react(p, "👍")  # (its author's: not counted)
    world.clock.t += 2 * rank.HOUR
    b.react(p, "🎉")
    world.clock.t += 8 * DAY
    b.post("late", reply_to=p)  # (past the first week)
    _share(world, ps, "bob")
    a.follow(b.me, world.url("bob"))
    a.sync()
    f = rank.Features(a.store, a.me, [b.me], world.clock())
    eng = f.engagement(a.store.entity(p))
    assert eng["reactions"] == [0, 0, 1, 1, 1, 1]  # (at 10 min, 1 h, 6 h, 1 d, 3 d, 7 d)
    assert eng["discussion"] == [0] * 6 and eng["near"][-1] == 1.0  # (bob: followed)


def test_home_is_ranked_within_each_page(world):
    ps = _people(world)
    a, b, c = ps["alice"], ps["bob"], ps["carol"]
    for i in range(6):  # (the reference: posts a week old and more, some reacted to)
        old = b.post(f"old {i}")
        if i % 2:
            c.react(old, "👍")
    world.clock.t += 10 * DAY
    quiet = b.post("quiet")
    world.clock.t += 1
    loved = c.post("loved")
    world.clock.t += 1
    newest = b.post("newest")
    b.react(loved, "👍")
    _share(world, ps, "bob", "carol")
    a.follow(b.me, world.url("bob"))
    a.follow(c.me, world.url("carol"))
    a.sync()
    world.clock.t += 3 * rank.HOUR

    ids = lambda v: [x["card"]["id"] for x in v["threads"]]
    latest = a.view(["home"], n=3)
    assert a.home_order() == {"preset": "latest", "weights": {}}
    a.set_home_order("best")
    best = a.view(["home"], n=3)
    assert ids(latest)[:3] == [object_text(e) for e in (newest, loved, quiet)]
    assert ids(best)[0] == object_text(loved) and set(ids(best)) == set(ids(latest))  # (loved: up from second)
    assert best["older"] == latest["older"]  # (pages are still cut by time)
    a.set_home_order(weights={"length": 0.5})
    assert a.home_order() == {"preset": "custom", "weights": {"length": 0.5}}
    with pytest.raises(ValueError):
        a.set_home_order("sparkly")


def test_one_author_cant_fill_a_slice(world):
    """Each further post by an author placed higher loses 0.1 × Σ|w|."""
    ps = _people(world)
    a, b = ps["alice"], ps["bob"]
    long_ = [a.post("one two three four five six") for _ in range(3)]
    short = b.post("one two")
    _share(world, ps, "bob")
    a.follow(b.me, world.url("bob"))
    a.sync()
    table = rank.Table(post={"length": [1] * 4 + [2] * 2 + [4] + [6] * 2 + [9] * 11})  # (6 words: .4; 2: .25)
    f = rank.Features(a.store, a.me, [b.me], world.clock())
    got = rank.order([*long_, short], {"length": 1}, table, f, a.store)
    newest_first = sorted(long_, key=lambda e: -a.store.entity(e).created)
    assert got == [*newest_first[:2], short, newest_first[2]]  # (alice .4, .3, then bob's .25 before her .2)


# --- a writer's Top pages (step two: raw values per month, pages per month and year) ---------

def _ids_on(html: bytes) -> list[str]:
    import re
    return re.findall(r'id="t-([^"]+)"', html.decode())


def test_top_pages_from_each_months_raw_values(world):
    """With weights, the site has Top: each month's and year's best, the months' raw values
    and the table behind them (rank/). A year is its months' lists merged, exactly; values
    settle after the first week; the SITE record keeps its other choices."""
    import json

    from .test_multidevice import site_on_host

    ps = _people(world)
    a, b = ps["alice"], ps["bob"]
    nov = [a.post(f"november {i}") for i in range(4)]  # (the world's clock starts in November 2023)
    world.publish_app(a, "alice")
    b.follow(a.me, world.url("alice"))
    b.sync()
    b.react(nov[1], "👍")
    a.react(nov[3], "👍")  # (her own: not counted)
    world.clock.t += 20 * DAY
    dec = [a.post(f"december {i}") for i in range(3)]
    world.publish_app(a, "alice")
    b.sync()
    b.react(dec[2], "👍")
    _share(world, ps, "bob")
    a.follow(b.me, world.url("bob"))
    a.sync()
    world.clock.t += 10 * DAY
    a.set_site_rank({"reactions": 1})
    a.set_articles_in_posts(False)  # (and the weights stay)
    assert a.site_rank() == {"reactions": 1.0} and not a.articles_in_posts()
    with pytest.raises(ValueError):
        a.set_site_rank({"closeness": 1})  # (a reader's axis: not a site's)
    world.publish_app(a, "alice")
    site = site_on_host(world, "alice")

    for path in ("top.html", "top/2023.html", "top/2023-11.html", "top/2023-12.html", "rank/table.json",
                 "rank/2023-11.json", "rank/2023-12.json"):
        assert path in site, path
    assert b'href="top.html">Top</a>' in site["index.html"]
    assert _ids_on(site["top/2023-11.html"])[0] == object_text(nov[1])
    assert _ids_on(site["top/2023.html"])[:2] == [object_text(dec[2]), object_text(nov[1])]  # (a tie: newer first)
    month = json.loads(site["rank/2023-11.json"])
    assert month["ages"] == list(rank.AGES) and len(month["posts"]) == 4
    by_path = {p: raw for p, _c, raw in month["posts"]}
    assert by_path[post_path(nov[1])]["reactions"][-1] == 1
    assert by_path[post_path(nov[3])]["reactions"][-1] == 0
    assert json.loads(site["rank/table.json"])["size"] == 7

    eng = a.engine
    lists = [eng.get("microblog.top-list@1", m) for m in ("2023-12", "2023-11")]
    assert eng.get("microblog.top-list@1", "2023") == sorted(
        lists[0] + lists[1], key=lambda r: (r[0], r[1]), reverse=True)[:rank.KEEP]

    b.react(nov[2], "🎉")  # (weeks later: past its first week, it doesn't count)
    _share(world, ps, "bob")
    a.sync()
    world.publish_app(a, "alice")
    assert site_on_host(world, "alice")["rank/2023-11.json"] == site["rank/2023-11.json"]

    a.set_site_rank({})
    world.publish_app(a, "alice")
    site = site_on_host(world, "alice")
    assert not any(p == "top.html" or p.startswith(("top/", "rank/")) for p in site)
    assert b'href="top.html"' not in site["index.html"] and not a.articles_in_posts()


def test_a_shallow_phone_publishes_the_same_top(world):
    import json

    from .test_multidevice import differing, join, site_on_host

    lap = App(world.identity("alice"), world.fetcher)
    lap.set_profile("Alice")
    host = world.host("alice")
    for i in range(20):
        lap.post("words " * (i % 5 + 1))
    world.clock.t += DAY  # (the day's table holds them)
    lap.set_site_rank({"length": 1})
    lap.repo.sync_publish(world.fetcher, host, render=lambda _r: lap.render(), backoff=0)
    phone = join(world, lap.repo, "phone")
    phone.bootstrap(world.fetcher)
    papp = App(phone, world.fetcher)
    papp.sync()

    def later():
        world.clock.t += 31 * DAY
    steps = [
        lambda: papp.post("a long post with a good many words in it"),
        later,
        lambda: papp.post("next month"),
        lambda: papp.set_site_rank({"length": -1, "media": 0.5}),
        lambda: papp.article("An essay", "with " * 30),
    ]
    for i, step in enumerate(steps):
        step()
        phone.sync_publish(world.fetcher, host, render=lambda _r: papp.render(), backoff=0)
        lap.repo.refresh(world.fetcher)
        lap.sync()
        lap.render()
        got, want = site_on_host(world, "alice"), lap.site_files()
        assert "top.html" in got and json.loads(got["rank/table.json"])["size"] >= 20
        bad = differing(got, want)
        assert not bad, (i, bad, [(got.get(p, b"")[:600], want.get(p, b"")[:600]) for p in bad[:1]])


def test_site_js_scores_as_the_site_does(world):
    """A reader's order in site.js scores a month's raw values against the table exactly as
    the writer's pages are scored (rank.site_score), and each Top page says what to read."""
    import json
    import re
    import shutil
    import subprocess

    from microblog.site_js import SITE_JS

    from .test_multidevice import site_on_host

    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice")
    for i in range(12):
        a.post("words " * (i % 4 + 1) + ("#x" if i % 3 else ""))
        world.clock.t += 7 * rank.HOUR
    essay = a.article("An essay", "The first paragraph.\n\nThe second, only on its own page.")
    a.set_site_rank({"length": 1, "emphasis": -0.4})
    world.clock.t += DAY
    world.publish_app(a, "alice")
    site = site_on_host(world, "alice")
    # (a card a list collapses: its page keeps the list's card, for a list site.js fills)
    own = site[post_path(essay)].decode()
    summary = own.split("<template class=summary>")[1].split("</template>")[0]
    assert "p-summary" in summary and "Read more" in summary and "The second" not in summary
    assert "The second" in own.split("<template")[0]
    assert all("<template" not in site[p].decode() for p in site if p.startswith("post/") and p != post_path(essay))
    pages = [p for p in site if p.startswith("top/") and len(p) == len("top/2023-11.html")]
    page = site[pages[0]].decode()
    data = re.search(r'data-rank="([^"]+)" data-n=(\d+) data-weights="([^"]+)"', page)
    assert data and data[1] == f"rank/{pages[0][4:-5]}.json" and data[2] == str(rank.MONTH_TOP)
    assert json.loads(data[3].replace("&quot;", '"')) == {"emphasis": -400, "length": 1000}

    table, raws = json.loads(site["rank/table.json"]), json.loads(site[data[1]])["posts"]
    mine = {"reactions": 600, "length": -300, "media": 1000}
    t = rank.Table.from_json(table)
    want = [rank.site_score(raw, t.at - c, t, {k: m / 1000 for k, m in mine.items()}) for _p, c, raw in raws]
    node = shutil.which("node")
    if node is None:
        pytest.skip("no node to run site.js's scoring")
    js = SITE_JS[SITE_JS.index("function pct("):SITE_JS.index("function mine(")]
    run = js + f"console.log(JSON.stringify({json.dumps(raws)}.map(([p, c, r]) => topScore(r, c, {json.dumps(table)}, "\
        f"{json.dumps(mine)}))));"
    got = json.loads(subprocess.run([node, "-e", run], capture_output=True, text=True, check=True).stdout)
    assert got == want and len(set(got)) > 1
