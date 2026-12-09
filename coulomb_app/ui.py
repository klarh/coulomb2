"""What the app's screens share: widgets, times, the forms and choices
(`app.CoulombApp` and each part's screens: `screens_chat`, `screens_microblog`)."""

from __future__ import annotations

import sys
import time

import toga

from microblog import render

from . import theme

AGGREGATE_CHOICES = (("", "Off"), ("index", "Index my posts"), ("serve", "Index and serve copies"))  # (profile.py)

WEB = sys.platform == "emscripten"
FAILED = object()  # run()'s result when the call raised (the message is in the status line)
REACTIONS = render.REACTIONS
BACKOFF = (5, 300)  # seconds: first retry, longest wait
POLL = (20, 120, 600)
LIVE = (4, 30)  # seconds between light chat checks (`receive`): a chat (or the list) open, otherwise
LOCK, GLOBE = "🔒", "🌐"  # end-to-end encrypted; anyone can read it
CHAT_PAGE = 50  # messages a chat shows at first, and each time "Earlier messages" adds
SHOWN_MAX = 2000  # messages a chat holds when scrolled back that far
RUN_MS = 5 * 60_000  # a sender's messages closer together than this show their name once  # seconds between background syncs: a conversation open, otherwise, longest after failures

VIEWS = (("home", "Home"), ("site", "Site"), ("people", "People"), ("messages", "Chat"), ("devices", "Devices"),
         ("publish", "Publish"), ("you", "You"))
ACCOUNT = ("devices", "publish", "you")  # (with circles, these are the account's own, behind ⚙)
# how much a new device is trusted: (admin: adds and removes devices, box: reads messages and circles)
SPACE = (("circle-feed", "Feed"), ("circle-chat", "Chat"), ("circle-members", "Members"))

# destination forms: (field, label, input: text | secret | switch | folder, hint) per kind, in the order shown
FORMS = {
    "GitHub": ("github", [("repo", "Repository", "text", "owner/name, e.g. you/site"),
                          ("branch", "Branch", "text", "the branch GitHub Pages serves, e.g. gh-pages"),
                          ("token", "Token", "secret", "fine-grained, this repository only, contents: read and write"),
                          ("api", "API URL", "text", "GitHub Enterprise only")]),
    "S3": ("s3", [("endpoint", "Endpoint URL", "text", None), ("bucket", "Bucket", "text", None),
                  ("region", "Region", "text", "e.g. us-east-1, or auto for R2"), ("prefix", "Prefix", "text", "optional"),
                  ("access_key", "Access key", "text", None), ("secret_key", "Secret key", "secret", None)]),
    "Folder on this device": ("folder", []),  # see folder_field: a path natively, a picker in a browser
}


CREATE, JOIN, RECOVER = ("Create a new identity", "Join my identity from another device",
                         "Recover with my recovery key")
FOLDER = "Folder on this device"
LATER = "Later"
INVITE = "An invite to a Coulomb host"


def ago(ms: int) -> str:
    s = max(0, int(time.time() - ms / 1000))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit}"
    return "now" if s < 10 else f"{s}s"


def when(ms: int) -> str:
    a = ago(ms)
    return "just now" if a == "now" else a + " ago"


def pill_for(st: dict) -> tuple[str, str]:
    """(short text, kind) for the header's publish pill."""
    rows = st.get("destinations") or []
    if st.get("summary", "").startswith("Waiting for a grant"):
        return "Waiting", "warn"
    if not rows:
        return "Only on this device", "warn"
    if st["published"]:
        return "Published", "ok"
    stuck = [r for r in rows if r["required"] and r["pending"] and r["error_kind"]]
    if stuck:
        k = stuck[0]["error_kind"]
        return {"offline": ("Offline · will retry", "warn"), "conflict": ("Retrying", "warn"),
                "waiting": ("Waiting for home", "warn"), "auth": ("Token refused", "err"),
                "occupied": ("Folder in use", "err"), "permission": ("Allow folder access", "warn"),
                "revoked": ("Device revoked", "err"),
                "missing": ("Not found", "err")}.get(k, ("Publish failed", "err"))
    return "Publishing…", "warn"


def _at(ms: int) -> str:
    """When, in the list of chats: the time today, else the day."""
    t = time.localtime(ms / 1000)
    return time.strftime("%H:%M" if t[:3] == time.localtime()[:3] else "%Y-%m-%d", t)


def _date(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ms / 1000))


def _day(ms: int) -> str:
    t = time.localtime(ms / 1000)
    if t[:3] == time.localtime()[:3]:
        return "Today"
    if t[:3] == time.localtime(time.time() - 86400)[:3]:
        return "Yesterday"
    return time.strftime("%Y-%m-%d", t)


def short_id(identity: str) -> str:
    return identity[:14] + "…" if len(identity) > 16 else identity


def device_label() -> str:
    """What a joining device calls itself on the granting device."""
    if WEB:
        return "browser"
    if sys.platform in ("android", "ios") or getattr(toga.platform, "current_platform", "") in ("android", "iOS"):
        return "phone"
    import socket

    return (socket.gethostname().split(".")[0] or "computer")[:40]


def readonly(value: str, multiline: bool = False):
    w = theme.text_area(3, value=value, readonly=True) if multiline else toga.TextInput(value=value, readonly=True)
    if WEB and not multiline:
        w._impl.native.setAttribute("readonly", "")
    return w

