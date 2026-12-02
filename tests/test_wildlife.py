import asyncio
from unittest.mock import AsyncMock

import pytest

from keystone.ram_tags import RamTagVocabulary
from keystone.wildlife import SPECIES, WildlifeClassifier


def vector(i):
    result = [0.0] * 768
    result[i] = 1.0
    return result


@pytest.mark.parametrize(
    ("name", "tag", "predator"),
    [
        ("hawk", "bird", True),
        ("owl", "owl", True),
        ("chicken", "chicken", False),
        ("bobcat", "animal", True),
        ("deer", "deer", False),
    ],
)
async def test_classification_and_prompt_cache(name, tag, predator):
    embed = AsyncMock()
    embed.embed_text.side_effect = [vector(i) for i in range(len(SPECIES) + 3)]
    classifier = WildlifeClassifier(embed, RamTagVocabulary())
    crop = vector(SPECIES.index(name))
    a, b = await asyncio.gather(classifier.classify(crop), classifier.classify(crop))
    assert a == b
    assert (a.species, a.ram_tags, a.is_predator, a.confidence) == (name, (tag,), predator, 1)
    assert await classifier.classify(vector(767)) is None  # weak similarity
    ambiguous = crop.copy()
    ambiguous[(SPECIES.index(name) + 1) % len(SPECIES)] = 1.0
    assert await classifier.classify(ambiguous) is None
    crop[len(SPECIES)] = 1.0  # equally similar to an empty yard
    assert await classifier.classify(crop) is None
    assert embed.embed_text.await_count == len(SPECIES) + 3
