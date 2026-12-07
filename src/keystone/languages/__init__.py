"""Query language profiles and preservation of quoted text and identifiers."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from . import de, nl


@dataclass(frozen=True)
class SearchLanguage:
    name: str
    detect_visual: Callable[[str, bool], bool]
    detect_temporal: Callable[[str], bool]
    is_visual_term: Callable[[str], bool]
    has_negation: Callable[[str], bool]
    is_proper_name: Callable[[re.Match[str]], bool]
    temporal_aliases: Callable[[str], Iterator[tuple[int, int, str]]]
    strip_command: Callable[[str], str]
    translate_visual: Callable[[str], str]


LANGUAGES = {
    "nl": SearchLanguage(
        nl.NAME,
        nl.detect_visual,
        nl.detect_temporal,
        nl.is_visual_term,
        nl.has_negation,
        nl.is_proper_name,
        nl.temporal_aliases,
        nl.strip_command,
        nl.translate_visual,
    ),
    "de": SearchLanguage(
        de.NAME,
        de.detect_visual,
        de.detect_temporal,
        de.is_visual_term,
        de.has_negation,
        de.is_proper_name,
        de.temporal_aliases,
        de.strip_command,
        de.translate_visual,
    ),
}
LANGUAGE_CODES = frozenset({"en", *LANGUAGES})

# Common separated Dutch registration forms contain both letters and digits.
_PLATE = (
    r"(?<![\w-])(?=[a-z0-9-]*[a-z])(?=[a-z0-9-]*[0-9])"
    r"[a-z0-9]{1,3}-[a-z0-9]{1,3}-[a-z0-9]{1,3}(?![\w-])"
)
_QUOTED = r""""[^"\n]+"|“[^”\n]+”|(?<!\w)'[^'\n]+'(?!\w)|‘[^’\n]+’"""

_TITLE_WORD = r"[A-ZÀ-ÖØ-Þ][\w’'-]*"
_NAME_JOINER = r"(?:van|de|der|den|het|ten|of|the|and)"
_TITLE_NAME = re.compile(
    rf"(?<![\w-]){_TITLE_WORD}(?:[^\S\n]+(?:{_NAME_JOINER}[^\S\n]+)*{_TITLE_WORD})+(?![\w-])"
)


def _protected_pattern(names: tuple[str, ...]) -> re.Pattern[str]:
    escaped_names = (
        re.escape(name.replace("’", "'")).replace("'", "['’]")
        for name in sorted(names, key=len, reverse=True)
        if name
    )
    nicknames = [rf"(?<!\w){name}(?!\w)" for name in escaped_names]
    return re.compile("|".join((_QUOTED, *nicknames, _PLATE)), re.IGNORECASE)


def protected_spans(
    query: str, names: tuple[str, ...], language: SearchLanguage
) -> Iterator[re.Match[str]]:
    """Keep quoted strings, known identifiers and likely full names together."""
    literals = list(_protected_pattern(names).finditer(query))
    by_position = iter(literals)
    literal = next(by_position, None)
    titles = []
    for title in _TITLE_NAME.finditer(query):
        while literal is not None and literal.end() <= title.start():
            literal = next(by_position, None)
        if (literal is None or title.end() <= literal.start()) and language.is_proper_name(title):
            titles.append(title)
    yield from sorted([*literals, *titles], key=lambda match: match.start())


def _evidence(profile: SearchLanguage, probe: str, *, visual_only: bool = False) -> int:
    """Characters of the query a profile reads as its own words or time phrases."""
    normalized = " ".join(token.strip(",.!?;:()[]{}").lower() for token in probe.split())
    score = sum(len(word) for word in normalized.split() if profile.is_visual_term(word))
    if visual_only:
        return score
    try:
        aliases = list(profile.temporal_aliases(normalized))
    except ValueError:
        return score
    return score + sum(
        end - start
        for start, end, alias in aliases
        if alias not in {normalized[start:end], "invalid_local_date"}
    )


def select_language(
    query: str,
    configured: str,
    default: str,
    names: tuple[str, ...],
    *,
    visual_only: bool = False,
    command_source: str = "",
) -> SearchLanguage | None:
    if configured != "auto":
        return LANGUAGES.get(configured)
    # Several profiles can claim shared words or dates ("5 oktober", "2-3-2026"); the one that
    # reads more of the query wins, and the first registered one wins a tie.
    best, best_score = None, -1
    for profile in LANGUAGES.values():
        parts = []
        end = 0
        for literal in protected_spans(query, names, profile):
            # Keep pieces on either side of a name from joining into a phrase.
            parts.extend((query[end : literal.start()], " _ "))
            end = literal.end()
        parts.append(query[end:])
        probe = "".join(parts)
        command_hint = profile.strip_command(command_source) != command_source
        if profile.detect_visual(probe, command_hint) or (
            not visual_only and profile.detect_temporal(probe)
        ):
            score = _evidence(profile, probe, visual_only=visual_only)
            if score > best_score:
                best, best_score = profile, score
    return best or LANGUAGES.get(default)


def translate_dictionary(query: str, language: SearchLanguage, names: tuple[str, ...]) -> str:
    parts: list[str] = []
    end = 0
    for literal in protected_spans(query, names, language):
        parts.extend((language.translate_visual(query[end : literal.start()]), literal[0]))
        end = literal.end()
    parts.append(language.translate_visual(query[end:]))
    return "".join(parts)
