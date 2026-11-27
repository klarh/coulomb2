# microblog: a Twitter-like app on Coulomb

A downstream app that uses only the core's public primitives. The core has no
knowledge of posts, likes or follows.

```
mb -C me init --name Alice --location https://alice.example/
mb -C me post "hello #coulomb"            # --reply ID, --quote ID, --image FILE
mb -C me like ID / repost ID / delete ID  # unlike / unrepost
mb -C me follow c1i… https://bob.example/ [--recent 30]
mb -C me sync
mb -C me timeline / notifications / thread ID
mb -C me publish ./site [--git --push | --s3 URL]   # a publish round: build, render, push, confirm
mb -C me view ./private                   # local HTML timeline, never published
```

Every device posts *and* publishes. A phone joins, gets granted, starts from
the latest checkpoint, and from then on pushes its own posts and the pages
they affect:

```
coulomb -C phone join c1i… https://alice.example/     # → request
coulomb -C me device-grant <request> && mb -C me publish ./site
coulomb -C phone refresh && coulomb -C phone bootstrap
mb -C phone post "from the phone" && mb -C phone publish ./site
```

## Records (`schema.py`)

Every relationship is a core `link`, so the core `links` index answers every
query below and selective sync can subscribe to it. No app index is needed.

| type | fields | links |
|---|---|---|
| `coulomb.microblog.post@1` | `text`, `embeds` | `reply`, `root`, `quote`, `mention`, `tag` |
| `coulomb.microblog.repost@1` | | `repost` |
| `coulomb.microblog.like@1` | | `like` |
| `coulomb.follow@1` | `locations` | `follow` |
| `coulomb.profile@1` | `name`, `bio`, `avatar` | one entity, edited in place |

Undo is deletion. A deletion is an authenticated tombstone, so counts drop
everywhere the account is synced.

## Following

`follow` publishes a follow record, which makes the follow graph public and
carries it to your other devices. It then subscribes to that account in one of
two ways:
- **default:** the account's whole current state (`ALL`), transferred in a few packs;
- **`--recent DAYS`:** a day-aligned sliding window of their posts and reposts, plus their profile and everything of theirs that targets you (replies, quotes, mentions, likes, reposts, follows), at any age.

`sync()` derives subscriptions from follow records, so a follow made on another
device takes effect after `coulomb pull`.

Replies from people you don't follow are not discovered. That needs a relay or
an aggregator that follows widely, which is a separate projection.

## Site (`views.py`)

The site is pure derived views over verified indexes. The engine re-renders
only what a change touches:
- A like on an old post rewrites that post's page and the one feed page showing it.
- A new or backdated post rewrites its own page and its feed page, plus navigation.
- An unrelated sync writes nothing.

No step touches the whole site. Feed pages start at "boundary" posts (content-defined), and the page list ranges over boundary keys only. The site manifest is split into one partition per feed page (that page plus its posts' pages) and one per tag. Tags are found by seeking. `App.publish` renders only what changed (`engine.sync_outputs`) and publishes only journaled changes. Adding a post costs about the same at 4,000 posts as at 200 (`python -m bench.scaling`).

A shallow device (a phone that holds almost nothing) never evaluated the site manifest, so it renders by **routes** (`routes` in `views.py`). Routes map each changed index key to the pages it can affect: the post page, the feed and tag pages listing it, `index.html`, `feed.xml`, `tags.html`, and every page showing a changed card. Missing data is read on demand from the signed trees. A new page type must get a route: `test_shallow_phone_renders_exactly_the_full_site` compares a phone's routed renders with a full render, byte for byte.

All links are relative, so the site works under any path prefix, e.g. GitHub
Pages project sites. Pages carry a CSP meta tag (no scripts at all), and post
text is rendered from escaped text only. Only `http(s)` URLs become links.

Replies, likes and reposts from followed accounts appear on your post pages.
The full-view checkpoint you publish carries the provenance evidence for them.
