"""Protect 5,375-tag RAM vocabulary loader and fuzzy/synonym tag mapper."""

from __future__ import annotations

import re
from importlib import resources
from typing import Any

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Helpful normalizations for common VLM / user phrasings onto Protect's ramTags table.
_SYNONYMS: dict[str, list[str]] = {
    "grey": ["gray"],
    "silver": ["silver", "gray"],
    "pickup": ["pickup", "truck"],
    "pick-up": ["pickup", "truck"],
    "pickup truck": ["pickup", "truck"],
    "van": ["van", "minivan"],
    "delivery van": ["delivery", "van"],
    "delivery truck": ["delivery", "truck"],
    "delivery driver": ["delivery", "person"],
    "mail carrier": ["postman", "delivery", "person"],
    "parcel": ["package", "box"],
    "cardboard box": ["box", "package"],
    "shipping box": ["box", "package"],
    "bicycle": ["bicycle", "bike"],
    "motorbike": ["motorcycle", "bike"],
    "suv": ["suv", "car", "vehicle"],
    "sedan": ["sedan", "car", "vehicle"],
    "coupe": ["coupe", "car", "vehicle"],
    "hatchback": ["hatchback", "car", "vehicle"],
    "minivan": ["minivan", "van", "vehicle"],
    "tesla": ["tesla", "car", "vehicle"],
    "man": ["man", "person"],
    "woman": ["woman", "person"],
    "child": ["child", "person"],
    "kid": ["child", "person"],
    "boy": ["boy", "person"],
    "girl": ["girl", "person"],
    "hoodie": ["hoodie", "sweatshirt"],
    "sneakers": ["sneaker", "shoe"],
    "sunglasses": ["sunglasses"],
    "backpack": ["backpack", "bag"],
    "handbag": ["handbag", "bag"],
    "stroller": ["stroller"],
    "dog": ["dog", "animal"],
    "cat": ["cat", "animal"],
    "deer": ["deer", "animal"],
    "bird": ["bird", "animal"],
    "raccoon": ["raccoon", "animal"],
    "coyote": ["coyote", "animal"],
    "squirrel": ["squirrel", "animal"],
    "chicken": ["chicken", "bird", "animal"],
}

# Search expansions express alternatives. Keep them out of observed event tags.
_CARRIERS = ("ups", "usps", "fedex", "amazon", "mail truck", "delivery")
_SEARCH_ALIASES = {
    **{word: ["truck", "van", "delivery", "box", "package"] for word in _CARRIERS},
    "predator": ["coyote", "fox", "owl", "eagle", "raccoon", "wolf", "bear", "snake"],
    **{word: ["chicken", "hen", "bird"] for word in ("chicken", "chickens", "rooster")},
    "hawk": ["bird"], "bobcat": ["animal"], "skunk": ["animal"], "opossum": ["animal"],
    "semi": ["truck", "vehicle"], "ev": ["car", "vehicle"],
    "jacket": ["jacket", "coat"], "hat": ["hat", "cap"],
}

# Stopwords we never want to map into noisy RAM tags from free-form sentences.
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have",
    "in", "into", "is", "it", "its", "near", "of", "on", "or", "out", "over", "the",
    "there", "this", "that", "to", "under", "up", "very", "was", "with", "walking",
    "driving", "parked", "standing", "sitting", "moving", "passing", "leaving",
    "entering", "arriving", "visible", "shown", "image", "frame", "scene", "view",
    "camera", "front", "back", "side", "left", "right", "top", "bottom", "one", "two",
    "wearing", "carrying", "holding", "pulling", "today", "yesterday", "last", "past",
    "hour", "hours", "night", "morning", "afternoon", "evening", "tonight", "minute",
})

