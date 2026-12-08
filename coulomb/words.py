"""Words for search on a device (design C.B.7): folded for case and
accents; a word is found by its beginning. Scripts written without spaces
(CJK) give pairs of characters, so any two-character run is found."""

from __future__ import annotations

import re
import unicodedata

PREFIX = 10  # a word is found by its first 2..PREFIX characters (and longer queries by those)
WORDS_MAX = 400  # index keys an item at most
QUERY_TERMS = 8
_WORD = re.compile(r"\w+")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")


def normalize(text: str) -> str:
    """Case and accents folded: "Café" and "cafe" are the same word."""
    t = unicodedata.normalize("NFKD", text)
    return "".join(c for c in t if not unicodedata.combining(c)).casefold()


def words(text: str) -> list[str]:
    """The words of a text, folded. Scripts written without spaces (CJK)
    give their characters' pairs, so any two-character run is found."""
    out = []
    for w in _WORD.findall(normalize(text)):
        if _CJK.search(w):
            out += [w[i:i + 2] for i in range(max(len(w) - 1, 1))]
        else:
            out.append(w)
    return out


def word_keys(text: str) -> set[str]:
    """What an item is indexed under: each word's prefixes."""
    keys: set[str] = set()
    for w in words(text):
        keys.update(w[:k] for k in range(min(2, len(w)), min(len(w), PREFIX) + 1))
        if len(keys) >= WORDS_MAX:
            break
    return keys


def query_terms(q: str) -> list[str]:
    return list(dict.fromkeys(words(q)))[:QUERY_TERMS]


def matches(terms: list[str], text: str) -> bool:
    """Every term begins a word of `text` (as the index found it)."""
    have = words(text)
    return all(any(w.startswith(t) for w in have) for t in terms)


def checked(fetch, check, limit: int, before=None) -> tuple[list[dict], object]:
    """Search results an index proposes, kept only if they check out.

    `fetch(n, cursor)` gives up to n candidates [(place, candidate)] older
    than `cursor`, newest first; `check(candidate)` gives what to show (a
    dict, read as it is now) or None. Returns (up to `limit` of them, each
    with its "place"; the cursor for more, or None at the end)."""
    out: list[dict] = []
    cursor = before
    while len(out) < limit:
        rows = fetch(limit * 2, cursor)
        if not rows:
            return out, None
        for place, cand in rows:
            cursor = place
            y = check(cand)
            if y is not None:
                out.append({**y, "place": place})
                if len(out) == limit:
                    return out, cursor
    return out, cursor
