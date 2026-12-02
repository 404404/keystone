"""Zero-shot animal crop classification in the existing CLIP embedding space."""

import asyncio
from dataclasses import dataclass

import numpy as np

from .embedder import Embedder, l2_normalize
from .ram_tags import RamTagVocabulary

SPECIES = (
    "bear",
    "bird",
    "cat",
    "chicken",
    "coyote",
    "crow",
    "deer",
    "dog",
    "duck",
    "eagle",
    "fox",
    "goat",
    "hen",
    "horse",
    "mouse",
    "owl",
    "rabbit",
    "raccoon",
    "rat",
    "raven",
    "snake",
    "squirrel",
    "turkey",
    "wolf",
    "hawk",
    "bobcat",
    "skunk",
    "opossum",
)
PREDATORS = frozenset(
    {"hawk", "owl", "eagle", "coyote", "fox", "raccoon", "bobcat", "snake", "bear", "wolf"}
)
_BACKGROUND = ("an empty yard outdoors", "a person outdoors", "a vehicle outdoors")


@dataclass(frozen=True)
class WildlifeResult:
    species: str
    confidence: float  # CLIP cosine similarity
    is_predator: bool
    ram_tags: tuple[str, ...]


class WildlifeClassifier:
    def __init__(self, embedder: Embedder, vocab: RamTagVocabulary) -> None:
        self.embedder = embedder
        self.vocab = vocab
        self._prompts: np.ndarray | None = None
        self._lock = asyncio.Lock()

    async def classify(self, embedding: list[float]) -> WildlifeResult | None:
        crop = l2_normalize(embedding)
        async with self._lock:
            if self._prompts is None:
                subjects = [f"a {s} outdoors" for s in SPECIES] + list(_BACKGROUND)
                vectors = []
                for subject in subjects:
                    vec = await self.embedder.embed_text(f"a security camera photo of {subject}")
                    vectors.append(l2_normalize(vec))
                self._prompts = np.asarray(vectors)
        scores = self._prompts @ crop
        candidates = scores[: len(SPECIES)]
        runner_up, best = np.argsort(candidates)[-2:]
        score = float(scores[best])
        # Conservative cosine gates. Abstain on weak or background-like crops.
        if (
            score <= 0.25
            or score - max(scores[len(SPECIES) :]) <= 0.04
            or score - candidates[runner_up] <= 0.01
        ):
            return None
        species = SPECIES[best]
        tag_options = (species, "bird", "eagle") if species == "hawk" else (species,)
        tag = next((t for t in (*tag_options, "animal") if t in self.vocab.tags), None)
        return WildlifeResult(species, score, species in PREDATORS, (tag,) if tag else ())