_OBJECT_FILTER_WORDS: dict[str, frozenset[str]] = {
    "person": frozenset({
        "person", "people", "man", "men", "woman", "women", "child", "children",
        "kid", "kids", "boy", "girl", "pedestrian", "runner", "jogger", "walker",
        "driver", "worker", "visitor", "guest", "postman", "courier",
    }),
    "vehicle": frozenset({
        "vehicle", "vehicles", "car", "cars", "truck", "trucks", "suv", "suvs",
        "sedan", "van", "vans", "minivan", "pickup", "tesla", "toyota", "honda",
        "ford", "bmw", "mercedes", "audi", "rivian", "subaru", "chevrolet", "jeep",
        "porsche", "nissan", "hyundai", "kia", "volkswagen", "lexus", "mazda",
        "motorcycle", "motorbike", "scooter", "bike", "bicycle", "bus", "trailer", "ev", "semi",
    }),
    "animal": frozenset({
        "animal", "animals", "dog", "dogs", "cat", "cats", "pet", "pets", "bird",
        "birds", "deer", "bear", "coyote", "fox", "raccoon", "squirrel", "rabbit",
        "chicken", "chickens", "hen", "rooster", "puppy", "kitten", "wildlife", "predator",
        "owl", "eagle", "wolf", "snake", "hawk", "bobcat", "opossum", "skunk", "goat",
        "crow", "duck", "horse", "mouse", "rat", "raven", "turkey",
    }),
    "package": frozenset({
        "package", "packages", "parcel", "parcels", "box", "boxes", "envelope",
    }),
}


def _singular_variants(word: str) -> list[str]:
    out = [word]
    if len(word) > 4 and word.endswith("ies"):
        out.append(word[:-3] + "y")
    if len(word) > 4 and word.endswith("es"):
        out.append(word[:-2])
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        out.append(word[:-1])
    return out


