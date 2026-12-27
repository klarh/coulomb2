"""Notifications in the browser for accounts this server holds (Web Push).

A browser that turns them on (Settings -> App) subscribes with the server's
VAPID key and gives the subscription's endpoint, which is kept in the
account's folder (`notify.json`; a move to another server leaves it, as the
subscription is to this server's key). After a sync, when the account has
more unread chats or new notifications than at the last one (the social part's, or another
part's own: `Part.alert`, as the gallery's), each browser
gets an empty push. Its service worker (sw.js) then asks `/app/notify/what`
(with the browser's own cookie) and shows that, unless a page of the app is
in view.

Where the browser runs the account's device (C.L.7), the device's own
subscription does this instead (page.js), so the server doesn't know what's
unread.

The server can sync an account only with its key, which it keeps in memory
while the account is signed in (hosted.Session), from a sign-in until the
server stops: an account with no page open is closed after a while and
opened again briefly when it's woken or due (Web.sweep, Web.sync_due).
After a restart, notifications start again when someone opens the app.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from .webpage import _e, csrf

FILE = "notify.json"
MAX_BROWSERS = 10
TEST_S = 120  # a test push's notification says so if the browser asks within this long
TEST_EVERY_S = 30  # one test per browser this often


class Notifier:
    def __init__(self, web):
        self.web = web
        self._last: dict[str, dict] = {}  # (name: its counts at its last sync: chat's, social's, other parts')
        self._tests: dict[str, float] = {}  # (name: when a test push went)
        self._tested: dict[str, float] = {}  # (endpoint: when its last test went)

    def sender(self):
        """This server's Web Push sender, or None (no push service here)."""
        from coulomb.services import Push

        push = self.web.roles.get("/push")
        return push.platforms.get("webpush") if isinstance(push, Push) else None

    def vapid(self) -> str | None:
        from coulomb.platform_push import b64url

        s = self.sender()
        return b64url(s.public) if s is not None else None

    def _file(self, name: str) -> Path:
        return self.web.base / name / FILE

    def endpoints(self, name: str) -> list[str]:
        try:
            got = json.loads(self._file(name).read_text())
        except (OSError, ValueError):
            return []
        return [e for e in got.get("endpoints", []) if isinstance(e, str)] if isinstance(got, dict) else []

    def _save(self, name: str, endpoints: list[str]):
        f = self._file(name)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"endpoints": endpoints}))
        tmp.replace(f)

    def on(self, acct, endpoint: str):
        from coulomb.platform_push import WebPush

        if self.sender() is None or not WebPush.valid({"kind": "webpush", "endpoint": endpoint}):
            raise ValueError("This browser can't get notifications from this server.")
        eps = [e for e in self.endpoints(acct.name) if e != endpoint] + [endpoint]
        self._save(acct.name, eps[-MAX_BROWSERS:])
        self._last.setdefault(acct.name, self._counts(acct))

    def off(self, acct, endpoint: str | None):
        """This browser's (`endpoint`), or every browser's (None)."""
        eps = self.endpoints(acct.name)
        self._save(acct.name, [e for e in eps if endpoint is not None and e != endpoint])

    def test(self, acct, endpoint: str) -> str:
        """A push to this browser now; what went wrong, if it didn't go (ValueError)."""
        from coulomb.platform_push import Gone

        sender = self.sender()
        if sender is None or endpoint not in self.endpoints(acct.name):
            raise ValueError("This server has no notifications on for this browser: turn them off and on again.")
        now = time.time()
        self._tested = {e: t for e, t in self._tested.items() if now - t < TEST_EVERY_S}
        if endpoint in self._tested:
            raise ValueError("A test went just now: wait half a minute.")
        self._tested[endpoint] = self._tests[acct.name] = now
        try:
            sender.send({"kind": "webpush", "endpoint": endpoint})
        except Gone:
            self._save(acct.name, [e for e in self.endpoints(acct.name) if e != endpoint])
            raise ValueError("The push service says this browser's subscription has ended: "
                             "turn notifications off and on again.") from None
        except Exception as e:  # noqa: BLE001 -- said, not raised
            self._tests.pop(acct.name, None)
            raise ValueError(f"The push service didn't take it: {e}") from None
        return "Test sent."

    @staticmethod
    def _counts(acct) -> dict:
        return {"unread": acct.unread, "unseen": acct.unseen, **(getattr(acct, "dots", None) or {})}

    def synced(self, acct):
        """(After a sync, on the account's thread.) Push to its browsers if there's more than before."""
        if acct.page_device:
            return
        now, before = self._counts(acct), self._last.get(acct.name)
        self._last[acct.name] = now
        if before is None or not any(n > before.get(k, 0) for k, n in now.items()):
            return
        eps, sender = self.endpoints(acct.name), self.sender()
        if not eps or sender is None:
            return
        from coulomb.platform_push import Gone

        gone = []
        for e in eps:
            try:
                sender.send({"kind": "webpush", "endpoint": e})
            except Gone:
                gone.append(e)
            except Exception as ex:  # noqa: BLE001 -- the next one goes again
                print(f"web: notifying {acct.name}: {ex}", file=sys.stderr, flush=True)
        if gone:
            self._save(acct.name, [e for e in self.endpoints(acct.name) if e not in gone])

    def what(self, acct) -> dict:
        """What a push was about, for the service worker to show."""
        if acct is None or acct.page_device:
            return {}
        if time.time() - self._tests.pop(acct.name, 0) < TEST_S:
            return {"title": "Coulomb", "body": "Notifications work.", "url": "/app/settings/app", "test": True}
        n, m = acct.unread, acct.unseen
        if n:
            chat = next((x for x in self.web.parts if hasattr(x, "notice")), None)
            try:
                got = acct.run(lambda: chat.notice(acct.p)) if chat is not None else None  # (on its thread)
            except Exception:  # noqa: BLE001 -- the plain one instead
                got = None
            if got:
                return got
            return {"title": "New messages" if n > 1 else "New message",
                    "body": f"{n} unread chats" if n > 1 else "1 unread chat", "url": "/app/messages"}
        if m:
            return {"title": "Notifications", "body": f"{m} new" if m > 1 else "1 new", "url": "/app/notifications"}
        for part in self.web.parts:  # (other parts' own: the gallery's)
            got = part.alert(acct)
            if got:
                return got
        return {}

    def section(self, acct, sess) -> str:
        """Settings -> App: notifications in this browser."""
        if acct.page_device:  # (the browser device's own: page.js)
            return ("<h2>Notifications</h2>"
                    "<p><button type=button data-notify hidden>Turn on notifications</button></p>"
                    "<p class=muted data-notify-none>On in this browser, or not available here.</p>"
                    if self.web.has("webpush") else "")
        key = self.vapid()
        if key is None:
            return ""
        n = len(self.endpoints(acct.name))
        return ("<h2>Notifications</h2>"
                f"<div class=push data-push='{_e(key)}'>"
                "<p class=muted data-push-state>…</p>"
                f"<form method=post action=/app/notify/on hidden data-push-on>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/app><input type=hidden name=endpoint>"
                "<button type=button>Turn on in this browser</button></form>"
                f"<form method=post action=/app/notify/off hidden data-push-off>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/app><input type=hidden name=endpoint>"
                "<button type=button class=quiet>Turn off in this browser</button></form>"
                f"<form method=post action=/app/notify/test hidden data-push-test>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/app><input type=hidden name=endpoint>"
                "<button type=button class=quiet>Send a test</button></form></div>"
                + (f"<form method=post action=/app/notify/off>{csrf(sess)}"
                   "<input type=hidden name=back value=/app/settings/app>"
                   f"<p class=muted>Browsers getting them: {n} <button class=quiet>Turn off everywhere</button>"
                   "</p></form>" if n else ""))
