"""Notifications in the browser for accounts this server holds (Web Push).

A browser that turns them on (Settings -> App) subscribes with the server's
VAPID key and gives the subscription's endpoint, which is kept in the
account's folder (`notify.json`; a move to another server leaves it, as the
subscription is to this server's key). After a sync, when the account has
more unread chats or new notifications than at the last one, each browser
gets an empty push. Its service worker (sw.js) then asks `/app/notify/what`
(with the browser's own cookie) and shows that, unless a page of the app is
in view.

Where the browser runs the account's device (C.L.7), the device's own
subscription does this instead (page.js), so the server doesn't know what's
unread.

The server can sync an account only while it's loaded, which is from a
sign-in until the server stops. After a restart, notifications start again
when someone opens the app.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .webpage import _e, csrf

FILE = "notify.json"
MAX_BROWSERS = 10


class Notifier:
    def __init__(self, web):
        self.web = web
        self._last: dict[str, tuple[int, int]] = {}  # (name: (unread, unseen) at its last sync)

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
        self._last.setdefault(acct.name, (acct.unread, acct.unseen))

    def off(self, acct, endpoint: str | None):
        """This browser's (`endpoint`), or every browser's (None)."""
        eps = self.endpoints(acct.name)
        self._save(acct.name, [e for e in eps if endpoint is not None and e != endpoint])

    def synced(self, acct):
        """(After a sync, on the account's thread.) Push to its browsers if there's more than before."""
        if acct.page_device:
            return
        now, before = (acct.unread, acct.unseen), self._last.get(acct.name)
        self._last[acct.name] = now
        if before is None or not (now[0] > before[0] or now[1] > before[1]):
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

    @staticmethod
    def what(acct) -> dict:
        """What a push was about, for the service worker to show."""
        if acct is None or acct.page_device:
            return {}
        n, m = acct.unread, acct.unseen
        if n:
            return {"title": "New messages" if n > 1 else "New message",
                    "body": f"{n} unread chats" if n > 1 else "1 unread chat", "url": "/app/messages"}
        if m:
            return {"title": "Notifications", "body": f"{m} new" if m > 1 else "1 new", "url": "/app/notifications"}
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
                "<button type=button class=quiet>Turn off in this browser</button></form></div>"
                + (f"<form method=post action=/app/notify/off>{csrf(sess)}"
                   "<input type=hidden name=back value=/app/settings/app>"
                   f"<p class=muted>Browsers getting them: {n} <button class=quiet>Turn off everywhere</button>"
                   "</p></form>" if n else ""))
