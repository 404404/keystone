"""Protect 5,375-tag RAM vocabulary loader, longest-match n-gram mapper, and fallback helpers."""

from __future__ import annotations

import re
from importlib import resources
from typing import Any

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Minimal spelling/canonical normalizations — EVERY target tag MUST exist in Protect's ram_tags.txt.
_CANONICAL_NORMALIZATIONS: dict[str, list[str]] = {
    "grey": ["gray"],
    "silver": ["silver", "gray"],
    "pickup": ["truck"],
    "pick-up": ["truck"],
    "pickup truck": ["truck"],
    "van": ["van", "vehicle"],
    "delivery": ["deliver"],
    "delivery van": ["deliver", "van"],
    "delivery truck": ["deliver", "truck"],
    "delivery driver": ["deliver", "driver", "person"],
    "mail carrier": ["deliver", "mailbox", "person"],
    "parcel": ["package", "box"],
    "cardboard box": ["cardboard box", "box", "package"],
    "shipping box": ["cardboard box", "box", "package"],
    "bicycle": ["bicycle"],
    "bike": ["bicycle"],
    "motorbike": ["motorcycle"],
    "suv": ["suv", "car", "vehicle"],
    "sedan": ["sedan", "car", "vehicle"],
    "coupe": ["car", "vehicle"],
    "hatchback": ["car", "vehicle"],
    "minivan": ["van", "vehicle"],
    "tesla": ["tesla", "car", "vehicle"],
    "man": ["man", "person"],
    "woman": ["woman", "person"],
    "child": ["child", "person"],
    "kid": ["child", "person"],
    "boy": ["boy", "person"],
    "girl": ["girl", "person"],
    "hoodie": ["hoodie", "sweatshirt"],
    "sneakers": ["shoe"],
    "backpack": ["backpack", "bag"],
    "handbag": ["handbag", "bag"],
    "dog": ["dog", "animal"],
    "cat": ["cat", "animal"],
    "deer": ["deer", "animal"],
    "bird": ["bird", "animal"],
    "raccoon": ["raccoon", "animal"],
    "coyote": ["coyote", "animal"],
    "squirrel": ["squirrel", "animal"],
    "chicken": ["chicken", "bird", "animal"],
}