class RamTagVocabulary:
    """Canonical Protect ramTags matcher (5,375 enabled tags)."""

    def __init__(self, tags: set[str] | None = None) -> None:
        if tags is None:
            data_file = resources.files("keystone.data").joinpath("ram_tags.txt")
            raw = data_file.read_text(encoding="utf-8")
            self.tags: frozenset[str] = frozenset(
                line.strip().lower() for line in raw.splitlines() if line.strip()
            )
        else:
            self.tags = frozenset(t.strip().lower() for t in tags if t.strip())

    def resolve_single(self, raw: str) -> list[str]:
        """Map one candidate tag/phrase to 0..N canonical Protect ramTag names."""
        cleaned = " ".join(_TOKEN_RE.findall(raw.lower())).strip()
        if not cleaned or cleaned in _STOPWORDS:
            return []

        found: list[str] = []
        if cleaned in self.tags:
            found.append(cleaned)
        for syn in _SYNONYMS.get(cleaned, []):
            if syn in self.tags and syn not in found:
                found.append(syn)
        if found:
            return found

        # Try singularizing the phrase or individual words
        for variant in _singular_variants(cleaned):
            if variant in self.tags and variant not in found:
                found.append(variant)
        if found:
            return found

        tokens = cleaned.split()
        if len(tokens) > 1:
            # Check adjacent bigrams first, then unigrams
            for i in range(len(tokens) - 1):
                bg = f"{tokens[i]} {tokens[i + 1]}"
                if bg in self.tags and bg not in found:
                    found.append(bg)
            for tok in tokens:
                if tok in _STOPWORDS or len(tok) < 2:
                    continue
                for variant in _singular_variants(tok):
                    if variant in self.tags and variant not in found:
                        found.append(variant)
                        break
                for syn in _SYNONYMS.get(tok, []):
                    if syn in self.tags and syn not in found:
                        found.append(syn)
        return found

    def map_event_tags(
        self,
        *,
        candidate_tags: list[str] | None = None,
        attributes: dict[str, Any] | None = None,
        description: str = "",
        object_class: str | None = None,
        max_tags: int = 20,
    ) -> list[dict[str, Any]]:
        """Build Protect-compatible `[{tag, confScore}, ...]` list validated against ramTags."""
        scored: dict[str, float] = {}

        def add(tag: str, score: float) -> None:
            if tag in self.tags:
                prev = scored.get(tag, 0.0)
                if score > prev:
                    scored[tag] = round(score, 4)

        # 1. Base object class (highest confidence — critical for Protect alarm matching)
        if object_class:
            for resolved in self.resolve_single(object_class):
                add(resolved, 0.99)

        # 2. Structured attributes from VLM (e.g., vehicle_color="red", vehicle_make="tesla")
        if isinstance(attributes, dict):
            for val in attributes.values():
                if isinstance(val, str) and val.strip():
                    for resolved in self.resolve_single(val):
                        add(resolved, 0.96)
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, str) and item.strip():
                            for resolved in self.resolve_single(item):
                                add(resolved, 0.94)

        # 3. Explicit VLM candidate tags
        for raw_tag in candidate_tags or []:
            if isinstance(raw_tag, str) and raw_tag.strip():
                for resolved in self.resolve_single(raw_tag):
                    add(resolved, 0.92)

        # 4. Extract any additional exact/bigram ramTags from the caption text
        if description:
            tokens = [t for t in _TOKEN_RE.findall(description.lower()) if t]
            for i in range(len(tokens) - 1):
                bg = f"{tokens[i]} {tokens[i + 1]}"
                if bg in self.tags:
                    add(bg, 0.85)
            for tok in tokens:
                if tok in _STOPWORDS or len(tok) < 3:
                    continue
                for variant in _singular_variants(tok):
                    if variant in self.tags:
                        add(variant, 0.82)
                        break

        ranked = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))[:max_tags]
        return [{"tag": tag, "confScore": score} for tag, score in ranked]

    def vehicle_tags(self, nickname: str) -> list[str]:
        """Extract vehicle descriptors from a household name such as Smith's Truck."""
        tags = self.resolve_single("vehicle")
        for token in _TOKEN_RE.findall(nickname.lower()):
            if token in _OBJECT_FILTER_WORDS["vehicle"]:
                tags.extend(self._query_tags(token))
        return list(dict.fromkeys(tags))

    def _query_tags(self, word: str) -> list[str]:
        tags = self.resolve_single(word)
        for variant in _singular_variants(word):
            tags.extend(tag for tag in _SEARCH_ALIASES.get(variant, []) if tag in self.tags)
        return list(dict.fromkeys(tags))

    def match_query_tags(self, query: str, *, max_entries: int = 8) -> list[dict[str, Any]]:
        """Extract `keyTags` for Protect NL_PARSE (required by Protect AI Trigger Alarms)."""
        tokens = _TOKEN_RE.findall((query or "").lower())
        results: list[dict[str, Any]] = []
        seen_words: set[str] = set()

        # Check bigrams first (e.g., "red tesla", "pickup truck") and also include
        # constituent unigram tags so queries match both phrase and single-word event tags.
        i = 0
        while i < len(tokens):
            if i + 1 < len(tokens):
                bg = f"{tokens[i]} {tokens[i + 1]}"
                if (bg in self.tags or bg in _SEARCH_ALIASES or bg in _SYNONYMS) and bg not in seen_words:
                    seen_words.add(bg)
                    phrase_tags = self._query_tags(bg)
                    for part in (tokens[i], tokens[i + 1]):
                        if part not in _STOPWORDS:
                            for t in self._query_tags(part):
                                if t not in phrase_tags:
                                    phrase_tags.append(t)
                    results.append({"matchedWord": bg, "tags": phrase_tags})
                    i += 2
                    continue
            tok = tokens[i]
            if tok not in _STOPWORDS and tok not in seen_words and len(tok) >= 2:
                matched = self._query_tags(tok)
                if matched:
                    seen_words.add(tok)
                    results.append({"matchedWord": tok, "tags": matched})
            i += 1
            if len(results) >= max_entries:
                break
        return results[:max_entries]

    @staticmethod
    def infer_object_types(query: str) -> list[str]:
        """Infer Protect objectTypes filter (person/vehicle/animal/package) from query words."""
        words = {v for w in _TOKEN_RE.findall((query or "").lower()) for v in _singular_variants(w)}
        return [
            kind
            for kind, vocab in _OBJECT_FILTER_WORDS.items()
            if not words.isdisjoint(vocab)
        ]
