"""The message pages, drawn by the browser device (design C.L.7, inside the
page's SharedWorker): the web front end's chat part (`web_chat.Chat`), run
here over the device's own repo instead of the server's, so what the pages
show is read from state only this browser can open.

The chat part is written against the server's shell (`hosted.Web`, its
`Account` and `Session`); these are the few pieces of those it uses. What
it draws is the page's <main> (or, for an X-Part request, the pieces);
page.js puts that in the page the server sent, and app.js carries on as
for any page. An action (send, react, ...) runs here and its commits go to
the server in one change (`PageDevice.commit`)."""

from __future__ import annotations

import urllib.parse

from .profile import Profile
from .web_chat import Chat
from .webpage import Fragment, _back, _e, acted, reader_zone, zone

ROUTES = ("messages", "new-chat", "groups", "rooms", "menu", "info",  # (/app/<these>: the chat part's pages)
          "circles", "circle",  # (and the social part's circles: their keys are the browser device's)
          "gallery/circles", "gallery/circle", "gallery/sealed")  # (and the gallery's circles: their posts and pictures)
CIRCLE_ROUTES = ("circles", "circle")
GALLERY_ROUTES = ("gallery/circles", "gallery/circle/", "gallery/sealed/")
SETTINGS_ROUTES = ("settings/chat",)  # (this device's search and storage: the browser device's own)


class _Client:
    """What a Profile asks of its Client, for the browser device."""

    def __init__(self, dev):
        self.fetcher = dev.fetcher
        self.service_net = dev.net
        self.aggregator = None
        self.parts = []


class PageProfile(Profile):
    """A Profile over the browser device: its repo, its app (microblog +
    chat), settings in memory; flushing is the device's change."""

    def __init__(self, dev):
        self.client, self.pid, self.dev = _Client(dev), "page", dev
        self.base = self.dir = dev.path
        self._app = dev.app
        self._scanned = {}
        self._settings = {"ready": True}

    @property
    def settings(self) -> dict:
        return dict(self._settings)

    def _save(self, **kw):
        self._settings.update(kw)

    def flush(self) -> dict:
        return self.dev.commit()


class _Session:
    def __init__(self, csrf: str):
        self.csrf, self.flash, self.name = csrf, None, ""


class _Account:
    """The chat part's view of an account: the profile, and its counters."""

    def __init__(self, p: PageProfile, name: str):
        self.p, self.name, self.identity = p, name, p.whoami()["identity"]
        self.unread, self.unseen, self.received = 0, 0, 0.0
        self.dots: dict[str, int] = {}
        self.sync_error, self.synced = None, 0.0
        self.versions = {"chat": 0}  # (what's changed, for the page's script to ask: page.js)
        self.recent: list[str] = []
        self.last_group = None
        self.chat_mark = None
        self.client, self.pool = p.client, None
        self.device = True  # (the browser device's: its own settings shown, as what it keeps)

    def changed(self, what: str):
        self.versions[what] = self.versions.get(what, 0) + 1

    @staticmethod
    def run(fn, *args, **kw):
        return fn(*args, **kw)


class _Web:
    """The chat part's view of the server's shell."""

    def __init__(self, info: dict, fetcher):
        self.public = info.get("public", "/")
        self._local = dict(info.get("local") or {})
        self._parts = set(info.get("parts") or ())
        self.host = _Host(info.get("sites_url", ""))
        self.accounts: dict = {}  # (other accounts here: the server wakes them, not this page)
        self.fetcher = fetcher

    def local_names(self) -> dict[str, str]:
        return self._local

    def has(self, part: str) -> bool:
        return part in self._parts

    @staticmethod
    def _flash(sess) -> str:
        if not sess.flash:
            return ""
        (kind, msg), sess.flash = sess.flash, None
        return f"<p class='flash {kind}'>{_e(msg)}</p>"

    def _page(self, sess, title, body, refresh=None, wide=False):
        return {"title": title, "main": self._flash(sess) + str(body), "wide": wide}

    def _fragment(self, sess, body, extra=None):
        return {"fragment": self._flash(sess) + str(body), "unread": (extra or {}).get("X-Unread")}


class _Host:
    mod = None  # (moderation: the server's pages say what it withholds)
    separate = False  # (images through /app/media/)

    def __init__(self, sites_url: str):
        self.sites_url = sites_url

    @staticmethod
    def sites() -> list:
        return []

    def site_url(self, name: str) -> str:
        return f"{self.sites_url}{name}/"

    @staticmethod
    def handle_host() -> None:  # (no server's handles here: name@host)
        return None


