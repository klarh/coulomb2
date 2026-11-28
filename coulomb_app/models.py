"""Plain values passed between the controller and the UI (no heavy imports:
the page side of a browser build must not pull in the repo or sqlite3)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Post:
    id: str
    author: str
    when: int
    text: str
    mine: bool
