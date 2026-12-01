"""The reaction picker's emoji (microblog.emoji) and what a reaction may be
(schema.reaction_key): any emoji, or a few words on one line."""

from microblog import emoji
from microblog.schema import REACTION_MAX, reaction_key


def test_the_whole_set_by_group_searchable_with_tones():
    labels = [g["label"] for g in emoji.GROUPS]
    assert labels[0] == "Smileys & Emotion" and "Flags" in labels and "Component" not in labels
    every = [e for g in emoji.GROUPS for e, _, _ in g["items"]]
    assert len(every) > 1800 and len(set(every)) == len(every)
    assert all(reaction_key(e) == e for e in every)  # (every emoji is a valid reaction, as is)
    assert [e for e, _, _ in emoji.search("grinning")][:2] == ["😀", "😃"]
    assert "🚀" in [e for e, _, _ in emoji.search("ROCKET")] and emoji.search("  ") == []
    assert [e for e, _, _ in emoji.search("cat face")][:1] == ["🐱"]
    takes = {e: t for g in emoji.GROUPS for e, _, t in g["items"]}
    assert takes["👍"] and takes["☝️"] and not takes["🏁"] and not takes["😀"]
    assert emoji.with_tone("👍", 3) == "👍🏽" and emoji.with_tone("☝️", 1) == "☝🏻"  # (the tone replaces VS16)
    assert emoji.with_tone("🏁", 3, takes["🏁"]) == "🏁" and emoji.with_tone("👍", 0) == "👍"
    assert emoji.group("flags")["label"] == "Flags" and emoji.group("nope") is emoji.GROUPS[0]


def test_what_a_reaction_may_be():
    assert REACTION_MAX == 16
    assert reaction_key("  Option   B ") == "Option B" and reaction_key("a\nb") == "a b"
    kiss = "\U0001F9D1\U0001F3FB\u200d\u2764\ufe0f\u200d\U0001F48B\u200d\U0001F9D1\U0001F3FC"
    assert len(kiss) == 10 and reaction_key(kiss) == kiss  # (the longest emoji)
    assert reaction_key("🏴\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F")  # (England: tag characters)
    for bad in ("", "   ", "x" * 17, "\u202eevil", "a\x00b", None, 3):
        assert reaction_key(bad) is None