class Shell:
    """The chat part over the browser device, and the circles' pages of the social and
    gallery parts (what's sealed to a circle only this device can open)."""

    def __init__(self, dev, info: dict, csrf: str):
        self.p = PageProfile(dev)
        self.web = _Web(info, dev.fetcher)
        self.chat = Chat(self.web)
        from .web_social import Social

        self.social = Social.__new__(Social)  # (its circles only: no directory of Everyone here)
        self.social.web, self.social.engine, self.social.directory = self.web, None, None
        self.gallery = None
        if dev.gallery is not None:
            from .web_gallery import Gallery

            self.gallery = Gallery(self.web)
        self.acct = _Account(self.p, info.get("name", ""))
        self.sess = _Session(csrf)

    @staticmethod
    def takes(path: str) -> bool:
        route = path[len("/app/"):].strip("/") if path.startswith("/app/") else ""
        if route.startswith("gallery/"):
            return route == GALLERY_ROUTES[0] or route.startswith(GALLERY_ROUTES[1:])
        return (route.split("/", 1)[0] in ROUTES and not route.startswith("chat-media")) or route in SETTINGS_ROUTES

    def render(self, path: str, part: str = "", since: str = "", tz: str = "") -> dict | None:
        """GET <path>: {"title", "main", "wide", "flash"} or {"fragment", ...};
        None: not a page drawn here (the server's)."""
        path, _, qs = path.partition("?")
        if not self.takes(path):
            return None
        query = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items() if not k.startswith("_")}
        if part:
            query["_part"] = part
            if since:
                query["_from"] = since
        reader_zone.set(zone(tz))
        route = path[len("/app/"):].strip("/")
        parts = route.split("/", 1)
        arg = urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
        part = self.social if parts[0] in CIRCLE_ROUTES else self.gallery if parts[0] == "gallery" else self.chat
        if part is None:  # (the gallery: not on this server)
            return None
        out = part.page(parts, arg, self.acct, self.sess, query)
        if isinstance(out, tuple):  # (a status answer: not a page, the server's)
            return None
        if isinstance(out, Fragment):
            return self.web._fragment(self.sess, out)
        return out

    def media(self, path: str) -> dict | None:
        """An image of a message (/app/chat-media/<conv>/<ref>/<i>), or a picture
        of a circle's picture post (/app/gallery/sealed/<id>), opened here:
        {"type", "data" (base64)}, or None."""
        import base64

        path = path.partition("?")[0]
        if path.startswith("/app/gallery/sealed/") and self.gallery is not None:
            oid = urllib.parse.unquote(path[len("/app/gallery/sealed/"):])
            status, headers, body = self.gallery._sealed(self.acct, oid)
        else:
            arg = urllib.parse.unquote(path[len("/app/chat-media/"):])
            if not path.startswith("/app/chat-media/") or arg.count("/") < 2:
                return None
            conv, ref, i = arg.rsplit("/", 2)
            status, headers, body = self.chat._image(self.acct, conv, ref, i)
        if status != 200:
            return None
        return {"type": headers["Content-Type"], "data": base64.b64encode(body).decode()}

    def act(self, route: str, form: dict, files: list = ()) -> dict | None:
        """POST /app/<route>: {"go": where to} (what to say is shown on that
        page, as the server's flash); None: not an action of the chat part
        here (the server's)."""
        import base64

        got_files = [(f, name, base64.b64decode(data)) for f, name, data in files]
        actions = self.chat.actions(self.acct, self.sess, form, got_files)
        back = str(form.get("back", ""))
        if route.startswith("gallery/"):  # (the gallery's, for a circle's picture post: the rest are the server's)
            if self.gallery is None or not (form.get("circle") or back.startswith("/app/gallery/circle/")):
                return None
            actions = self.gallery.actions(self.acct, self.sess, form, got_files)
        elif route.startswith("circles/") and not self.web.has("social") and self.gallery is not None:
            actions = {**self.gallery.actions(self.acct, self.sess, form, got_files), **actions}  # (kept by the gallery)
        elif route.startswith("circles/") or form.get("circle") or back.startswith("/app/circle/"):
            actions = {**self.social.actions(self.acct, self.sess, form, got_files), **actions}  # (a circle's)
        if route not in actions:
            return None
        do, msg = actions[route]
        try:
            got = do()
            self.p.flush()
        except Exception as e:  # noqa: BLE001 -- shown, as the server would
            self.sess.flash = ("err", str(e) or type(e).__name__)
            return {"go": _back(form)}
        return {"go": acted(got, msg, form, self.sess)}
