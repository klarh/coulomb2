"""Owner-side workflow for the microblog: a part of an identity's app
(`coulomb.app.App`) -- its site, follows, posts.

    host = coulomb.app.App(Repo.open("me"))
    app = attach(host)         # (or App(repo): a host with the microblog attached)
    app.post("hello #coulomb")
    app.follow(bob_id, "https://bob.example/")
    app.sync()                 # verified, selective
    app.build()                # fold + sign checkpoints
    app.publish(DirTarget("public/"))   # protocol files + rendered site, only changes

Following records a `coulomb.follow@1` in the own box (design C.B.6, C.L.7:
sealed, so who you follow stays private, yet every device of yours knows) or,
with `set_public_follows(True)`, as a public record (others see it; it's
what makes "X followed you" possible), and subscribes to that account.
Mutes live in the own box too. The
subscription is either the account's whole current state (`ALL`, transferred in
a few packs) or, with `recent_days`, a sliding time window of their posts plus
everything of theirs that targets you (replies, mentions, likes, ...).
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from types import SimpleNamespace

from coulomb import keep, layout, media, square_refs
from coulomb import mentions as core_mentions
from coulomb.app import App as Host
from coulomb.box import BoxError
from coulomb.circle import APP as CIRCLE_APP
from coulomb.ids import (
    ckey,
    entity_of_key,
    identity_text,
    object_text,
    owner_of,
    parse_identity,
    parse_object,
    prefix_range,
    unckey,
)
from coulomb.index import Entity, links_prefix, time_prefix
from coulomb.mentions import at_map
from coulomb.reading import Want
from coulomb.repo import Repo
from coulomb.standing import ROOM, room_of
from coulomb.sync import ALL, Selection, subscriptions
from coulomb.transport import Fetcher, FetchError

from . import fediverse, rank, schema, syndication
from . import look as look_mod
from .schema import (
    ARTICLE,
    LIKE,
    POST,
    PRESENTATION,
    PROFILE,
    REACT,
    REPOST,
    SITE,
    WRITTEN,
    first_oid,
    link_targets,
    web_of,
)

PAGE_CONFIG = {"microblog.webmention", "microblog.bridgy", "microblog.features_off",
               "microblog.look_defaults", "coulomb.robots", "microblog.squares.shown"}  # (the last: coulomb.profiles.ROBOTS)  # (in every page: a change re-renders all)
SETTINGS, MUTE = "microblog.settings@1", "microblog.mute@1"
DRAFT = "microblog.draft@1"  # {"text", "reply_to"?, "quote"?, "link"?, "link_as"?, "circle"?} in the box
LABELER = "microblog.labeler@1"  # {"who", "locations", "actions": {value: action}} in the box (C.A.5)
OWN_TYPES = (SETTINGS, MUTE, DRAFT, LABELER)  # (in the own box: `_mine`)
from . import render
from .render import FEED_DEPTH, FEED_WIDTH, HEART, TREE_DEPTH
from .text import FEATURES

UNCHECKED_GAP_S = 86400  # (C.P.7: posts since a self-recovery count at most once this often; a server sets it)
from .views import HEADER, RANK_TABLE, SQUARES_SHOWN, make_engine, post_path

DAY_MS = 86_400_000
QUEUE, QUEUE_MAX = "syndication.queue", 5000  # post pages written or removed since the last send: {path: "live" | "gone"}
SENDING, SENDING_MAX = "syndication.sending", 500  # webmentions due, kept until tried: [[post address, [pages]]]
SENT_TO, SENT_TO_MAX = "syndication.sent_to", 5000  # {post id (hex): the pages last told of it}: told again on an edit or a delete
CHOICE, CHOICE_MAX = "syndication.choice", 5000  # {post id (hex): send webmentions or not}, as chosen when writing it
ANSWERS, ANSWERS_MAX = "syndication.answers", 5000  # {post id (hex): a digest of its replies when last sent}: Salmention
DELIVERY, DELIVERY_MAX = "syndication.delivery", 2000  # {post's address: {page: [how it went, why]}}: this device's sends
KEPT = keep.Kind("public_text", "Posts you follow", False, sizes=False)  # (a time window read of each follow)
MORE_TTL_S = 300  # replies from people not followed (an aggregator's): kept this long
NOTIFY_RELS = ("reply", "quote", "mention", "like", "repost", "react", "follow")


def _clean_images(images) -> list[tuple]:
    """[(bytes, mime, alt[, look])] -> [(clean bytes, mime, alt, embed keys)]: metadata stripped
    (`media.clean`), the size as shown read from the header, the look checked."""
    out = []
    for img in images:
        data, _mime, alt, *rest = img
        clean, mime = media.clean(data)
        look = look_mod.check_embed_look(rest[0] if rest else None)
        size = media.dimensions(clean)
        out.append((clean, mime, media.check_alt(alt), {**({"w": size[0], "h": size[1]} if size else {}), **look}))
    return out


@dataclass
class Notification:
    kind: str  # one of NOTIFY_RELS
    entity: Entity  # the other account's post/like/repost/follow
    target: bytes  # my post (or my identity, for mentions and follows)


def attach(host: Host) -> Microblog:
    """The microblog, attached to an identity's app."""
    return host.add(Microblog(host))


def App(repo: Repo, fetcher: Fetcher | None = None) -> Microblog:
    """An identity's app with the microblog attached (`attach(coulomb.app.App(...))`)."""
    return attach(Host(repo, fetcher))


