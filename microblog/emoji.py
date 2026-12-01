"""The reaction picker's emoji: Unicode's full set (emoji_data.py, generated
by scripts/gen_emoji.py) by group, searchable by name, with skin tones."""

from __future__ import annotations

from .emoji_data import GROUPS as _RAW

TONES = ("", "\U0001F3FB", "\U0001F3FC", "\U0001F3FD", "\U0001F3FE", "\U0001F3FF")  # (none, light … dark)
TONE_NAMES = ("no skin tone", "light", "medium-light", "medium", "medium-dark", "dark")
_ICONS = {"Smileys & Emotion": "😀", "People & Body": "👋", "Animals & Nature": "🐻", "Food & Drink": "🍔",
          "Travel & Places": "✈️", "Activities": "⚽", "Objects": "💡", "Symbols": "🔣", "Flags": "🏁"}


def _slug(label: str) -> str:
    return label.split()[0].lower()


GROUPS = [{"slug": _slug(label), "label": label, "icon": _ICONS.get(label, "•"),
           "items": [(f[0], f[1], len(f) > 2) for f in (line.split("\t") for line in lines.split("\n"))]}
          for label, lines in _RAW]
_BY_SLUG = {g["slug"]: g for g in GROUPS}
NAMES = {e: name for g in GROUPS for e, name, _ in g["items"]}


def group(slug: str) -> dict:
    return _BY_SLUG.get(slug) or GROUPS[0]


def with_tone(e: str, tone: int, takes: bool = True) -> str:
    """`e` in skin tone 1-5 (0: as is), where it takes one."""
    if not tone or not takes or not 0 < tone < len(TONES):
        return e
    rest = e[1:]
    return e[0] + TONES[tone] + rest.removeprefix("\ufe0f")


def search(q: str, limit: int = 240) -> list[tuple[str, str, bool]]:
    """Emoji whose name has every word of `q` (names starting with it first)."""
    words = q.lower().split()
    if not words:
        return []
    hits = [(e, name, t) for g in GROUPS for e, name, t in g["items"] if all(w in name.lower() for w in words)]
    hits.sort(key=lambda h: (not h[1].lower().startswith(words[0]), not f" {words[0]}" in f" {h[1].lower()}"))
    return hits[:limit]