# Domain-specific security search expansions for ambiguous/non-visual concepts (e.g. carrier
# brands or "predator" which in general English collides with the sci-fi movie). Kept strictly
# out of observed event tags, and every target is validated against Protect's ram_tags.txt.
_CARRIERS = ("ups", "usps", "fedex", "amazon", "mail truck", "delivery")
_DOMAIN_SEARCH_EXPANSIONS: dict[str, list[str]] = {
    **{word: ["truck", "van", "deliver", "box", "package"] for word in _CARRIERS},
    "predator": ["coyote", "fox", "owl", "eagle", "raccoon", "wolf", "bear", "snake"],
    **{word: ["chicken", "hen", "bird"] for word in ("chicken", "chickens", "rooster")},
    "hawk": ["eagle", "falcon", "bird"],
    "bobcat": ["animal"],
    "skunk": ["animal"],
    "opossum": ["animal"],
    "semi": ["truck", "vehicle"],
    "ev": ["car", "vehicle"],
    "jacket": ["jacket", "coat"],
    "hat": ["hat", "cap"],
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

# Lexical fallback for environments without the CLIP semantic object-type classifier.
_OBJECT_FILTER_WORDS: dict[str, frozenset[str]] = {
    "person": frozenset({
        "person", "people", "man", "men", "woman", "women", "child", "children",
        "kid", "kids", "boy", "girl", "pedestrian", "runner", "jogger", "walker",
        "driver", "worker", "visitor", "guest", "postman", "courier", "plumber",
        "electrician", "gardener", "technician", "contractor",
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
        "owl", "eagle", "falcon", "wolf", "snake", "hawk", "bobcat", "opossum", "skunk",
        "goat", "crow", "duck", "horse", "mouse", "rat", "raven", "turkey", "retriever",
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
        self.max_ngram = max((len(t.split()) for t in self.tags), default=1)
        self.max_ngram = min(self.max_ngram, 4)

    def resolve_single(self, raw: str) -> list[str]:
        """Map one candidate tag/phrase to 0..N canonical Protect ramTag names."""
        cleaned = " ".join(_TOKEN_RE.findall(raw.lower())).strip()
        if not cleaned or cleaned in _STOPWORDS:
            return []

        found: list[str] = []
        if cleaned in self.tags:
            found.append(cleaned)
        for syn in _CANONICAL_NORMALIZATIONS.get(cleaned, []):
            if syn in self.tags and syn not in found:
                found.append(syn)
        if found:
            return found

        for variant in _singular_variants(cleaned):
            if variant in self.tags and variant not in found:
                found.append(variant)
        if found:
            return found

        tokens = cleaned.split()
        if len(tokens) > 1:
            # Longest-match n-grams (up to 4 words, e.g. "black leather jacket") first.
            max_n = min(self.max_ngram, len(tokens))
            for n in range(max_n, 1, -1):
                for i in range(len(tokens) - n + 1):
                    gram = " ".join(tokens[i : i + n])
                    if gram in self.tags and gram not in found:
                        found.append(gram)
            for tok in tokens:
                if tok in _STOPWORDS or len(tok) < 2:
                    continue
                for variant in _singular_variants(tok):
                    if variant in self.tags and variant not in found:
                        found.append(variant)
                        break
                for syn in _CANONICAL_NORMALIZATIONS.get(tok, []):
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
        """Build Protect-compatible ``[{tag, confScore}, ...]`` list validated against ramTags."""
        scored: dict[str, float] = {}

        def add(tag: str, score: float) -> None:
            if tag in self.tags:
                prev = scored.get(tag, 0.0)
                if score > prev:
                    scored[tag] = round(score, 4)

        if object_class:
            for resolved in self.resolve_single(object_class):
                add(resolved, 0.99)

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

        for raw_tag in candidate_tags or []:
            if isinstance(raw_tag, str) and raw_tag.strip():
                for resolved in self.resolve_single(raw_tag):
                    add(resolved, 0.92)

        if description:
            tokens = [t for t in _TOKEN_RE.findall(description.lower()) if t]
            max_n = min(self.max_ngram, len(tokens))
            for n in range(max_n, 1, -1):
                for i in range(len(tokens) - n + 1):
                    gram = " ".join(tokens[i : i + n])
                    if gram in self.tags:
                        add(gram, 0.87 if n >= 3 else 0.85)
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
            tags.extend(tag for tag in _DOMAIN_SEARCH_EXPANSIONS.get(variant, []) if tag in self.tags)
        return list(dict.fromkeys(tags))

    def domain_expansion(self, phrase: str) -> list[str]:
        """Return validated domain-specific tags for ambiguous home-security terms."""
        cleaned = " ".join(_TOKEN_RE.findall(phrase.lower())).strip()
        if not cleaned:
            return []
        tags: list[str] = []
        for variant in _singular_variants(cleaned):
            for tag in _DOMAIN_SEARCH_EXPANSIONS.get(variant, []):
                if tag in self.tags and tag not in tags:
                    tags.append(tag)
        return tags

    def match_exact_ngrams(self, query: str, *, max_entries: int = 8) -> list[dict[str, Any]]:
        """Greedy longest-match (4->1 word) lookup strictly against Protect's 5,375 ramTags."""
        tokens = _TOKEN_RE.findall((query or "").lower())
        results: list[dict[str, Any]] = []
        seen_words: set[str] = set()
        i = 0
        while i < len(tokens) and len(results) < max_entries:
            matched_len = 0
            max_n = min(self.max_ngram, len(tokens) - i)
            for n in range(max_n, 1, -1):
                gram = " ".join(tokens[i : i + n])
                if gram in self.tags and gram not in seen_words:
                    seen_words.add(gram)
                    phrase_tags = [gram]
                    # Also include shorter valid sub-tags (e.g. "black leather jacket" -> "leather jacket", "jacket")
                    for sub_n in range(n - 1, 0, -1):
                        for j in range(n - sub_n + 1):
                            sub = " ".join(tokens[i + j : i + j + sub_n])
                            if sub not in _STOPWORDS and sub in self.tags and sub not in phrase_tags:
                                phrase_tags.append(sub)
                    results.append({"matchedWord": gram, "tags": phrase_tags})
                    matched_len = n
                    break
            if matched_len:
                i += matched_len
                continue

            tok = tokens[i]
            if tok not in _STOPWORDS and tok not in seen_words and len(tok) >= 2:
                matched = [v for v in _singular_variants(tok) if v in self.tags]
                if not matched:
                    matched = [
                        s
                        for s in _CANONICAL_NORMALIZATIONS.get(tok, [])
                        if s in self.tags
                    ]
                if matched:
                    seen_words.add(tok)
                    results.append({"matchedWord": tok, "tags": list(dict.fromkeys(matched))})
            i += 1
        return results[:max_entries]

    def match_query_tags(self, query: str, *, max_entries: int = 8) -> list[dict[str, Any]]:
        """Lexical fallback ``keyTags`` extraction (longest-match n-grams + domain expansions)."""
        tokens = _TOKEN_RE.findall((query or "").lower())
        results: list[dict[str, Any]] = []
        seen_words: set[str] = set()

        i = 0
        while i < len(tokens) and len(results) < max_entries:
            matched_len = 0
            max_n = min(self.max_ngram, len(tokens) - i)
            for n in range(max_n, 1, -1):
                gram = " ".join(tokens[i : i + n])
                if (
                    gram in self.tags
                    or gram in _DOMAIN_SEARCH_EXPANSIONS
                    or gram in _CANONICAL_NORMALIZATIONS
                ) and gram not in seen_words:
                    seen_words.add(gram)
                    phrase_tags = self._query_tags(gram)
                    for sub_n in range(n - 1, 0, -1):
                        for j in range(n - sub_n + 1):
                            sub = " ".join(tokens[i + j : i + j + sub_n])
                            if sub not in _STOPWORDS:
                                for t in self._query_tags(sub):
                                    if t not in phrase_tags:
                                        phrase_tags.append(t)
                    if phrase_tags:
                        results.append({"matchedWord": gram, "tags": phrase_tags})
                    matched_len = n
                    break
            if matched_len:
                i += matched_len
                continue

            tok = tokens[i]
            if tok not in _STOPWORDS and tok not in seen_words and len(tok) >= 2:
                matched = self._query_tags(tok)
                if matched:
                    seen_words.add(tok)
                    results.append({"matchedWord": tok, "tags": matched})
            i += 1
        return results[:max_entries]

    @staticmethod
    def infer_object_types(query: str) -> list[str]:
        """Lexical fallback for Protect objectTypes (person/vehicle/animal/package)."""
        words = {v for w in _TOKEN_RE.findall((query or "").lower()) for v in _singular_variants(w)}
        return [
            kind
            for kind, vocab in _OBJECT_FILTER_WORDS.items()
            if not words.isdisjoint(vocab)
        ]