class Microblog:
    site = ""  # (the site's root: its home page, posts, tags, feeds)

    @staticmethod
    def keep_kinds() -> list:
        return [KEPT]

    def __init__(self, host: Host):
        self.host = host
        self.repo = repo = host.repo
        self.store = repo.store
        self.me = repo.iid
        self.directory = None  # (more people an @handle may mean: () -> {handle: identity}; a hosted server's)
        self.directory_names = None  # (and what they're called: () -> {identity: display name})
        self.directory_rev = None  # (() -> what changes when either of those does)
        self._mentions: tuple | None = None  # (what it was built from, the handles' Index)
        self.lookup_handle = None  # (others' handles, looked up: coulomb.handles.Checker.lookup; a server's)
        self.local_name = None  # (iid -> the name of their site on this server, or None; a hosted server's)
        self.here = None  # (this server's host: @name for its sites, not @name@host)
        self._more_cache: dict[bytes, tuple[float, list]] = {}
        self._unchecked_seen: dict[bytes, tuple] = {}  # (owner: (when, evidence, identity seen))
        self._stranger_locs: dict[bytes, list[str]] = {}  # (where the query service said they live)
        from coulomb.sync import LookupCache

        self.lookups = LookupCache()  # (people not followed: in memory, never among my files)
        self.engine = make_engine(self.store, self.me)
        from .circles import CirclePosts

        self.circle_posts = CirclePosts(self)
        from .squares import Squares

        self.squares = Squares(self)

        self.fediverse = fediverse.Fediverse(self)  # (replies, likes and reposts from elsewhere: C.AP)
        locs = repo.authority.locations
        self.store.set_config("microblog.base_url", locs[0] if locs else None)
        self._syndication_config(self.settings()["syndication"])
        self._look_config(self.settings()["look"])

    def _header_config(self):
        """Who the site is, as its pages' headers say (views.HEADER): my name, bio and picture,
        and its sections. Pages read it lazily (as of when each is drawn); only the lists'
        newest pages, the feeds and style.css follow it, so changing it re-renders those."""
        e = self.profile_entity()
        rec = (e.record if e is not None else None) or {}
        av = rec.get("avatar")
        h = {"name": rec["name"][:80] if isinstance(rec.get("name"), str) else None,
             "bio": rec["bio"][:400] if isinstance(rec.get("bio"), str) else None,
             "avatar": layout.obj(av) if isinstance(av, bytes) else None,
             "articles": self._has_articles(), "gallery": bool(self.store.config("microblog.nav_gallery")),
             "top": bool(self.site_rank()), "squares": bool(self.store.config(SQUARES_SHOWN))}
        if self.store.config(HEADER) != h:
            self.store.set_config(HEADER, h)

    def show_square(self, rid: bytes, on: bool = True):
        """Give a square pages on my site (design C.SQ: read with no app), or stop. My own
        squares have them from when they're made."""
        if on and self.squares.room(rid) is None:
            raise ValueError("not a square that's been read here")
        shown = set(self.squares_shown())
        shown = shown | {rid} if on else shown - {rid}
        self.store.set_config(SQUARES_SHOWN, sorted(shown) or None)
        self._header_config()

    def squares_shown(self) -> list[bytes]:
        return [r for r in self.store.config(SQUARES_SHOWN) or [] if isinstance(r, bytes)]

    def _rank_table_config(self):
        """The Top pages' reference (views.RANK_TABLE): the day's, from my newest posts made
        before the day began and what was done with them before then, so every device that
        holds the same records makes the same one (design C.RK). Pages whose order it doesn't
        change render the same bytes, so nothing more is published for them."""
        if not self.site_rank():
            if self.store.config(RANK_TABLE) is not None:
                self.store.set_config(RANK_TABLE, None)
            return
        now, cur = self.repo.clock(), self.store.config(RANK_TABLE)
        at = now - now % rank.DAY
        if isinstance(cur, dict) and cur.get("at") == at:
            return
        rows = []  # (from the store, not the engine: see site_rank)
        for t in (POST, ARTICLE):
            prefix = time_prefix(t)
            rows += [(k[len(prefix):], entity_of_key(k)) for k, _ in
                     self.store.range("time", prefix_range(prefix)[0], prefix + ckey(at), owner=self.me,
                                      reverse=True, limit=rank.SAMPLE)]
        rows.sort(reverse=True)
        raws, f = [], rank.Features(self.store, self.me, (), at)
        for _, eid in rows[:rank.SAMPLE]:
            e = self.store.entity(eid)
            if e is not None and e.live and e.record is not None:
                raws.append((f.site_raw(e), at - (e.created or 0)))
        self.store.set_config(RANK_TABLE, rank.table_from(raws, at, rank.SITE_POST, rank.SITE_ENGAGEMENT).to_json())

    def _has_articles(self) -> bool:
        """Whether my site has an Articles section (its tab is in every page's header)."""
        return bool(self.store.range("time", *prefix_range(time_prefix(ARTICLE)), owner=self.me, limit=1))

    # --- profile and posting --------------------------------------------------------------

    def _mine(self, map_: str, prefix: bytes, type_: str | None = None, me: bytes | None = None) -> list[Entity]:
        out = []
        for k, _ in self.store.range(map_, *prefix_range(prefix), owner=me or self.me):
            e = self.store.entity(entity_of_key(k))
            if e and e.live and (type_ is None or e.type == type_):
                out.append(e)
        return out

    def profile_entity(self) -> Entity | None:
        return self.host.profiles.entity()

    # --- how my site is laid out (public: readers' apps show it alike) --------------------------

    def articles_in_posts(self, owner: bytes | None = None) -> bool:
        """Whether an account's (mine) articles are among its posts, on its site and in apps
        (else only in Articles). Its public SITE record says; yes unless it does."""
        self.engine.refresh()
        return self.engine.get("microblog.site-prefs@1", owner or self.me)["articles_in_posts"]

    def set_articles_in_posts(self, on: bool) -> bytes:
        """Keep my articles among my posts, or apart (only in Articles). The site's Posts and
        its feeds change with it: every page of them is laid out anew."""
        return self._put_site(articles_in_posts=on)

    def feed_span(self) -> dict:
        """What my site's feeds hold at least: {"posts", "days"} (schema.FEED_SPAN unless I said)."""
        self.engine.refresh()
        return dict(self.engine.get("microblog.site-prefs@1", self.me)["feed"])

    def set_feed_span(self, posts: int, days: int) -> bytes:
        """My feeds hold at least my last `posts` posts, and every post from the `days` before my
        newest: a reader that looks at least that often misses nothing, a burst doesn't push
        posts out before readers see them, and a quiet site still shows its last few. Both whole
        numbers from 1 to schema.FEED_SPAN_MOST's; a feed holds schema.FEED_MOST entries at most."""
        span = {"posts": posts, "days": days}
        for k, v in span.items():
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= schema.FEED_SPAN_MOST[k]:
                raise ValueError(f"{k} in feeds: a whole number from 1 to {schema.FEED_SPAN_MOST[k]}")
        return self._put_site(feed=span)

    def site_rank(self) -> dict[str, float]:
        """My site's Top weights ({axis: weight}; none: no Top section), design C.RK. From the
        record itself, not the engine: `render` asks before the engine reads what changed."""
        e = self._site_entity()
        return {a: m / 1000 for a, m in schema.site_prefs(e.record if e else None)["rank"].items()}

    def _site_entity(self) -> Entity | None:
        for k, _ in self.store.range("time", *prefix_range(time_prefix(SITE)), owner=self.me, reverse=True, limit=4):
            e = self.store.entity(entity_of_key(k))
            if e is not None and e.live:
                return e
        return None

    def set_site_rank(self, weights: dict | None) -> bytes:
        """Give my site a Top section: each month's and year's best by these weights (each axis
        of rank.SITE_AXES from -1 to 1); none or all zero: no Top. Public, like the rest of
        the site's layout."""
        w = rank.check_weights(weights or {}, rank.SITE_AXES)
        return self._put_site(rank={a: round(v * 1000) for a, v in w.items()})

    def _put_site(self, **changes) -> bytes:
        """My SITE record (one entity, edited), with `changes` and the rest as it was."""
        e = self._site_entity()
        now = {**schema.site_prefs(e.record if e else None), **changes}
        rec = schema.site_record(now["articles_in_posts"], now["rank"], now["feed"])
        if e is None:
            return self.repo.create(rec)
        if e.record != rec:
            self.repo.edit(e.id, rec)
        return e.id

    def set_profile(self, name: str | None = None, bio: str | None = None, avatar: bytes | None = None,
                    avatar_mime: str | None = None, remove_avatar: bool = False) -> bytes:
        """(The core's: `coulomb.profiles`; `avatar_mime` is ignored.)"""
        return self.host.profiles.set(name, bio, avatar, remove_avatar)

    def post(self, text: str, reply_to: bytes | None = None, quote: bytes | None = None,
             images: list[tuple] = (), circle: bytes | None = None, hints: dict | None = None,
             web: tuple[str, str] | None = None, card: dict | None = None, square: bytes | None = None,
             webmentions: bool | None = None) -> bytes:
        """Create a post. images: [(bytes, mime, alt)]: each is checked and
        stripped of metadata (`media.clean`; the type comes from the bytes,
        the given mime is ignored) and stored as a blob of this identity, so
        it's published with everything else. Replies inherit the parent's
        thread root when we hold the parent; @c1i… mentions become `mention`
        links. `circle`: sealed to that circle instead of public (C.C.6);
        replies to and quotes of a circle post are in its circle. An image may
        carry a fourth element, its look ({"fit", "focus", "role"}: microblog.look);
        `hints`: how the post looks (design C.H); `web`: ("reply" | "quote" | "like" | "repost",
        url): it acts on a page elsewhere, such as someone's blog post (C.AP, C.LK; in a circle
        only "quote" and "reply", kept in the circle and never sent to the page), with `card` (`schema.check_card`) the page as read when posting (`microblog.linkcard`).
        `square`: put in that square (a room's id, design C.SQ), public like any post; a reply to
        a square's post is in its square. `webmentions`: whether the pages it links to or acts on
        are told of it (`syndicate`); None: as the settings say."""
        if len(images) > media.IMAGES_PER_POST:
            raise media.MediaError(f"at most {media.IMAGES_PER_POST} images per post")
        cleaned = _clean_images(images)
        if not text.strip() and not cleaned and quote is None and not (web and web[0] in ("quote", "like", "repost")):
            raise ValueError("empty post")
        mentions, at = self.resolve_mentions(text)
        cp = self.circle_posts
        inherited = cp.of(reply_to) or cp.of(quote)
        if inherited is not None and circle not in (None, inherited):
            raise ValueError("a reply or a quote stays in its post's circle")
        circle = circle or inherited
        if circle is not None and square is not None:
            raise ValueError("a circle's posts stay in the circle; a square's are public")
        if circle is not None:
            if web is not None and web[0] not in schema.CARDED:  # (a like or a repost is for the page to hear)
                raise ValueError("a like or a repost of a page elsewhere is public")
            root = None
            if reply_to is not None:
                got = self.repo.circles.find(reply_to)
                root = first_oid(got[1]["inner"], "root") if got else None
            return cp.post(circle, text, reply_to, root, quote, mentions, cleaned, at, hints, web, card,
                           self.square_refs(text))
        root = None
        if reply_to is not None:
            parent = self.store.entity(reply_to)
            root = first_oid(parent.record, "root") if parent and parent.record else None
        square = self._square_for(square, reply_to)
        embeds = [{"id": self.repo.put_blob(data), "mime": mime, "alt": alt, **look}
                  for data, mime, alt, look in cleaned]
        return self._chose(webmentions, self._in_square(square, self.repo.create(
            schema.post(text, reply_to, root, quote, mentions, embeds, at, hints, web, card, room=square,
                        squares=self.square_refs(text)))))

    def _square_for(self, square: bytes | None, reply_to: bytes | None = None) -> bytes | None:
        """The square a new post goes in: the one asked for, or its parent's (a reply stays in it)."""
        inherited = self.squares.of(reply_to)
        if square is not None and inherited is not None and square != inherited:
            raise ValueError("a reply stays in its post's square")
        square = square or inherited
        if square is not None and self.squares.room(square) is None:
            raise ValueError("not a square that's been read here: join it first")
        self._joined_square(square)
        return square

    def _rooms(self):
        """Chat's rooms, where chat is attached (looked up when needed: it's attached after this)."""
        return next((p.rooms for p in self.host.parts if hasattr(getattr(p, "rooms", None), "note")), None)

    def _joined_square(self, square: bytes | None):
        """A square only looked at is read, not posted in (nor replied or reacted in)."""
        rooms = self._rooms()
        if square is not None and rooms is not None and square not in rooms.joined():
            raise ValueError("join the square first")

    def _in_square(self, square: bytes | None, eid: bytes) -> bytes:
        rooms = self._rooms()  # (its room's sequencer hears of it once it's published)
        if square is not None and rooms is not None:
            rooms.note(square, eid)
        return eid

    def article(self, title: str, text: str, images: list[tuple] = (), hints: dict | None = None,
                circle: bytes | None = None, square: bytes | None = None, webmentions: bool | None = None) -> bytes:
        """Write an article: long text with a title, shown whole on its own page and collapsed
        in feeds (`microblog.collapse`). Its images are placed in the text by
        `![alt](embed:N)` (N counts from 0); ones not placed show after the text.
        `webmentions` as for `post`."""
        if len(images) > media.ARTICLE_IMAGES:
            raise media.MediaError(f"at most {media.ARTICLE_IMAGES} images per article")
        cleaned = _clean_images(images)
        mentions, at = self.resolve_mentions(text)
        if circle is not None and square is not None:
            raise ValueError("a circle's posts stay in the circle; a square's are public")
        if circle is not None:
            return self.circle_posts.article(circle, title, text, mentions, cleaned, at, hints, self.square_refs(text))
        square = self._square_for(square)
        embeds = [{"id": self.repo.put_blob(data), "mime": mime, "alt": alt, **look}
                  for data, mime, alt, look in cleaned]
        return self._chose(webmentions, self._in_square(square, self.repo.create(
            schema.article(title, text, mentions, embeds, at, hints, room=square, squares=self.square_refs(text)))))

    # --- mentions ---------------------------------------------------------------------------

    def square_refs(self, text: str, keep: dict | None = None) -> dict:
        """The squares a text's +names mean (coulomb.square_refs), among those known here."""
        return square_refs.resolve(text, lambda: square_refs.known(self.host), keep)

    def handles(self) -> dict[str, set[bytes]]:
        """Who an @handle can mean (`coulomb.mentions.handles`): me, the people
        I follow, and `directory()`'s (a hosted server's own sites). Shared: don't change it."""
        return self._mention_index().table

    def _mention_index(self) -> core_mentions.Index:
        """The handles and the names they're offered by (`mention_options`), built again only
        when what they come from changes: my store (follows, others' profiles) or the
        directory (`directory_rev`; without one, at most a minute old)."""
        key = (self.store.change_seq(),
               self.directory_rev() if self.directory_rev else int(time.time() // 60))
        if self._mentions is None or self._mentions[0] != key:
            following = self.following()
            people = {iid: (locs, self.name(iid)) for iid, locs in following.items()}
            people[self.me] = (list(self.repo.authority.locations), self.name(self.me))
            table = core_mentions.handles(people, self.directory() if self.directory else None)
            self._mentions = (key, core_mentions.Index(table, self.me, self._called, set(following)))
        return self._mentions[1]

    def _called(self, iid: bytes) -> str | None:
        names = self.directory_names() if self.directory_names else {}
        return names.get(iid) or self.host.profiles.get(iid)["name"]

    def mention_options(self, prefix: str, among: dict[bytes, list[str]] | None = None, n: int = 8) -> list[dict]:
        """Who an @handle being typed may mean (`coulomb.mentions.Index`): among the people
        `handles` knows, and `among` ({identity: their sites}: a chat's members, offered first);
        people I follow before the rest."""
        got = self._mention_index().suggest(prefix, among, self._called, n)
        for o in got:  # (shown as I call them; what's inserted stays theirs: it's published)
            o["name"] = self.host.shown(o["identity"], o["name"])
        return got

    def resolve_mentions(self, text: str, keep: dict[str, bytes] | None = None,
                         typing: bool = False) -> tuple[list[bytes], dict]:
        """(identities, at map) for a text's @handles (`coulomb.mentions.resolve`). `typing`: a
        draft still being written: a handle at its very end isn't looked up on the network."""
        lookup = self.lookup_handle
        if typing and lookup is not None:
            ends = [m for m in core_mentions.MENTION_RE.finditer(text) if m.end() == len(text)]
            last = core_mentions.handles_mod.key(ends[0].group(1)) if ends else None
            if last is not None:
                inner = lookup

                def lookup(h, budget):
                    return None if h == last else inner(h, budget)

                lookup.most = getattr(inner, "most", core_mentions.handles_mod.LOOKUPS_MAX)

        return core_mentions.resolve(text, self.handles, keep, lookup)

    def edit_post(self, eid: bytes, text: str | None = None, hints: dict | None = None,
                  images: list[dict] | None = None, title: str | None = None,
                  webmentions: bool | None = None) -> bytes:
        """Change a post's (or an article's) text, hints, images' looks ([{"fit", "focus",
        "role"}], one per image, in order) or title, keeping what it replies to, quotes and
        shows (tags and mentions follow the new text). Readers see "edited". None: unchanged
        (`webmentions` too: as chosen when it was written)."""
        cid = self.circle_posts.of(eid)
        if cid is not None:
            return self.circle_posts.edit(cid, eid, text, hints=hints, images=images, title=title)
        e = self.store.entity(eid)
        if owner_of(eid) != self.me or e is None or not e.live or (e.record or {}).get("type") not in WRITTEN:
            raise ValueError("can only edit your own posts")
        self._told_before(e)
        out = self.repo.edit(eid, self._edited(e.record, text, hints, images, title))
        self._in_square(room_of(e.record), eid)  # (pointed at again: readers read it again)
        self._chose(webmentions, eid)
        return out

    def _edited(self, old: dict, text, hints, images, title) -> dict:
        text = old.get("text", "") if text is None else text
        hints = old.get("hints") if hints is None else hints
        embeds = list(old.get("embeds") or ())
        if images is not None:
            if len(images) != len(embeds):
                raise ValueError(f"one look for each of the {len(embeds)} images")
            embeds = [{**{k: v for k, v in emb.items() if k not in ("fit", "focus", "role")},
                       **look_mod.check_embed_look(lk)} for emb, lk in zip(embeds, images)]
        mentions, at = self.resolve_mentions(text, at_map(old))
        sq = self.square_refs(text, square_refs.of(old))  # (what its +names meant, kept)
        room = room_of(old)  # (in a square: it stays there)
        if old.get("type") == ARTICLE:
            return schema.article(old.get("title", "") if title is None else title, text, mentions, embeds, at, hints,
                                  room=room, squares=sq)
        if title is not None:
            raise ValueError("only an article has a title")
        web = web_of(old)  # (the page it acts on, and its card, stay as they were)
        if not text.strip() and not embeds and first_oid(old, "quote") is None and \
                not (web and web["rel"] in ("quote", "like", "repost")):
            raise ValueError("empty post")
        return schema.post(text, first_oid(old, "reply"), first_oid(old, "root"), first_oid(old, "quote"),
                           mentions, embeds, at, hints, (web["rel"], web["url"]) if web else None,
                           (web or {}).get("card"), room=room, squares=sq)

    def react(self, target: bytes, key: str, on: bool = True) -> bytes | None:
        """Add (or, with on=False, take back) a reaction to a post."""
        cid = self.circle_posts.of(target)
        if cid is not None:
            return self.circle_posts.react(cid, target, key, on)
        square = self.squares.of(target)  # (a reaction in a square: its readers read it there)
        if on:
            self._joined_square(square)
        rec = schema.react(target, key, room=square)
        mine = [e for e in self._mine("links", links_prefix("react", target), REACT)
                if (e.record or {}).get("key") == rec["key"]]
        if on:
            return mine[0].id if mine else self._in_square(square, self.repo.create(rec))
        if rec["key"] == HEART:  # (a like shows as ❤️: taking ❤️ back takes the like back too)
            mine += self._mine("links", links_prefix("like", target), LIKE)
        with self.repo.batch():
            for e in mine:
                self.repo.delete(e.id)
        for e in mine:
            self._in_square(room_of(e.record or {}), e.id)
        return None

    def _toggle(self, rel: str, type_: str, target: bytes, on: bool) -> bytes | None:
        if self.circle_posts.of(target) is not None:
            if rel == "repost":
                raise ValueError("a circle's posts stay in the circle")
            return self.react(target, HEART, on)
        if rel == "like" and self.squares.of(target) is not None:  # (in a square, a ❤️ its readers read)
            return self.react(target, HEART, on)
        existing = self._mine("links", links_prefix(rel, target), type_)
        if on:
            if existing:
                return existing[0].id
            return self.repo.create(schema.like(target) if rel == "like" else schema.repost(target))
        with self.repo.batch():
            for e in existing:
                self.repo.delete(e.id)
        return None

    def like(self, target: bytes) -> bytes:
        return self._toggle("like", LIKE, target, True)

    def unlike(self, target: bytes):
        self._toggle("like", LIKE, target, False)

    def repost(self, target: bytes) -> bytes:
        return self._toggle("repost", REPOST, target, True)

    def unrepost(self, target: bytes):
        self._toggle("repost", REPOST, target, False)

    def delete(self, eid: bytes):
        if owner_of(eid) != self.me:
            raise ValueError("can only delete your own posts")
        cid = self.circle_posts.of(eid)
        if cid is not None:
            return self.circle_posts.delete(cid, eid)
        e = self.store.entity(eid)
        self._told_before(e)
        self.repo.delete(eid)
        self._in_square(room_of((e.record if e is not None else None) or {}), eid)

    # --- following ------------------------------------------------------------------------

    # --- the personal box: settings, follows, mutes ------------------------------------

    def _private(self):
        """Where settings, follows, mutes, labelers and drafts are
        kept (`Repo.mine_box`: the own box, which a hosted server's device
        reads, and not the box)."""
        return self.repo.mine_box(OWN_TYPES)

    def _box(self, type_: str) -> list[tuple[bytes, dict]]:
        """Own-box items of a type ([] on a device that holds neither key yet)."""
        box = self._private()
        if box is self.repo.box and self.repo.authority.box is None:
            return []
        try:
            return box.items(type_)
        except BoxError:
            return []

    def settings(self) -> dict:
        """Identity-wide settings, in the box (every device sees them)."""
        items = self._box(SETTINGS)
        got = items[-1][1] if items else {}
        try:
            synd = syndication.clean(got.get("syndication"))
        except ValueError:  # (a device that set it in a newer way: off here)
            synd = {}
        lk = got.get("look") if isinstance(got.get("look"), dict) else {}
        off = lk.get("features_off")
        return {"labeling": bool(got.get("labeling")),
                "syndication": synd,
                "look": {"defaults": look_mod.clean_hints(lk.get("defaults")),
                         "features_off": sorted({f for f in off if f in FEATURES}) if isinstance(off, list) else []}}

    # --- how things look (design C.H) -------------------------------------------------------

    def set_look(self, defaults: dict | None = None, features_off: list | None = None):
        """My site's look: hints for my own items that set none (`look.MICROBLOG`'s keys: the
        defaults layer), and render features to leave off (text.FEATURES: drawn as plain text).
        None: unchanged. Every page shows them, so a change re-renders the site."""
        was = self.settings()["look"]
        new = {"defaults": was["defaults"] if defaults is None else look_mod.check_hints(defaults),
               "features_off": was["features_off"] if features_off is None else sorted(set(features_off))}
        bad = set(new["features_off"]) - set(FEATURES)
        if bad:
            raise ValueError(f"unknown features: {', '.join(sorted(bad))}")
        self._set_setting(look=new)
        self._look_config(new)

    def _look_config(self, lk: dict):
        self.store.set_config("microblog.look_defaults", lk.get("defaults") or None)
        self.store.set_config("microblog.features_off", lk.get("features_off") or None)

    def reader_look(self) -> dict:
        """How I like to read, on this device only (the reader layer: over everyone's hints)."""
        return look_mod.clean_hints(self.store.state("microblog.reader_look"))

    def set_reader_look(self, hints: dict | None):
        self.store.set_state("microblog.reader_look", look_mod.check_hints(hints) if hints else None)

    HOME_ORDER = "microblog.home_order"  # (this device's: how Home is ordered within each page)
    EVERYONE_ORDER = "microblog.everyone_order"  # (and Everyone's: a preset)

    def everyone_order(self) -> dict:
        """How Everyone orders each page: {"preset", "weights"} (a preset of rank.PRESETS; the
        ones about the reader are about whoever reads it)."""
        name = (self.store.state(self.EVERYONE_ORDER) or {}).get("preset")
        name = name if name in rank.PRESETS else "latest"
        return {"preset": name, "weights": dict(rank.PRESETS[name][1])}

    def set_everyone_order(self, preset: str):
        if preset not in rank.PRESETS:
            raise ValueError("no such order")
        self.store.set_state(self.EVERYONE_ORDER, {"preset": preset})

    def home_order(self) -> dict:
        """How Home orders each page (design C.RK): {"preset": a name of rank.PRESETS, or
        "custom"; "weights": {axis: weight}} (no weights: newest first)."""
        st = self.store.state(self.HOME_ORDER) or {}
        if isinstance(st.get("milli"), dict):  # (kept in thousandths: the codec has no floats)
            try:
                return {"preset": "custom", "weights": rank.check_weights(
                    {k: v / 1000 for k, v in st["milli"].items() if isinstance(v, int)})}
            except ValueError:
                pass
        name = st.get("preset") if st.get("preset") in rank.PRESETS else "latest"
        return {"preset": name, "weights": dict(rank.PRESETS[name][1])}

    def set_home_order(self, preset: str | None = None, weights: dict | None = None):
        """Order Home by a preset, or by my own weights (each axis from -1 to 1)."""
        if weights is not None:
            self.store.set_state(self.HOME_ORDER, {"milli": {k: round(v * 1000) for k, v in
                                                             rank.check_weights(weights).items()}})
        elif preset in rank.PRESETS:
            self.store.set_state(self.HOME_ORDER, {"preset": preset})
        else:
            raise ValueError("no such order")

    RANK_READERS = 16  # (reference tables kept: one for each reader a shared store ranks for)

    def ranked(self, eids: list[bytes], weights: dict, reader: tuple[bytes, set] | None = None) -> list[bytes]:
        """One slice of posts, best first by `weights` (design C.RK), against the reference of
        the posts this store holds (rebuilt hourly). `reader`: (identity, whom they follow) when
        it isn't this store's own (the server's directory ranking Everyone for whoever reads)."""
        if not weights or not eids:
            return eids
        now = self.repo.clock()
        me, follows = reader if reader is not None else (self.me, set(self.following()))
        tables = self.__dict__.setdefault("_rank_tables", {})
        t = tables.get(me)
        if t is None or time.time() - t.built > rank.TABLE_TTL_S:
            if me not in tables and len(tables) >= self.RANK_READERS:
                tables.pop(next(iter(tables)))
            t = tables[me] = rank.build_table(self.store, me, follows, now)
        return rank.order(eids, weights, t, rank.Features(self.store, me, follows, now), self.store)

    def presentation(self, target: bytes) -> dict:
        """How I've said `target` shows on my pages (my presentation record's hints; {}: as its
        author wrote it)."""
        if self.circle_posts.of(target) is not None:
            got = self.circle_posts.presentation_of(target)
            return look_mod.clean_hints((got[2] if got else {}).get("hints"))
        old = self._mine("links", links_prefix("style", target), PRESENTATION)
        return look_mod.clean_hints(old[0].record.get("hints")) if old else {}

    def ranked_cards(self, cards: list[dict], weights: dict) -> list[dict]:
        """Cards, best first by `weights` (as `ranked`): those whose posts this store doesn't hold
        after, as they came."""
        if not weights or len(cards) < 2:
            return cards
        by: dict[bytes, dict] = {}
        for c in cards:
            try:
                by.setdefault(parse_object(c["id"]) if isinstance(c.get("id"), str) else c.get("id"), c)
            except ValueError:
                continue
        by.pop(None, None)
        out = [by[e] for e in self.ranked(list(by), weights)]
        seen = {id(c) for c in out}
        return out + [c for c in cards if id(c) not in seen]

    def present(self, target: bytes, hints: dict | None = None, images: list[dict] | None = None) -> bytes | None:
        """How `target` (mine or anyone's) shows on my pages, over its author's hints (the
        curator layer): hints, and a look for each image ([{"fit", "focus", "role"}], in order).
        Nothing given: back to the author's. Keeps one record per item. Returns its id, or None.
        A circle's post: the record is sealed in its circle, and how it shows in my app."""
        if self.circle_posts.of(target) is not None:  # (sealed in its circle: shown how I choose, to me)
            return self.circle_posts.present(target, schema.presentation(target, hints, images)
                                             if hints or images else None)
        old = [e for e in self._mine("links", links_prefix("style", target), PRESENTATION)]
        if not hints and not images:
            with self.repo.batch():
                for e in old:
                    self.repo.delete(e.id)
            self.engine.refresh()
            return None
        rec = schema.presentation(target, hints, images)
        if old:
            with self.repo.batch():
                for e in old[1:]:
                    self.repo.delete(e.id)
                self.repo.edit(old[0].id, rec)
                pid = old[0].id
        else:
            pid = self.repo.create(rec)
        self.engine.refresh()
        return pid

    # --- open-web syndication (optional, see `syndication`) ----------------------------------

    def set_syndication(self, websub: str | None = None, webmention: str | None = None,
                        mentions: bool = False, receive: str | None = None,
                        feed: str | None = None, token: str | None = None, display: str | None = None):
        """Turn the open-web pieces on or off (all off by default): a WebSub hub
        to ping, a webmention receiver to name, and sending webmentions to the
        pages new and edited posts link to or act on (`mentions`). `receive`: where replies that come back are read from
        ("own": this server's receiver, "webmention.io"; None: nowhere), with
        its jf2 `feed` and read `token` (`syndication.own_receiver`,
        `syndication.webmention_io` give all three with the receiver's address).
        `display`: which of the replies read my site shows: "choose" (those I choose,
        the default) or "all" (every one but those I hide)."""
        new = syndication.clean({"websub": websub, "webmention": webmention, "mentions": mentions,
                                 "receive": receive, "feed": feed, "token": token, "display": display})
        was = self.settings()["syndication"]
        if new.get("mentions") and not was.get("mentions"):
            self.store.set_state("syndication.sent_upto", self._newest_post_ms())  # (from now on, not the past)
            self.store.set_state(QUEUE, None)
        if new.get("feed") != was.get("feed"):  # (another receiver: read it from its start)
            self.store.set_state(fediverse.SINCE, None)
            self.store.set_state(fediverse.ITEMS, None)
        self._set_setting(syndication=new)
        self._syndication_config(new)
        if not new.get("receive") and was.get("receive"):  # (not read any more: what my site shows goes too)
            self.fediverse.unshow_all()

    def _syndication_config(self, s: dict):
        self.store.set_config("microblog.websub_hub", s.get("websub"))
        self.store.set_config("microblog.webmention", s.get("webmention"))
        # Bridgy Fed was dropped (it needs a site at a whole domain, and hosted sites live at a
        # path): a site that had it on loses its link the next time it opens (a page config:
        # every page re-renders once)
        self.store.set_config("microblog.bridgy", None)

    def _newest_post_ms(self) -> int:
        out = 0
        for t in WRITTEN:
            rows = self.store.range("time", *prefix_range(time_prefix(t)), owner=self.me, reverse=True, limit=1)
            e = self.store.entity(entity_of_key(rows[0][0])) if rows else None
            out = max(out, e.entry["m"] if e else 0)
        return out

    def _chose(self, on: bool | None, eid: bytes) -> bytes:
        """Keep what was chosen for a post's webmentions (None: nothing chosen, the setting decides)."""
        if on is not None and self.circle_posts.of(eid) is None:
            choice = dict(self.store.state(CHOICE) or {})
            choice.pop(eid.hex(), None)
            choice[eid.hex()] = bool(on)
            self.store.set_state(CHOICE, dict(list(choice.items())[-CHOICE_MAX:]))
        return eid

    def webmentions_for(self, eid: bytes | None = None) -> bool:
        """Whether the pages a post links to or acts on are told of it: as chosen when it was
        written, else as the settings say (also what a new post starts with: `eid` None)."""
        if eid is not None:
            chosen = (self.store.state(CHOICE) or {}).get(eid.hex())
            if chosen is not None:
                return bool(chosen)
        return bool(self.settings()["syndication"].get("mentions"))

    def _targets(self, record: dict, base: str) -> list[str]:
        """The pages elsewhere a post links to or acts on: those its webmentions go to."""
        web = web_of(record)
        links = syndication.links_in(str(record.get("text", "")))
        return [t for t in dict.fromkeys(([web["url"]] if web else []) + links) if not t.startswith(base)]

    def _told_before(self, e):
        """Before this device edits or deletes a public post of mine: the pages it links to now are
        kept with those told of it (SENT_TO), so they hear of the change even when another device
        sent the post (what each device sent is its own). Its page changing then sends it."""
        base = self.store.config("microblog.base_url")
        if (e is None or not e.live or not e.record or e.record.get("type") not in WRITTEN or not base
                or self.circle_posts.of(e.id) is not None or not self.webmentions_for(e.id)):
            return
        now = self._targets(e.record, base)
        if now:
            sent_to = dict(self.store.state(SENT_TO) or {})
            was = sent_to.pop(e.id.hex(), [])
            sent_to[e.id.hex()] = list(dict.fromkeys(was + now))
            self.store.set_state(SENT_TO, dict(list(sent_to.items())[-SENT_TO_MAX:]))

    def _answers(self, eid: bytes) -> str:
        """A digest of a post's replies (from here and from elsewhere): when it changes, the pages
        the post was sent to are sent it again (Salmention), so they can show the new reply too."""
        replies = self.engine.get("microblog.replies@1", eid) or []
        return hashlib.sha256(b"".join(sorted(replies))).hexdigest()[:16]

    def _note_for_syndication(self, changes: dict):
        """After a render: the post pages it wrote or removed, for `syndicate` to send
        (a new, edited or deleted post). Pages re-rendered for another reason
        (a reply came, the profile changed) are told apart there by the post's own time."""
        if not (self.settings()["syndication"].get("mentions") or self.store.state(CHOICE)
                or self.store.state(SENT_TO)):
            return
        paths = [p for p in changes if p.startswith("post/") and p.endswith(".html")]
        if not paths:
            return
        q = self.store.state(QUEUE) or {}
        for path in paths:
            q[path] = "live" if changes[path] is not None else "gone"
        if len(q) > QUEUE_MAX:  # (a whole site re-rendered: the newest keys are kept, old ones are sent already)
            q = dict(list(q.items())[-QUEUE_MAX:])
        self.store.set_state(QUEUE, q)

    def syndicate(self, log=None, spawn=None) -> dict:
        """After a publish: ping the hub if the feed changed, and send webmentions
        for public posts written or edited since the last ones sent, to the pages
        a post links to or acts on (`mentions`). Best effort: what fails is logged ({"pinged",
        "sent", "failed"}). O(posts changed).

        `spawn(fn)`: runs the network half (the hub's ping, each page's endpoint found and its
        webmention sent) elsewhere, so the account's thread never waits on other sites -- one
        run at a time; `out` isn't filled. What's to send is kept (SENDING) until it's been
        tried, so a restart sends it then; the hub counts as pinged once it answered."""
        import sys

        log = log or (lambda m: print(f"syndication: {m}", file=sys.stderr))
        out = {"pinged": False, "sent": 0, "failed": 0}
        job = getattr(self, "_syndicating", None)
        if job is not None:
            if not job["done"]:
                return out  # (one at a time: what's new goes with the next)
            self._syndicated(job)
        s = self.settings()["syndication"]
        base = self.store.config("microblog.base_url")
        choice, sent_to = self.store.state(CHOICE) or {}, dict(self.store.state(SENT_TO) or {})
        if not base or not (s or choice or sent_to):
            return out
        # (https to public addresses only, checked on the connection: a page can't make a server
        # post into its own network. A device that may reach its LAN says so: `private_ok`.)
        public = not getattr(self.fetcher, "private_ok", False)
        hub = digest = None
        if s.get("websub"):
            self.engine.refresh()
            digest = hashlib.sha256(self.engine.get("microblog.atom@1", None).encode()).hexdigest()
            if self.store.state("syndication.feed") != digest:
                hub = s["websub"]
        sends = list(self.store.state(SENDING) or [])  # ([a post's address, the pages it names]; kept till tried)
        if s.get("mentions") or choice or sent_to:
            upto = self.store.state("syndication.sent_upto", 0)
            answers = dict(self.store.state(ANSWERS) or {})
            live = []
            for path in self.store.state(QUEUE) or {}:
                try:
                    eid = parse_object(path[len("post/"):-len(".html")])
                except ValueError:
                    continue
                if owner_of(eid) != self.me:
                    continue
                e = self.store.entity(eid)
                if e is not None and e.live and e.record and e.record.get("type") in WRITTEN:
                    if e.entry["m"] > upto:
                        live.append(e)  # (new, or edited since it was sent)
                    elif eid.hex() in sent_to and self.webmentions_for(eid):  # (its page changed: a reply?)
                        got = self._answers(eid)
                        if answers.get(eid.hex(), got) != got:
                            sends.append([base + post_path(eid), sent_to[eid.hex()]])
                            self._delivered([(base + post_path(eid), t, "pending", "") for t in sent_to[eid.hex()]])
                        answers[eid.hex()] = got
                elif eid.hex() in sent_to:  # (deleted, its page gone: the pages told of it hear it's gone)
                    sends.append([base + post_path(eid), sent_to.pop(eid.hex())])
                    answers.pop(eid.hex(), None)
                    self._delivered([(base + post_path(eid), None, None, "")])
            for e in sorted(live, key=lambda e: e.entry["m"]):
                upto = max(upto, e.entry["m"])
                if not self.webmentions_for(e.id):
                    continue
                now = self._targets(e.record, base)
                to = list(dict.fromkeys(sent_to.pop(e.id.hex(), []) + now))  # (those it no longer links to too)
                if to:
                    sends.append([base + post_path(e.id), to])
                    self._delivered([(base + post_path(e.id), None, None, ""),  # (what it links to now)
                                     *((base + post_path(e.id), t, "pending", "") for t in now)])
                if now:
                    sent_to[e.id.hex()] = now
                    answers.pop(e.id.hex(), None)
                    answers[e.id.hex()] = self._answers(e.id)
            sends = sends[-SENDING_MAX:]
            self.store.set_state(SENDING, sends or None)
            self.store.set_state(SENT_TO, dict(list(sent_to.items())[-SENT_TO_MAX:]) or None)
            self.store.set_state(ANSWERS, dict(list(answers.items())[-ANSWERS_MAX:]) or None)
            self.store.set_state("syndication.sent_upto", upto)
            self.store.set_state(QUEUE, None)
        if not hub and not sends:
            return out
        job = {"done": False, "digest": None, "tried": 0, "results": []}

        def network():
            try:
                if hub:
                    try:
                        syndication.ping_hub(hub, [base + "feed.xml", base + "feed.json"], public)
                        out["pinged"], job["digest"] = True, digest
                    except FetchError as e:
                        log(f"hub: {e}")
                for source, targets in sends:
                    for target in targets:
                        try:
                            endpoint = syndication.ENDPOINTS.endpoint(target, public, limited=False)
                            if not endpoint:
                                job["results"].append((source, target, "none", ""))
                                continue
                            syndication.send(source, target, endpoint, public)
                            out["sent"] += 1
                            job["results"].append((source, target, "sent", ""))
                        except FetchError as ex:  # (tried: not again, as ever)
                            out["failed"] += 1
                            job["results"].append((source, target, "failed", str(ex)[:200]))
                            log(f"webmention to {target}: {ex}")
                    job["tried"] += 1
            finally:
                job["done"] = True

        if spawn is None:
            network()
            self._syndicated(job)
        else:
            self._syndicating = job
            spawn(network)
        return out

    def _syndicated(self, job: dict):
        """(The account's thread.) What a finished run did, kept: the feed the hub was told of,
        and the sends it tried taken off SENDING."""
        self._syndicating = None
        self._delivered(job["results"])
        if job["digest"]:
            self.store.set_state("syndication.feed", job["digest"])
        if job["tried"]:
            self.store.set_state(SENDING, (self.store.state(SENDING) or [])[job["tried"]:] or None)

    def _delivered(self, results):
        """Keep how sending went ([(post's address, page, "pending" | "sent" | "none" | "failed",
        why)]; a page of None: forget the post), for `delivery`. Only the pages a post links to
        are kept ("pending" when it's queued): a page told that it no longer does isn't shown."""
        if not results:
            return
        kept = dict(self.store.state(DELIVERY) or {})
        for source, target, how, why in results:
            if target is None:
                kept.pop(source, None)
                continue
            got = dict(kept.pop(source, {}))
            if how == "pending" or target in got:
                got[target] = [how, why]
            if got:
                kept[source] = got
        self.store.set_state(DELIVERY, dict(list(kept.items())[-DELIVERY_MAX:]) or None)

    def delivery(self, eid: bytes) -> dict[str, tuple[str, str]]:
        """How this device's webmentions for a post of mine went: {page: (how, why)}, how being
        "pending" (not tried yet), "sent" (its site took it), "none" (it takes no webmentions)
        or "failed" (why). {}: none sent from here."""
        base = self.store.config("microblog.base_url")
        if not base:
            return {}
        source = base + post_path(eid)
        out = {t: (v[0], v[1]) for t, v in ((self.store.state(DELIVERY) or {}).get(source) or {}).items()}
        job = getattr(self, "_syndicating", None)  # (a run still going, or done and not yet kept)
        for src, target, how, why in list((job or {}).get("results") or ()):
            if src == source and target in out:
                out[target] = (how, why)
        return out

    def set_labeling(self, on: bool):
        """Offer a Label action on others' posts and accounts (I'm a labeler)."""
        self._set_setting(labeling=bool(on))

    def _set_setting(self, **kw):
        items = self._box(SETTINGS)
        new = {**(items[-1][1] if items else {}), **kw, "type": SETTINGS}  # (keeping what others set)
        if items:
            self._private().edit(items[-1][0], new)
        else:
            self._private().put(new)

    def following(self, public: bool | None = None) -> dict[bytes, list[str]]:
        """Accounts I follow -> locations (the core's: `coulomb.follows`)."""
        return self.host.follows.following(public)

    def follow_of(self, iid: bytes) -> tuple[list[str], bool] | None:
        """Whether I follow `iid`: (locations, public), or None (`coulomb.follows`; one account's
        records, not the whole list)."""
        return self.host.follows.of_one(iid)

    def follow(self, iid: bytes, location: str, recent_days: int | None = None, public: bool | None = None):
        """Follow `iid` at `location` (`coulomb.follows`), reading `recent_days` of their posts
        (None: as this device keeps followed sites, `coulomb.keep`)."""
        if iid == self.me:
            raise ValueError("that's you")
        self.store.set_state("microblog.window:" + iid.hex(), recent_days)
        self.host.follows.follow(iid, location, public)
        self._note_location(iid, location if location.endswith("/") else location + "/")

    def unfollow(self, iid: bytes):
        self.host.follows.unfollow(iid)

    def set_public_follows(self, on: bool):
        """"Publish who I follow" (`coulomb.follows.Follows.set_public`)."""
        self.host.follows.set_public(on)

    # --- hiding (design C.AP.9): the curator layer's "hidden" hint ------------------------------
    #
    # A hide is a presentation record of mine about the item (`present`): {"hidden": true}, or
    # "all" on an author's address (everything from them). Public, like every presentation:
    # my pages leave the item out, and anyone reading my records can see that I did. The
    # same record kept in the box instead hides it in my app only (`public=False`).

    def hidden_marks(self) -> dict:
        """What I hid: {target (an entity id, or an address): {"value": True | "all", "public"}}
        (public: a presentation record of mine; else in the box, my app only)."""
        out: dict = {}
        rows = [(True, self.store.entity(entity_of_key(k)))
                for k, _ in self.store.range("time", *prefix_range(time_prefix(PRESENTATION)), owner=self.me)]
        rows += [(False, SimpleNamespace(live=True, record=r)) for _, r in self._box(PRESENTATION)]
        rows += [(cid, SimpleNamespace(live=True, record=r)) for _, cid, r in self.circle_posts.mine_presented()]
        for public, e in rows:
            if e is None or not e.live or not e.record:
                continue
            v = look_mod.clean_hints(e.record.get("hints")).get("hidden")
            target = next(iter(link_targets(e.record, "style")), None)
            if v in (True, "all") and isinstance(target, (bytes, str)) and target not in out:
                out[target] = {"value": v, "public": bool(public), **({"circle": public} if isinstance(public, bytes)
                                                                       else {})}
        return out

    def set_hidden(self, target, value=True, public: bool = True):
        """Hide `target` (an entity, or an address elsewhere) on my pages (`public`) or in my app
        only; `value`: True, or "all" (an author's address: everything from them); None shows
        it again, wherever it was hidden. Other presentation hints about it are kept."""
        if value not in (True, "all", None):
            raise ValueError("hidden is true or all")
        for pub in (True, False):
            if pub != public and value is not None:
                continue
            old = self._presentation_of(target, pub)
            hints = dict(look_mod.clean_hints(old[1].get("hints"))) if old else {}
            if value is None:
                hints.pop("hidden", None)
            else:
                hints["hidden"] = value
            embs = old[1].get("embeds_look") if old else None
            rec = schema.presentation(target, hints or None, embs or None)
            if pub and isinstance(target, bytes) and self.circle_posts.of(target) is not None:
                if old or hints:  # (a circle's: sealed in it, as `present` keeps it)
                    self.circle_posts.present(target, rec if hints or embs else None)
                continue
            if old and not hints and not embs:
                (self.repo.delete if pub else self._private().delete)(old[0])
            elif old:
                (self.repo.edit if pub else self._private().edit)(old[0], rec)
            elif hints:
                if pub:
                    self.repo.create(rec)
                else:
                    self._private().put(rec)
        self.engine.refresh()

    def _presentation_of(self, target, public: bool) -> tuple[bytes, dict] | None:
        if public and isinstance(target, bytes) and self.circle_posts.of(target) is not None:
            got = self.circle_posts.presentation_of(target)
            return (got[0], got[2]) if got else None
        if public:
            got = self._mine("links", links_prefix("style", target), PRESENTATION)
            return (got[0].id, got[0].record) if got else None
        return next(((eid, r) for eid, r in self._box(PRESENTATION) if target in link_targets(r, "style")), None)

    def hide_reply(self, reply: bytes, on: bool = True, public: bool = True):
        """Hide someone's reply to one of my posts: left out with the replies under it, its
        count included, on my site and in my app (`public`), or in my app only. It isn't
        deleted: it's theirs. `on=False` shows it again. Under a circle's post, `public` seals
        the hide in the circle: every member's app leaves the reply out (the circle's feed is
        where they read my posts, as my site is for public ones), and only members can tell."""
        if on:
            rec = self._written(reply)
            parent = first_oid(rec, "reply") if rec else None
            if parent is None or owner_of(parent) != self.me or owner_of(reply) == self.me:
                raise ValueError("only others' replies to my posts can be hidden")
        self.set_hidden(reply, True if on else None, public)

    def _written(self, eid: bytes) -> dict | None:
        """A record I can read: sealed to a circle I'm in (opened), or held in the clear."""
        got = self.repo.circles.find(eid)
        if got is not None:
            return got[1]["inner"]
        e = self.store.entity(eid)
        return e.record if e is not None and e.live and e.record else None

    def _app_hidden(self) -> set:
        """Entities hidden in my app only (the box): my pages show them, my app doesn't."""
        out = set()
        for _, r in self._box(PRESENTATION):  # (the box alone: no need to read every presentation record)
            t = next(iter(link_targets(r, "style")), None)
            if isinstance(t, bytes) and look_mod.clean_hints(r.get("hints")).get("hidden") in (True, "all"):
                out.add(t)
        return out

    def hidden_replies(self, public_only: bool = False) -> dict[bytes, list[bytes]]:
        """{my post: the replies to it I hid} (`public_only`: those my pages leave out)."""
        out: dict[bytes, list] = {}
        for t, m in self.hidden_marks().items():
            if isinstance(t, bytes) and (m["public"] or not public_only):
                rec = self._written(t)
                parent = first_oid(rec, "reply") if rec else None
                if parent is not None and owner_of(parent) == self.me:
                    out.setdefault(parent, []).append(t)
        return {k: sorted(v) for k, v in out.items()}

    def mute(self, iid: bytes, on: bool = True):
        """Hide an account's posts from Home and its notifications (private)."""
        cur = [eid for eid, r in self._box(MUTE) if r.get("who") == iid]
        if on and not cur:
            self._private().put({"type": MUTE, "who": iid})
        elif not on:
            for eid in cur:
                self._private().delete(eid)

    def labelers(self) -> dict[bytes, dict]:
        """{labeler: {"locations", "actions": {value: action}}} whose labels I
        apply (private, in the box). Unlisted values use DEFAULT_ACTIONS."""
        out = {}
        for _, r in self._box(LABELER):
            if isinstance(r.get("who"), bytes):
                out[r["who"]] = {"locations": list(r.get("locations") or []), "actions": dict(r.get("actions") or {})}
        return out

    def set_labeler(self, iid: bytes, location: str | None = None, actions: dict | None = None, on: bool = True):
        """Apply `iid`'s labels (reading them from `location`), with `actions`
        {value: hide|warn|blur|show} over the defaults; on=False stops."""
        from coulomb.aggregate import ACTIONS

        if iid == self.me:
            raise ValueError("that's you")
        cur = [(b, r) for b, r in self._box(LABELER) if r.get("who") == iid]
        if not on:
            for b, _ in cur:
                self._private().delete(b)
            return
        acts = {str(k): v for k, v in (actions or {}).items() if v in ACTIONS}
        if cur:
            r = cur[-1][1]
            self._private().edit(cur[-1][0], {**r, "locations": [location] if location else r.get("locations", []),
                                           "actions": {**(r.get("actions") or {}), **acts}})
        else:
            if not location:
                raise ValueError("where does the labeler publish?")
            self._private().put({"type": LABELER, "who": iid, "locations": [location if location.endswith("/")
                                                                            else location + "/"], "actions": acts})

    def labels(self, eid: bytes) -> list[dict]:
        """[{"value", "by", "action"}] on a post or its author, from my labelers."""
        from coulomb.aggregate import DEFAULT_ACTIONS, labels_for

        mine = self.labelers()
        if not mine:
            return []
        out = []
        for subject in (eid, owner_of(eid)):
            for value, who in labels_for(self.store, subject, set(mine)).items():
                for w in who:
                    act = mine[w]["actions"].get(value) or DEFAULT_ACTIONS.get(value, "show")
                    out.append({"value": value, "by": identity_text(w), "action": act})
        return out

    def report(self, subject: bytes, reason: str, note: str | None = None, to=None) -> list[bytes]:
        """Report a post or an identity to `to` (default: my labelers),
        encrypted through the inbox (C.A.6). Returns the message ids."""
        from coulomb.aggregate import report

        rec = report(subject, reason, note)
        to = list(to) if to is not None else list(self.labelers())
        if not to:
            raise ValueError("nobody to report to: add a labeler first")
        unread = [who for who in to if self.repo.dm.authority(who) is None]
        if unread:  # (a labeler just added: read it first, for its keys)
            from coulomb.sync import sync_source

            self.subscribe()
            for who in unread:
                if who in subscriptions(self.store):
                    sync_source(self.store, who, self._fetcher())
        return [self.repo.dm.send(who, rec) for who in to]

    def label(self, subject: bytes, value: str, on: bool = True, note: str | None = None) -> bytes | None:
        """Publish a label (I'm a labeler for whoever applies my labels);
        on=False withdraws it (a deletion: readers drop it at their next sync)."""
        from coulomb.aggregate import LABEL, label

        mine = [e for e in self._mine("links", links_prefix("label", subject), LABEL)
                if (e.record or {}).get("subject") == subject and (e.record or {}).get("value") == value]
        if not on:
            with self.repo.batch():
                for e in mine:
                    self.repo.delete(e.id)
            return None
        live = next((e.id for e in mine if not e.record.get("neg")), None)
        return live or self.repo.create(label(subject, value, False, note))

    def my_labels(self, subject: bytes) -> list[str]:
        """The label values I have on `subject`."""
        from coulomb.aggregate import labels_for

        return sorted(labels_for(self.store, subject, {self.me}))

    def muted(self) -> set[bytes]:
        return {r["who"] for _, r in self._box(MUTE) if isinstance(r.get("who"), bytes)}

    def save_draft(self, text: str, reply_to: bytes | None = None, quote: bytes | None = None,
                   draft: bytes | None = None, link: str | None = None, link_as: str = "quote",
                   circle: bytes | None = None) -> bytes:
        """Save (or update `draft`) an unpublished post in the box: every
        device of mine sees it, nobody else does. Images aren't kept; the page a
        link post is about (`link`, and whether it quotes or replies to it) is, and so is the
        circle it's for (`circle`: posting it goes there, never out in public)."""
        rec = {"type": DRAFT, "text": text[:10000]}
        if circle is not None:
            if circle not in {c["cid"] for c in self.circle_posts.joined()}:
                raise ValueError("not a circle you're in")
            rec["circle"] = circle
        if link:
            url = syndication.canonical_url(link)
            if url is None or link_as not in ("quote", "reply"):
                raise ValueError("a link post quotes or replies to a page, by its http(s) address")
            rec["link"], rec["link_as"] = url, link_as
        if reply_to is not None:
            rec["reply_to"] = reply_to
        if quote is not None:
            rec["quote"] = quote
        if draft is not None:
            self._private().edit(draft, rec)
            return draft
        return self._private().put(rec)

    def drafts(self) -> list[tuple[bytes, dict]]:
        """[(draft id, {"text", "reply_to"?, "quote"?, "link"?, "link_as"?, "circle"?})], newest first."""
        return list(reversed(self._box(DRAFT)))

    def delete_draft(self, draft: bytes):
        if any(d == draft for d, _ in self._box(DRAFT)):
            self._private().delete(draft)

    def selections(self, iid: bytes) -> list[Selection]:
        days = self.store.state("microblog.window:" + iid.hex())
        if days is None:
            days = keep.limit(self.store, KEPT.name)["days"]  # (what this device keeps of followed sites)
        if days is None:
            return [ALL]
        if iid in self.labelers():
            return self._windowed(iid, days) + [Selection("links", links_prefix("label"))]
        return self._windowed(iid, days)

    def _windowed(self, iid: bytes, days: int) -> list[Selection]:
        # day-aligned so the selection (and thus a re-walk) changes at most daily
        since = max(0, (self.repo.clock() - days * DAY_MS) // DAY_MS * DAY_MS)
        sels = [Selection("time", time_prefix(t), ckey(t, since)) for t in (*WRITTEN, REPOST)]
        sels += [Selection("time", time_prefix(PROFILE)), Selection("time", time_prefix(SITE))]
        sels += [Selection("links", links_prefix(rel, self.me)) for rel in NOTIFY_RELS]
        return sels

    def own_selections(self, days: int = 90) -> list[Selection]:
        """What a device starting from a checkpoint (shallow) reads of its own
        identity, so its views of the site aren't empty: the last `days` of
        posts and reposts, and the profile. Older pages show what it holds.
        The personal box and the keyrings come whole (C.B.5: they're small)."""
        since = max(0, (self.repo.clock() - days * DAY_MS) // DAY_MS * DAY_MS)
        sels = [Selection("time", time_prefix(t), ckey(t, since)) for t in (*WRITTEN, REPOST)]
        return sels + [Selection("time", time_prefix(PROFILE)), Selection("time", time_prefix(SITE)),
                       *self.repo.private_selections()]

    # --- what's read (C.X.4: one reader among the host's parts) ----------------------------

    @property
    def fetcher(self) -> Fetcher:
        return self.host.fetcher

    @property
    def aggregator(self) -> dict | None:
        return self.host.aggregator

    def _fetcher(self, fetcher: Fetcher | None = None) -> Fetcher:
        return self.host.reader(fetcher)

    def subscribe(self) -> set[bytes]:
        return self.host.subscribe()

    def sync(self, fetcher: Fetcher | None = None, only=None) -> dict:
        """(The host's: what every part reads.)"""
        return self.host.sync(fetcher, only)

    def publish(self, target) -> dict:
        """(The host's: every part's files, then the repository.)"""
        return self.host.publish(target)

    def wants(self) -> dict[bytes, Want]:
        """The labelers whose labels I apply (whom I follow is the core's: `coulomb.follows`)."""
        follows = self.following()
        self._follows = set(follows)
        out = {}
        for iid, v in self.labelers().items():
            if iid not in follows and iid != self.me:
                out[iid] = Want(v["locations"], [Selection("time", time_prefix(PROFILE)),
                                                 Selection("links", links_prefix("label"))])
        return out

    def of(self, iid: bytes) -> list[Selection]:
        """Of someone followed: their posts (`selections`); of anyone else
        read: their profile (their name)."""
        follows = getattr(self, "_follows", None)
        if follows is None:
            follows = self._follows = set(self.following())
        return self.selections(iid) if iid in follows else [Selection("time", time_prefix(PROFILE))]

    def upkeep(self):
        for iid, locs in self.following().items():
            self._note_location(iid, (locs or [None])[0])
        for k, _ in self.store.range("time", *prefix_range(time_prefix(ROOM))):  # (squares' owners: their pages)
            rid = entity_of_key(k)
            if owner_of(rid) != self.me and self.squares.room(rid) is not None:
                self._note_location(owner_of(rid), None)
        rooms = self._rooms()  # (the people in the squares my site shows: their pages, their pictures)
        for rid in (self.squares_shown() if rooms is not None else ()):
            if rid in rooms.reading():
                for iid, locs in rooms.people(rid).items():
                    if iid != self.me:
                        self._note_location(iid, (list(locs) or [None])[0])

    def more_replies(self, eid: bytes, known=(), muted=(), n: int = 20) -> list[dict]:
        """Replies to `eid` from people not followed, as the aggregator's query
        service points to them: each one looked up at its author's site and
        verified, never imported (so never on my published pages). Cards are
        kept for a few minutes."""
        import time

        agg = self.aggregator or {}
        if not agg.get("query"):
            return []
        hit = self._more_cache.get(eid)
        if hit is not None and time.monotonic() - hit[0] < MORE_TTL_S:
            cards = hit[1]
        else:
            from coulomb.services import ServiceError, call
            from coulomb.transport import FetchError

            try:
                got = call(agg["net"], agg["query"], "replies", {"target": eid, "n": n})
            except (ServiceError, FetchError, OSError, ValueError):
                return []
            cards = []
            for item in got.get("items") or []:
                rid, owner = item.get("entity"), item.get("owner")
                if not (isinstance(rid, bytes) and isinstance(owner, bytes)) or owner_of(rid) != owner:
                    continue
                if self.store.entity(rid) is not None:
                    continue  # (held: already in the thread)
                locs = [u for u in item.get("locations") or [] if isinstance(u, str)]
                c = self.stranger_card(rid, locs, reply_to=eid)
                if c is not None:
                    cards.append(c)
            cards.sort(key=lambda c: (c["created"], c["id"]))
            self._more_cache[eid] = (time.monotonic(), cards)
        known = {object_text(k) if isinstance(k, bytes) else k for k in known}
        muted = {identity_text(m) for m in muted}
        return [c for c in cards if c["id"] not in known and c["owner"] not in muted]

    LINK_RELS = ("quote", "reply", "repost")  # (posts about a page elsewhere that the link page lists)

    def about_link(self, url: str, n: int = 50, everyone: bool = False, viewer: bytes | None = None,
                   muted: set | None = None, circle: bytes | None = None) -> list[dict]:
        """Cards of posts about a page elsewhere (that quote, reply to or repost it: design
        C.LK), newest first: those held here (mine and those followed: one range read per
        relation in the `links` index), or (`everyone`) those the aggregator points to, each
        looked up and checked to name that page. Muted people's are left out. `viewer`,
        `muted`: whose cards these are, when not this identity's (the server's directory).
        `circle`: that circle's posts about it instead (its members', read from the circle)."""
        targets = {syndication.canonical_url(url), syndication.web_url(url)} - {None}
        canon = syndication.canonical_url(url)
        if not targets:
            return []
        muted, out = self.muted() if muted is None else muted, {}
        if circle is not None:
            cp = self.circle_posts
            idx = cp.index()
            if circle not in idx["names"]:
                raise ValueError("not a circle you're in")
            return [cp.card(eid, idx, viewer=viewer) for eid in cp.about_link(idx, circle, targets,
                                                                              self.LINK_RELS, n, muted)]
        if not everyone:
            for what in self.LINK_RELS:
                for t in targets:
                    for k, _ in self.store.range("links", *prefix_range(links_prefix(schema.WEB_RELS[what], t))):
                        eid = entity_of_key(k)
                        e = self.store.entity(eid)
                        if e and e.live and (e.record or {}).get("type") in WRITTEN and owner_of(eid) not in muted:
                            out[eid] = e.created or 0
            top = sorted(out, key=lambda eid: (out[eid], eid), reverse=True)[:n]
            return [self.card(eid, viewer=viewer) for eid in top]
        cards: dict[str, dict] = {}
        for what in self.LINK_RELS:
            for t in targets:
                got, _ = self._query_cards("linked", {"rel": schema.WEB_RELS[what], "target": t}, n, None)
                for c in got:
                    web = c.get("web") or {}
                    if c.get("state") == "ok" and web.get("rel") == what and \
                            syndication.canonical_url(web.get("url")) == canon:  # (what the author signed)
                        cards[c["id"]] = c
        return sorted(cards.values(), key=lambda c: (c.get("created") or 0, c["id"]), reverse=True)[:n]

    def stranger_name(self, owner: bytes, locs=()) -> str:
        """Someone's name: theirs if I hold their profile, else from the
        aggregator (their profile, looked up and verified; kept a while)."""
        import time

        held = self.name(owner)
        if not held.startswith("c1i"):
            return self.host.shown(owner, held)
        hit = self.lookups.names.get(owner)
        if hit is not None and time.monotonic() - hit[1] < MORE_TTL_S:
            return self.host.shown(owner, hit[0]) if hit[0] else self.shown_name(owner, held)
        name = None
        agg = self.aggregator or {}
        if agg.get("query"):
            from coulomb.services import ServiceError, call
            from coulomb.sync import LIVE, lookup
            from coulomb.transport import FetchError

            try:
                got = call(agg["net"], agg["query"], "author", {"iid": owner, "type": PROFILE, "n": 1})
                items = got.get("items") or []
                if items and isinstance(items[0].get("entity"), bytes) and owner_of(items[0]["entity"]) == owner:
                    r = lookup(self.store, items[0]["entity"], self._fetcher(), list(locs), self.lookups)
                    if r.status == LIVE and isinstance(r.record, dict) and r.record.get("type") == PROFILE:
                        name = str(r.record.get("name") or "")[:100] or None
            except (ServiceError, FetchError, OSError, ValueError):
                pass
        self.lookups.names[owner] = (name, time.monotonic())
        return self.host.shown(owner, name) if name else self.shown_name(owner, held)

    def everyone(self, n: int = 50, before: bytes | None = None) -> tuple[list[dict], bytes | None]:
        """Posts across the aggregator's set, newest first: ([card], the
        cursor for older). Cards of people I hold are mine; the rest are
        looked up and verified (never imported)."""
        return self._query_cards("timeline", {"type": POST}, n, before)

    def posts_of(self, iid: bytes, n: int = 50, before: bytes | None = None) -> tuple[list[dict], bytes | None]:
        """Someone's posts through the aggregator (see `everyone`)."""
        return self._query_cards("author", {"iid": iid}, n, before)

    def search(self, q: str, n: int = 50, before: list | None = None) -> tuple[list[dict], list | None]:
        """Posts with every word of `q`, across the aggregator's set (if it
        searches), newest first: ([card], the cursor for older)."""
        if not (self.aggregator or {}).get("search") or not q.strip():
            return [], None
        return self._query_cards("search", {"q": q}, n, before)

    def _query_cards(self, op: str, args: dict, n: int, before) -> tuple[list[dict], bytes | None]:
        agg = self.aggregator or {}
        if not agg.get("query"):
            return [], None
        from coulomb.services import ServiceError, call
        from coulomb.transport import FetchError

        try:
            got = call(agg["net"], agg["query"], op, {**args, "n": n, **({"before": before} if before else {})})
        except (ServiceError, FetchError, OSError, ValueError):
            return [], None
        muted, out = self.muted(), []
        for item in got.get("items") or []:
            eid, owner = item.get("entity"), item.get("owner")
            if not (isinstance(eid, bytes) and isinstance(owner, bytes)) or owner_of(eid) != owner or owner in muted:
                continue
            held = self.store.entity(eid)
            c = self.card(eid) if held is not None and held.live else \
                self.stranger_card(eid, [u for u in item.get("locations") or [] if isinstance(u, str)])
            if c is not None:
                out.append(c)
        nxt = got.get("next")
        return out, nxt if isinstance(nxt, (bytes, list)) else None

    def stranger_card(self, eid: bytes, locs=(), reply_to: bytes | None = None) -> dict | None:
        """A card for a post this device doesn't hold, looked up at its
        author's site and verified (see `card`); None if it isn't there, or
        (`reply_to`) doesn't reply to that post."""
        from coulomb.sync import LIVE, lookup

        owner = owner_of(eid)
        locs = list(locs) or self._stranger_locs.get(owner, [])
        r = lookup(self.store, eid, self._fetcher(), locs, self.lookups)
        rec = r.record if r.status == LIVE and isinstance(r.record, dict) else None
        if rec is None or rec.get("type") not in WRITTEN:
            return None
        if reply_to is not None and reply_to not in link_targets(rec, "reply"):
            return None  # (the pointer has to match what the author signed)
        if locs:
            self._stranger_locs[owner] = locs
        parent = first_oid(rec, "reply")
        text = str(rec.get("text", ""))
        liked = bool(self._mine("links", links_prefix("like", eid), LIKE))
        card = {"id": object_text(eid), "owner": identity_text(owner), "state": "ok", "mine": False,
                "url": locs[0] + post_path(eid) if locs else None, **look_mod.written_fields(rec),
                "features": self.engine.get("microblog.features@1"),
                "look": look_mod.card_look(rec, False, reader=self.reader_look()),
                "name": self.stranger_name(owner, locs), "created": r.entry.get("c") or 0, "avatar": None,
                "edited": False, "text": text, "tags": schema.tags_in(text),
                "at": {h: identity_text(i) for h, i in at_map(rec).items()},
                "squares": {k: [object_text(r), site] for k, (r, site) in square_refs.of(rec).items()},
                "reply_name": None, "reply_to": object_text(parent) if parent else None,
                "embeds": [{**look_mod.embed_fields(m), "id": object_text(m["id"]), "held": False}
                           for m in rec.get("embeds") or [] if isinstance(m, dict) and isinstance(m.get("id"), bytes)
                           and owner_of(m["id"]) == owner][:media.ARTICLE_IMAGES],
                "quote": None, "web": web_of(rec), "counts": self.engine.get("microblog.counts@1", eid), "thread": 0,
                "liked": liked,
                "my_reactions": sorted({(e.record or {}).get("key") for e in
                                        self._mine("links", links_prefix("react", eid), REACT)} - {None}
                                       | ({HEART} if liked else set())),
                "reposted": bool(self._mine("links", links_prefix("repost", eid), REPOST)), "stranger": True}
        self._moderate(card, eid)
        return card

    def _site_of(self, iid: bytes) -> str | None:
        """Someone's site: as noted, else as their identity says (held once anything of theirs is)."""
        loc = self.engine.get("microblog.location@1", iid)
        if loc:
            return loc
        env = self.store.envelope(iid)
        return next((u for u in (env["auth"]["locations"] if env else []) if u.startswith(("https://", "http://"))),
                    None)

    def _note_location(self, iid: bytes, fallback: str | None):
        """Where links to `iid`'s posts point: its own canonical location once
        we've verified its identity, else where we followed it."""
        env = self.store.envelope(iid)
        locs = env["auth"]["locations"] if env else []
        loc = next((u for u in locs if u.startswith("https://")), fallback)
        key = "microblog.location:" + iid.hex()
        if loc and self.store.config(key) != loc:
            self.store.set_config(key, loc)

    # --- reading --------------------------------------------------------------------------

    def timeline(self, n: int = 50) -> list[Entity]:
        """Newest posts and reposts from me and everyone I follow."""
        rows = []
        for t in (*WRITTEN, REPOST):
            rows += [(k[len(time_prefix(t)):], entity_of_key(k))
                     for k, _ in self.store.range("time", *prefix_range(time_prefix(t)), reverse=True, limit=n)]
        rows.sort(reverse=True)
        out, muted = [], self.muted()
        for _, eid in rows[:n]:
            e = self.store.entity(eid)
            if e and e.live and owner_of(eid) not in muted:
                out.append(e)
        return out

    def home_page(self, n: int = 50, before: bytes | None = None) -> tuple[list[bytes], bytes | None]:
        """A page of Home (posts and reposts from me and everyone synced, and the articles of
        those who keep them among their posts), newest first, older than `before`; and where
        the next older page starts (None: no more). Cut at a (created, owner, digest) key."""
        rows = []
        shown = self._home_keeps()
        for t in (POST, REPOST):
            rows += self._newest(t, n + 1, before, shown)
        rows.sort(reverse=True)
        self.engine.refresh()
        among: dict[bytes, bool] = {}

        def keep(eid):
            o = owner_of(eid)
            if o not in among:
                among[o] = self.engine.get("microblog.site-prefs@1", o)["articles_in_posts"]
            return among[o] and shown(eid)
        # (no older than the page's last post: an article past it can't be on this page)
        rows += self._newest(ARTICLE, n + 1, before, keep, rows[n][0] if len(rows) > n else None)
        rows.sort(reverse=True)
        return [eid for _, eid in rows[:n]], rows[n - 1][0] if len(rows) > n else None

    def articles_page(self, n: int = 50, before: bytes | None = None) -> tuple[list[bytes], bytes | None]:
        """A page of everyone's articles (mine and those synced), as `home_page`."""
        rows = self._newest(ARTICLE, n + 1, before, self._home_keeps())
        return [eid for _, eid in rows[:n]], rows[n - 1][0] if len(rows) > n else None

    def _home_keeps(self):
        """What Home keeps of what's held: not the posts in squares (design C.SQ) of people I
        don't follow, read only because they're in a square I'm in (those stay in the square)."""
        follows = set(self.following()) | {self.me}

        def keep(eid):
            if owner_of(eid) in follows:
                return True
            e = self.store.entity(eid)
            return room_of((e.record if e is not None else None) or {}) is None
        return keep

    def _newest(self, t: str, n: int, before: bytes | None, keep=None,
                after: bytes | None = None) -> list[tuple[bytes, bytes]]:
        """The newest n [(sort key, entity)] of type t older than `before` and newer than
        `after` (those `keep` keeps)."""
        prefix = time_prefix(t)
        lo, hi = prefix_range(prefix)
        lo = prefix + after if after is not None else lo
        hi = prefix + before if before is not None else hi
        out = []
        while len(out) < n:
            got = self.store.range("time", lo, hi, reverse=True, limit=n)
            out += [(k[len(prefix):], entity_of_key(k)) for k, _ in got
                    if keep is None or keep(entity_of_key(k))]
            if len(got) < n:
                break
            hi = got[-1][0]
        return out[:n]

    def notifications(self, n: int | None = 50, before: tuple[int, bytes] | None = None) -> list[Notification]:
        """Others' replies, quotes, mentions, likes, reposts and follows that
        target me or my posts, newest first; older than `before` ((created,
        entity id): where the previous page ended)."""
        out, muted = [], self.muted()
        hidden = {x for v in self.hidden_replies().values() for x in v}
        for rel in NOTIFY_RELS:
            for k, _ in self.store.range("links", *prefix_range(links_prefix(rel, self.me))):
                eid = entity_of_key(k)
                if owner_of(eid) == self.me or owner_of(eid) in muted or eid in hidden:
                    continue
                e = self.store.entity(eid)
                if rel == "mention" and e is not None and (e.record or {}).get("type") not in WRITTEN:
                    continue  # (another part's records that mention me: that part's to tell)
                if e is not None and room_of(e.record or {}) is not None and self.squares.moderated(eid, e.record):
                    continue  # (left out by a square's team: hidden, or its author banned)
                if e and e.live and (before is None or (e.created or 0, eid) < before):
                    tgt = next((t for t in link_targets(e.record, rel)
                                if isinstance(t, bytes) and t[:len(self.me)] == self.me), self.me)
                    out.append(Notification(rel, e, tgt))
        if self.circle_posts.joined():  # (and in my circles: sealed, so not in the links index)
            cp = self.circle_posts
            idx = cp.index()
            for v in cp.notes(idx, self.me):
                if owner_of(v["id"]) in muted or (before is not None and (v["created"] or 0, v["id"]) >= before):
                    continue
                x = self.repo.items.get(v["id"], CIRCLE_APP)
                if x is None:
                    continue
                e = SimpleNamespace(id=v["id"], created=v["created"] or 0, record=x["inner"], live=True,
                                    circle=v["cid"])
                out.append(Notification(v["rel"], e, v["target"]))
        out.sort(key=lambda x: (x.entity.created or 0, x.entity.id), reverse=True)
        return out if n is None else out[:n]

    SEEN = "microblog.notifications_seen"  # (this device's: when its notifications were last looked at)

    def unseen(self) -> int:
        """How many notifications arrived since they were last looked at
        (`mark_seen`), by when they were made."""
        seen = self.store.state(self.SEEN, 0)
        return sum(1 for x in self.notifications(None) if (x.entity.created or 0) > seen)

    def mark_seen(self):
        self.store.set_state(self.SEEN, self.repo.clock())

    def _note(self, x: Notification, idx=None) -> dict:
        """A notification for an app: who did what, with the post it's
        about (theirs for replies, quotes and mentions; mine otherwise)."""
        owner = owner_of(x.entity.id)
        prof = self.engine.get("microblog.profile@1", owner)
        out = {"kind": x.kind, "name": self.shown_name(owner, prof["name"]), "identity": identity_text(owner),
               "created": x.entity.created or 0, "key": None, "card": None}
        if x.kind == "react":
            out["key"] = (x.entity.record or {}).get("key")
        sealed = getattr(x.entity, "circle", None) is not None
        if sealed:  # (in a circle: its cards, and which circle)
            cp = self.circle_posts
            idx = idx if idx is not None else cp.index()
            card = lambda eid, nested=False: cp.card(eid, idx, nested)
            out["circle"] = {"id": x.entity.circle.hex(), "name": idx["names"].get(x.entity.circle, "")}
        else:
            card = self.card
        if x.kind in ("reply", "quote", "mention"):
            out["card"] = card(x.entity.id)
        elif x.kind in ("like", "react", "repost") and x.target != self.me:
            out["card"] = card(x.target, nested=True)
        return out

    def _notes(self, got: list[Notification]) -> list[dict]:
        idx = self.circle_posts.index() if any(getattr(x.entity, "circle", None) for x in got) else None
        return [self._note(x, idx) for x in got]

    def thread(self, eid: bytes) -> tuple[list[bytes], Entity | None, list[Entity]]:
        """(ancestor ids oldest first, the post, direct replies oldest first)."""
        e = self.store.entity(eid)
        chain, cur = [], e
        while cur is not None and cur.record and len(chain) < 50:
            parent = first_oid(cur.record, "reply")
            if parent is None:
                break
            chain.append(parent)
            cur = self.store.entity(parent)
        replies = [self.store.entity(entity_of_key(k))
                   for k, _ in self.store.range("links", *prefix_range(links_prefix("reply", eid)))]
        hidden = set(self.hidden_replies().get(eid, ()))
        replies = sorted((r for r in replies if r is not None and r.live and r.id not in hidden),
                         key=lambda r: (r.created, r.id))
        return list(reversed(chain)), e, replies

    # --- the site's views, as data (for an app) -----------------------------------------
    #
    # The same derived rules the static pages are rendered from (card-data,
    # counts, list, thread, home, tags), resolved into plain data: text ids,
    # nested cards inline, and what only the reader knows (whether they liked
    # or reposted a post). Routes are JSON lists:
    #   ["home"]                       home timeline (private, never published)
    #   ["feed"], ["feed", start]      index.html, page/<name>.html
    #   ["post", id]                   post/<id>.html
    #   ["tags"], ["tag", t(, start)]  tags.html, tag/<slug>(/<name>).html
    # (start: a page start as hex, from a view's "newer"/"older")

    def view(self, route: list, n: int = 50, viewer: bytes | None = None, muted: set | None = None) -> dict:
        """`viewer`, `muted`: whose cards (theirs: "mine", their reactions)
        and whose mutes, when not this identity's (the server's directory)."""
        eng = self.engine
        eng.refresh()
        prof = eng.get("microblog.profile@1", self.me)
        out = {"route": route, "more": [], "title": prof["name"], "heading": None, "profile": self._profile_view(),
               "cards": [], "focus": None, "ancestors": [], "replies": [], "hidden": [], "tree": [], "threads": [], "tags": [], "notes": [], "newer": None, "older": None}
        kind = route[0] if route else "home"
        if kind == "home":  # private: the box's mutes apply (never part of a published page)
            muted = self.muted()
            before = bytes.fromhex(route[1]) if len(route) > 1 else None
            got, older = self.home_page(n, before)  # (public: each circle's posts are on its own page)
            got = self.ranked(got, self.home_order()["weights"])  # (within the page: paging stays by time)
            out.update(title="Home", cards=[self.card(e) for e in got if owner_of(e) not in muted],
                       older=["home", older.hex()] if older is not None else None)
            out["threads"] = self.threads(out["cards"], muted=muted)
        elif kind == "circle":  # private: one circle's posts (["circle", cid(, "tag", t | "articles")(, start)])
            cp, cid = self.circle_posts, bytes.fromhex(route[1])
            idx = cp.index()
            name = idx["names"].get(cid, "")
            rest = list(route[2:])
            base, title = ["circle", route[1]], name
            if rest[:1] == ["tag"] and len(rest) > 1:
                tag, rest = str(rest[1]), rest[2:]
                base, title = base + ["tag", tag], f"#{tag}"
                rows = cp.tagged(idx, cid, tag, bytes.fromhex(rest[0]) if rest else None, n)
            elif rest[:1] == ["articles"]:
                rest = rest[1:]
                base, title = base + ["articles"], "Articles"
                rows = cp.articles(idx, cid, bytes.fromhex(rest[0]) if rest else None, n)
            else:
                rows = cp.rows(idx, cid, bytes.fromhex(rest[0]) if rest else None, n)
            out.update(title=title, heading=title, cards=[cp.card(e, idx) for _, e in rows[:n]],
                       older=base + [rows[n - 1][0].hex()] if len(rows) > n else None,
                       circle={"id": route[1], "name": name,
                               "articles": bool(cp.articles(idx, cid, None, 0))})
            out["threads"] = cp.threads(out["cards"], idx, self.muted())
        elif kind == "square":  # a square's threads (["square", room(, "tag", t | "articles")(, start)]): C.SQ
            sq, rid = self.squares, parse_object(route[1])
            room = sq.room(rid)
            if room is None:
                raise ValueError("not a square that's been read here")
            st, muted = sq.standing(rid), self.muted()
            mod = self.me in st["mods"]
            rest, base, keep = list(route[2:]), ["square", route[1]], None
            name = str(room.get("name") or "")
            title = name
            if rest[:1] == ["tag"] and len(rest) > 1:  # (as a circle's: its posts with a tag)
                tag, rest = str(rest[1]).lower(), rest[2:]
                base, title = base + ["tag", tag], f"#{tag}"
                keep = lambda r: tag in {t for t in link_targets(r, "tag") if isinstance(t, str)}
            elif rest[:1] == ["articles"]:
                rest, base, title = rest[1:], base + ["articles"], "Articles"
                keep = lambda r: r.get("type") == ARTICLE
            rows = sq.rows(rid, bytes.fromhex(rest[0]) if rest else None, n, hidden=mod, muted=muted, keep=keep)
            out.update(title=title, heading=title, cards=[self.card(e) for _, e in rows[:n]],
                       older=base + [rows[n - 1][0].hex()] if len(rows) > n else None,
                       square={"id": route[1], "name": name, "about": str(room.get("about") or ""), "mod": mod,
                               "admin": self.me in st["admins"], "owner": identity_text(owner_of(rid)),
                               "articles": bool(sq.rows(rid, None, 0, hidden=mod, muted=muted,
                                                        keep=lambda r: r.get("type") == ARTICLE))})
            out["threads"] = self.threads(out["cards"], muted=muted)
        elif kind == "notifications":  # private, like Home
            before = None
            if len(route) > 1:
                c, _, eid = str(route[1]).partition("-")
                before = (int(c), bytes.fromhex(eid))
            got = self.notifications(n + 1, before)
            out.update(title="Notifications", heading="Notifications", notes=self._notes(got[:n]))
            if len(got) > n:
                last = got[n - 1].entity
                out["older"] = ["notifications", f"{last.created or 0}-{last.id.hex()}"]
            if before is None:
                self.mark_seen()
        elif kind == "articles":  # private, like Home: everyone's articles
            muted = self.muted()
            before = bytes.fromhex(route[1]) if len(route) > 1 else None
            got, older = self.articles_page(n, before)
            out.update(title="Articles", cards=[self.card(e) for e in got if owner_of(e) not in muted],
                       older=["articles", older.hex()] if older is not None else None)
            out["threads"] = self.threads(out["cards"], muted=muted)
        elif kind in ("feed", "tag"):
            spec = (["feed"] if self.articles_in_posts() else ["posts"]) if kind == "feed" else ["tag", str(route[1])]
            at = 1 if kind == "feed" else 2
            start = bytes.fromhex(route[at]) if len(route) > at else eng.get("microblog.list-start@1", spec)
            page = eng.get("microblog.list@1", [spec, start]) if start is not None else None
            if kind == "tag":
                out.update(title=f"#{spec[1]}", heading=f"#{spec[1]}")
            if page is not None:
                base = [kind] if kind == "feed" else ["tag", spec[1]]
                out.update(cards=[self.card(e) for e in page["items"]],
                           newer=base + [page["newer"].hex()] if page["newer"] is not None else None,
                           older=base + [page["older"].hex()] if page["older"] is not None else None)
            if out["cards"]:
                out["threads"] = self.threads(out["cards"], muted=self.muted() if muted is None else muted)
        elif kind == "post" and self.circle_posts.of(parse_object(route[1])) is not None:
            t = self.circle_posts.thread(parse_object(route[1]), self.circle_posts.index(), viewer,
                                         self.muted() if muted is None else muted)
            out.update(title="Post", **t)
        elif kind == "post":
            eid = parse_object(route[1])
            t = eng.get("microblog.thread@1", eid)
            out.update(title="Post", focus=self.card(eid, viewer=viewer),
                       ancestors=[self.card(e, viewer=viewer) for e in t["ancestors"]],
                       replies=[self.card(e, viewer=viewer) for e in t["replies"]],
                       tree=self._tree(t["replies"], 0, viewer, muted))
            hidden = self.hidden_replies().get(eid, []) if viewer in (None, self.me) else []
            if hidden:  # (hidden in my app only: out of what it shows here too)
                gone = set(hidden)
                out["replies"] = [c for c in out["replies"] if parse_object(c["id"]) not in gone]
            marks = self.hidden_marks()
            out["hidden"] = [{**self.card(e, viewer=viewer), "public": marks.get(e, {}).get("public", True)}
                             for e in hidden if self.store.entity(e) is not None]
            out["more"] = self.more_replies(eid, [*t["replies"], *hidden], self.muted() if muted is None else muted)
        elif kind == "tags":
            out.update(title="Tags", heading="Tags", tags=[[t, c] for t, c in eng.get("microblog.tags@1").items()])
        else:
            raise ValueError(f"unknown view {kind!r}")
        return out

    def _tree(self, ids: list[bytes], level: int, viewer: bytes | None = None, muted: set | None = None,
              depth: int = TREE_DEPTH, width: int | None = None) -> list[dict]:
        """Replies nested under the replies they answer: [{"card", "replies",
        "more", "rest"}] (`more`: deeper than `depth`, on the reply's page;
        `width`: the newest so many a level, `rest`: how many of its replies
        that leaves out)."""
        muted = self.muted() if muted is None else muted
        gone = self._app_hidden()
        out = []
        for r in render.newest([r for r in ids if owner_of(r) not in muted and r not in gone], width):
            kids = [k for k in self.engine.get("microblog.replies@1", r) if owner_of(k) not in muted and k not in gone]
            deeper = level + 1 < depth
            out.append({"card": self.card(r, viewer=viewer),
                        "replies": self._tree(kids, level + 1, viewer, muted, depth, width) if deeper else [],
                        "more": bool(kids) and not deeper,
                        "rest": max(0, len(kids) - width) if deeper and width else 0})
        return out

    def with_my_replies(self, v, depth: int = TREE_DEPTH):
        """A view another reader drew for me (the server's directory: a post's thread
        {"focus", "tree"}, or a feed's threads [{"card", "replies"}]) with my replies it
        doesn't have yet -- it reads them once my site's published -- from my own store,
        each under what it answers, with mine under them."""
        if isinstance(v, dict) and v.get("focus"):
            self._graft(v["focus"].get("id"), v.setdefault("tree", []), 0, depth)
        elif isinstance(v, dict) and isinstance(v.get("threads"), list):  # (a page of someone's posts)
            self.with_my_replies(v["threads"], depth)
        elif isinstance(v, list):
            for t in v:
                if isinstance(t, dict) and t.get("card") and t["card"].get("kind") != "repost":
                    self._graft(t["card"].get("id"), t.setdefault("replies", []), 0, min(depth, FEED_DEPTH))
        return v

    def _graft(self, parent: str | None, nodes: list, level: int, depth: int):
        if level >= depth or not isinstance(parent, str):
            return
        try:
            pid = parse_object(parent)
        except ValueError:
            return
        have = {n["card"].get("id") for n in nodes}
        mine = [k for k in self.engine.get("microblog.replies@1", pid)
                if owner_of(k) == self.me and object_text(k) not in have]
        if mine:
            nodes.extend(self._tree(mine, level, None, set(), depth))
        for n in nodes:
            self._graft(n["card"].get("id"), n.setdefault("replies", []), level + 1, depth)

    def threads(self, cards: list[dict], viewer: bytes | None = None, muted: set | None = None) -> list[dict]:
        """A feed's cards, each post with its newest replies under it
        (render.threaded)."""
        muted = self.muted() if muted is None else muted

        gone = self._app_hidden()

        def tree_of(c):
            kids = [k for k in self.engine.get("microblog.replies@1", parse_object(c["id"]))
                    if owner_of(k) not in muted and k not in gone]
            return (self._tree(kids, 0, viewer, muted, FEED_DEPTH, FEED_WIDTH),
                    max(0, len(kids) - FEED_WIDTH))
        return render.threaded(cards, tree_of)

    def unchecked(self, owner: bytes) -> dict | None:
        """The evidence for drawing `owner` as unchecked (C.P.7: their latest recovery was made
        by their own device, not with their recovery key): {"digest" (hex: what a reader
        trusts), "seen" (ms, first seen here), "posts" (counted since, at most one each
        UNCHECKED_GAP_S, as they came here)}; None: nothing to draw. Each reader decides."""
        import time

        now, seen = time.monotonic(), self.store.last_seen(owner)
        hit = self._unchecked_seen.get(owner)
        if hit is not None and now - hit[0] < 5 and hit[2] == seen:  # (a new identity file: asked again)
            return hit[1]
        u = self.store.unchecked(owner)
        if u is not None:
            newest = self.page_by(owner, 1)[0]
            d = self.engine.get("microblog.card-data@1", newest[0]) if newest else None
            if d is not None and (d.get("created") or 0) >= u["seen"]:
                u = self.store.count_unchecked_post(owner, newest[0], UNCHECKED_GAP_S * 1000, int(time.time() * 1000))
            u = {"digest": u["digest"].hex(), "seen": u["seen"], "posts": u["posts"]}
        if len(self._unchecked_seen) > 4096:
            self._unchecked_seen.clear()
        self._unchecked_seen[owner] = (now, u, seen)
        return u

    def posts_by(self, owner: bytes, n: int = 50) -> list[bytes]:
        """One account's newest posts and reposts (that this store holds)."""
        return self.page_by(owner, n)[0]

    def page_by(self, owner: bytes, n: int = 50, before: bytes | None = None,
                tag: str | None = None, articles: bool = False) -> tuple[list[bytes], bytes | None]:
        """A page of one account's posts and reposts, and their articles if they keep them among
        their posts, as their site's Posts (`tag`: their posts tagged so; `articles`: their
        articles only, as their site's Articles), newest first,
        older than `before`; and where the next older page starts (None: no more). Pages are
        cut at a (created, owner, digest) key, as on their site."""
        prefixes = [links_prefix("tag", tag)] if tag is not None else [time_prefix(ARTICLE)] if articles else \
            [time_prefix(POST), time_prefix(REPOST)] + ([time_prefix(ARTICLE)] if self.articles_in_posts(owner) else [])
        rows = []
        for prefix in prefixes:
            lo, hi = prefix_range(prefix)
            rows += [(k[len(prefix):], entity_of_key(k)) for k, _ in
                     self.store.range("time" if tag is None else "links", lo,
                                      prefix + before if before is not None else hi,
                                      reverse=True, limit=n + 1, owner=owner)]
        rows.sort(reverse=True)
        older = rows[n - 1][0] if len(rows) > n else None
        out = []
        for _, eid in rows[:n]:
            e = self.store.entity(eid)
            if e and e.live:
                out.append(eid)
        return out, older

    def tags_of(self, owner: bytes) -> dict[str, int]:
        """{tag: how many posts} of one account (as on their site's Tags):
        one short read per tag."""
        out: dict[str, int] = {}
        lo, hi = prefix_range(links_prefix("tag"))
        while True:
            rows = self.store.range("links", lo, hi, owner=owner, limit=1)
            if not rows:
                return out
            t = unckey(rows[0][0])[1]
            if isinstance(t, str):
                out[t] = self.store.count("links", *prefix_range(links_prefix("tag", t)), owner=owner)
            lo = prefix_range(links_prefix("tag", t))[1]

    def profile_of(self, owner: bytes) -> dict:
        """{"name", "bio", "identity", "avatar" (if held or fetchable)} of any account here."""
        self.engine.refresh()
        p = self.engine.get("microblog.profile@1", owner)
        av = self._avatar_id(owner)
        return {"name": self.shown_name(owner, p["name"]), "bio": p["bio"] or "", "identity": identity_text(owner),
                "avatar": object_text(av) if av else None}

    def _profile_view(self) -> dict:
        return self.profile_of(self.me)

    def card(self, eid: bytes, nested: bool = False, viewer: bytes | None = None) -> dict:
        """One card's data for an app (see `view`). `viewer`: whose card it
        is, when not this identity's (the server's directory)."""
        eng = self.engine
        me = viewer or self.me
        d = eng.get("microblog.card-data@1", eid)
        out = {"id": object_text(eid), "owner": identity_text(d["owner"]), "state": d["state"],
               "mine": d["owner"] == me, "url": self._url(eid)}
        if d["state"] != "ok":
            return out
        self._moderate(out, eid)
        # (the site draws my name as of each page; the app, as it is now)
        out.update(kind=d["kind"], name=self.name(self.me) if d["owner"] == self.me else self.shown_name(d["owner"], d["name"]),
                   created=d["created"] or 0,
                   avatar=object_text(self._avatar_id(d["owner"])) if self._avatar_id(d["owner"]) else None)
        if (u := self.unchecked(d["owner"])) is not None:
            out["unchecked"] = u
        if d["kind"] == "repost":
            out["target"] = self.card(d["target"], nested, viewer) if d["target"] else None
            return out
        if d["kind"] == "remote":  # (a reply from elsewhere I show on my site: C.AP.3)
            out.update(name=d["name"], avatar=None, remote=d["remote"], mine=False, shown_by_me=d["owner"] == me)
            return out
        e = self.store.entity(eid)
        rec = e.record if e is not None and e.live and e.record else {}
        mine = owner_of(eid) == self.me
        reply_name = self.name(self.me) if d["reply_to"] is not None and owner_of(d["reply_to"]) == self.me \
            else self.shown_name(owner_of(d["reply_to"]), d["reply_name"]) if d["reply_to"] is not None and d["reply_name"] \
            else d["reply_name"]
        out.update(edited=d["edited"], title=d.get("title"), text=d["text"], tags=d["tags"], reply_name=reply_name,
                   hints=d.get("hints") or {}, syntax=d.get("syntax") or [], features=eng.get("microblog.features@1") if d.get("syntax") else [],
                   look=look_mod.card_look(rec, mine, eng.get("microblog.presented@1", eid),
                                           self.store.config("microblog.look_defaults") if mine else None,
                                           reader=self.reader_look()),
                   at={h: identity_text(i) for h, i in (d.get("at") or {}).items()},
                   squares={k: [object_text(r), site] for k, (r, site) in (d.get("squares") or {}).items()},
                   section=d.get("section"),
                   reply_to=object_text(d["reply_to"]) if d["reply_to"] else None,
                   embeds=[{**m, "id": object_text(m["id"]), "held": self.store.holds_object(m["id"])}
                           for m in d["embeds"]],
                   quote=self.card(d["quote"], True, viewer) if d["quote"] and not nested else None,
                   web=d.get("web"))
        sq = room_of(rec)
        if sq is not None and (room := self.squares.room(sq)) is not None:  # (in a square: which, and as its team says)
            st = self.squares.standing(sq)
            out["square"] = {"id": object_text(sq), "name": str(room.get("name") or ""), "mod": me in st["mods"],
                             "hidden": eid in st["hidden"],
                             "at": self._site_of(owner_of(sq))}  # (where to look at it from)
        if not nested:
            out["counts"] = eng.get("microblog.counts@1", eid)
            out["thread"] = eng.get("microblog.tree-size@1", [eid, 0])  # (replies at every level)
            out.update(self.marks(eid, me))
        return out

    def marks(self, eid: bytes, me: bytes | None = None) -> dict:
        """What `me` (default: this account) did to a post: {"liked", "my_reactions", "reposted"}."""
        liked = bool(self._mine("links", links_prefix("like", eid), LIKE, me))
        return {"liked": liked,
                "my_reactions": sorted({(e.record or {}).get("key") for e in
                                        self._mine("links", links_prefix("react", eid), REACT, me)} - {None}
                                       | ({HEART} if liked else set())),
                "reposted": bool(self._mine("links", links_prefix("repost", eid), REPOST, me))}

    def with_mine(self, x):
        """Cards another reader drew for me (the server's directory, which reads my site only
        after it's published), with what I did to each as my own store has it now -- a
        reaction, like or repost just made -- and their counts to match. Any shape: every
        card in it (a thread's tree, a page's list, a repost's target) is brought up to date; and
        a post it quotes or reposts that it doesn't hold (someone followed elsewhere), as my own
        store has it, if it does."""
        if isinstance(x, (list, tuple)):  # (a tuple: what a reader's function gave, its parts)
            for v in x:
                self.with_mine(v)
        elif isinstance(x, dict):
            for rel in ("quote", "target"):
                v = x.get(rel)
                if isinstance(v, dict) and v.get("state") == "missing" and isinstance(v.get("id"), str):
                    try:
                        held = self.card(parse_object(v["id"]), nested=rel == "quote")
                    except (ValueError, KeyError):
                        continue
                    if held.get("state") == "ok":
                        x[rel] = held
            if isinstance(x.get("counts"), dict) and "my_reactions" in x and isinstance(x.get("id"), str):
                try:
                    eid = parse_object(x["id"])
                except ValueError:
                    eid = None
                if eid is not None:
                    _remark(x, self.marks(eid))
            self._my_names(x)
            for v in x.values():
                if isinstance(v, (dict, list)):
                    self.with_mine(v)
        return x

    def _my_names(self, x: dict):
        """A card's or a profile's names as I'd show them (`App.shown`: my petnames, tags), in
        place of the other reader's."""
        if not self.host.personal:
            return
        try:
            if isinstance(x.get("owner"), str) and isinstance(x.get("name"), str) and "state" in x \
                    and x.get("kind") != "remote":
                x["name"] = self.host.shown(parse_identity(x["owner"]), x["name"])
                if isinstance(x.get("reply_to"), str) and isinstance(x.get("reply_name"), str):
                    x["reply_name"] = self.host.shown(owner_of(parse_object(x["reply_to"])), x["reply_name"])
            elif isinstance(x.get("identity"), str) and isinstance(x.get("name"), str) and "bio" in x:
                x["name"] = self.host.shown(parse_identity(x["identity"]), x["name"])
        except ValueError:
            pass

    def _moderate(self, out: dict, eid: bytes):
        """A card's labels and the strongest action they call for (C.A.5)."""
        from coulomb.aggregate import strongest

        labels = self.labels(eid)
        if not out.get("mine") and self._box(LABELER):
            out["reportable"] = True  # (there's someone to report it to)
        if not out.get("mine") and self.settings()["labeling"]:
            out["labelable"] = True
        if labels:
            out["labels"] = labels
            out["moderation"] = strongest(lb["action"] for lb in labels)

    def _avatar_id(self, owner: bytes) -> bytes | None:
        """Their picture's blob id, if it's held or can be fetched (`coulomb.profiles`)."""
        return self.host.profiles.get(owner)["picture"]

    def _url(self, eid: bytes) -> str | None:
        """The post's public address (at its owner's site)."""
        base = self.engine.get("microblog.location@1", owner_of(eid))
        return base + post_path(eid) if base else None

    def blob(self, oid: bytes, fetch: bool = False) -> bytes | None:
        """An image we hold (ours, or one synced from a followed account).
        `fetch`: one we don't hold is fetched from its owner's site (checked
        against its id) and kept; sync doesn't fetch images by itself.
        A circle post's sealed image comes opened."""
        cp = self.circle_posts
        if oid in cp._keys:
            return cp.blob(oid, fetch)
        data = self._public_blob(oid, fetch)
        if data is not None and media.sniff(data) is None:  # (a sealed image: of a post we hadn't opened yet?)
            return cp.blob(oid, fetch)
        return data

    def _public_blob(self, oid: bytes, fetch: bool) -> bytes | None:
        data = self.store.get_object(oid)
        if data is None and fetch:
            from coulomb.ids import split_oid
            from coulomb.sync import fetch_object_any

            owner = split_oid(oid)[0]
            sub = subscriptions(self.store).get(owner)  # (where sync reads them)
            bases = list(sub["locations"]) if sub else []
            known = self.engine.get("microblog.location@1", owner)
            bases += [known] if known and known not in bases else []
            stranger = not bases
            bases = bases or self._stranger_locs.get(owner, [])  # (someone an aggregator showed me)
            fetcher = self._fetcher()
            data = fetch_object_any(fetcher, bases, oid, "blob", media.IMAGE_MAX) if bases else None
            here = getattr(fetcher, "here", None)  # (a site on this server: read from it again, not copied)
            if data is not None and not stranger and not (here is not None and all(here(b) for b in bases)):
                self.store.put_object(oid, "blob", data)  # (strangers' are never kept: never among my files)
        return data

    def name(self, owner: bytes) -> str:
        return self.engine.get("microblog.profile@1", owner)["name"]

    def shown_name(self, owner: bytes, name: str | None = None) -> str:
        """`name` (default: theirs as held), or when I don't hold their profile a short one:
        @site here, @name@their.server, or a short tag (`coulomb.mentions.short_name`); as the
        app shows it to me (`App.shown`: my petname for them, a tag where names read alike)."""
        name = self.name(owner) if name is None else name
        if name != core_mentions.stand_in(owner):
            return self.host.shown(owner, name)
        return self.host.shown(owner, core_mentions.short_name(
            owner, name, self.local_name, lambda iid: self.engine.get("microblog.location@1", iid), self.here))

    # --- build and publish ----------------------------------------------------------------

    def build(self):
        return self.repo.build()

    def site_files(self) -> dict[str, bytes]:
        """Every rendered file (O(site); for inspection -- publishing is incremental)."""
        return self.engine.outputs("microblog.site@1")

    def render(self) -> dict[str, bytes | None]:
        """Bring the rendered site in the device's files up to date; returns
        what changed. Only pages whose inputs changed are re-rendered."""
        self._look_config(self.settings()["look"])  # (another device may have changed it)
        self._header_config()
        self.host.profiles.robots()
        self._rank_table_config()
        routed = self._routed()
        if not routed:
            self.engine.build()  # (its indexes: the pages of squares it shows)
        changes = self._render_routed() if routed else self.engine.sync_outputs("microblog.site@1")
        self.host.write_site(self, changes, remote_deletes=routed)
        self._note_for_syndication(changes)
        return changes

    def _routed(self) -> bool:
        """A shallow device that never evaluated the whole site renders by
        routes (design C.D): what its own change can affect, O(change)."""
        st = self.store
        if not (st.anchor(self.me) and not st.anchor_complete(self.me)):
            return False
        return st.db.execute("SELECT 1 FROM manifests WHERE ns=? AND rule='microblog.site@1'",
                             (self.engine.ns,)).fetchone() is None

    def _render_routed(self) -> dict[str, bytes | None]:
        st, eng = self.store, self.engine
        last = st.consumer_rev(eng.ns) or 0
        log = st.changes_since(last)
        changed = sorted({(m, k) for _r, kind, m, k in log if kind == "key"})
        eng.refresh()
        mans, files, dels, full = eng.routes(changed)
        full = full or any(kind == "config" and m in PAGE_CONFIG for _r, kind, m, _k in log)  # (in every page)
        if any(kind == "config" and m == HEADER for _r, kind, m, _k in log):  # (who the site is: what follows it)
            files = [*files, *eng.head_files()]
        if any(kind == "config" and m == RANK_TABLE for _r, kind, m, _k in log):  # (a new reference: Top again)
            files = [*files, *eng.top_files()]
        eng.build()  # (its indexes, after the routes have read what changed)
        out = eng.sync_routed(mans, files, dels)  # (also when full: what's gone goes, which only routes know here)
        if full:  # a change every page shows: the whole site, once
            out.update(eng.sync_outputs("microblog.site@1"))
        return out

    def after_publish(self):
        self.syndicate()

    def local_view(self, n: int = 100) -> dict[str, bytes]:
        """Private home timeline as static HTML (never published)."""
        self.engine.refresh()
        return {"index.html": self.engine.get("microblog.timeline@1", n).encode(),
                "style.css": self.engine.get("microblog.static@1", "style.css").encode()}


def _remark(c: dict, now: dict):
    """A card's marks set to `now` (App.marks), its counts moved by the difference."""
    counts = c["counts"] = dict(c["counts"])
    for k, n in (("like", "liked"), ("repost", "reposted")):
        if bool(c.get(n)) != now[n] and isinstance(counts.get(k), int):
            counts[k] = max(0, counts[k] + (1 if now[n] else -1))
    was, new = set(c.get("my_reactions") or ()), set(now["my_reactions"])
    if was != new:
        react = dict(counts.get("react") or {})
        for k in new - was:
            react[k] = react.get(k, 0) + 1
        for k in was - new:
            if react.get(k, 0) > 1:
                react[k] -= 1
            else:
                react.pop(k, None)
        counts["react"] = dict(sorted(react.items(), key=lambda kv: (-kv[1], kv[0])))
    c.update(now)

