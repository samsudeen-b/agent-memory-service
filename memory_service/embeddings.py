from collections.abc import Sequence
from math import hypot, isfinite
from threading import Lock
from typing import Protocol


DIMENSIONS = 384
MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
MODEL_REVISION = "c9745ed1d9f207416be6d2e6f8de32d1f16199bf"


class Embedder(Protocol):
    model: str
    revision: str

    def embed(self, text: str) -> Sequence[float]: ...


class MiniLMEmbedder:
    model = MODEL_NAME
    revision = MODEL_REVISION

    def __init__(self):
        self._model = None
        self._lock = Lock()

    def embed(self, text: str) -> Sequence[float]:
        with self._lock:
            if self._model is None:
                from sentence_transformers import SentenceTransformer

                self._model = SentenceTransformer(self.model, revision=self.revision, device="cpu",
                                                  local_files_only=True)
            return self._model.encode(text).tolist()


def unit_vector(embedder: Embedder, text: str) -> list[float]:
    values = [float(value) for value in embedder.embed(text)]
    if len(values) != DIMENSIONS or not all(map(isfinite, values)):
        raise ValueError(f"Embedding must have {DIMENSIONS} finite values")
    scale = max(map(abs, values))
    if not scale:
        raise ValueError("Embedding must have a nonzero norm")
    scaled = [value / scale for value in values]
    norm = hypot(*scaled)
    return [value / norm for value in scaled]
