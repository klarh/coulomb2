"""The choices the user is offered, as (value, label): what's offered and
what it's called is decided here, apart from the pages (hosted.py,
web_chat.py) that draw them."""

from __future__ import annotations

from chat.search import DAYS, MAX_MB

# --- how much a device is trusted (C.K.2, C.L.7) ---

# this server, for a web account (its own device)
SERVER_TRUST = (("full", "Fully: it can read your messages and circles"),
                ("posts", "With posts only: messages and circles open in your browser"))

# --- what a device keeps (coulomb.keep) ---

KEEP_DAYS = tuple((d, "Everything" if d is None else f"Last {d} days") for d in (None, 30, 90, 365, 730))
KEEP_SPACE = tuple((m, "No limit" if m is None else f"Up to {m:,} MB") for m in (None, 100, 500, 1000, 5000, 20000))

# --- what a device indexes for search (chat.search) ---

SEARCH_KINDS = (("messages", "Messages"), ("circles", "Circle chats"), ("rooms", "Rooms"))
SEARCH_DAYS = tuple((d, "Everything" if d is None else f"Last {d} days") for d in DAYS)
SEARCH_SPACE = tuple((m, "No limit" if m is None else f"Up to {m} MB") for m in MAX_MB)
SEARCH_ANSWER = "Search for my other devices"


def search_remotes(hosts: list[dict]) -> list[tuple[str | None, str]]:
    """Where else to search: none, or one of my devices (`Search.hosts`)."""
    return [(None, "No other device")] + [(h["wid"], h["label"] or f"device {h['wid'][:6]}") for h in hosts]


def size(n: int) -> str:
    """A size in bytes, as shown."""
    return f"{n / 1_000_000:.1f} MB" if n >= 100_000 else f"{max(n // 1000, 0)} kB"
