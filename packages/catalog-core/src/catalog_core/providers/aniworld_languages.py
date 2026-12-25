"""AniWorld language evidence shared by discovery and local resolution."""

from collections.abc import Mapping

# AniWorld config.py and episode.py; not interchangeable with s.to.
LANGUAGES = {"1": "de-dub", "2": "en-sub", "3": "de-sub", "4": "en-dub"}
LEGACY_FLAGS = {
    "german.svg": "de-dub",
    "japanese-german.svg": "de-sub",
    "japanese-english.svg": "en-sub",
    "english.svg": "en-dub",
}
# Redesigned episode pages expose the same tracks through track keys/labels.
TRACK_LANGUAGES = {
    "de": "de-dub",
    "ja+de": "de-sub",
    "ja+en": "en-sub",
    "en": "en-dub",
}
LANGUAGE_LABELS = {
    "Deutsch · Synchron": "de-dub",
    "Deutsch · Untertitel": "de-sub",
    "Englisch · Untertitel": "en-sub",
    "Englisch · Synchron": "en-dub",
}


def button_language(attrs: Mapping[str, str | None]) -> str | None:
    """An explicit but unknown ID must not fall through to a guessed track."""
    for key, labels in (
        ("data-language-id", LANGUAGES),
        ("data-track-key", TRACK_LANGUAGES),
        ("data-language-label", LANGUAGE_LABELS),
    ):
        if key in attrs:
            return labels.get(attrs[key] or "")
    return None
