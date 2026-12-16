"""The sentence-transformers model, loaded on first use."""

from __future__ import annotations

import threading

CHUNK_TOKENS = 200
CHUNK_OVERLAP = 40


class EmbeddingUnavailable(RuntimeError):
    """Raised when the model cannot be loaded."""


class Embedder:
    def __init__(self, model_name: str, batch_size: int = 32):
        self.model_name = model_name
        self.batch_size = batch_size
        self._model = None
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def load(self):
        # The API can ask from several threads at once.
        with self._lock:
            if self._model is None:
                self._model = self._create()
        return self._model

    def _create(self):
        try:
            from sentence_transformers import SentenceTransformer
            from transformers.utils import logging as transformers_logging

            transformers_logging.set_verbosity_error()
            transformers_logging.disable_progress_bar()
            try:
                # Skips the round trip to the model hub when already cached.
                return SentenceTransformer(self.model_name, local_files_only=True)
            except Exception:
                return SentenceTransformer(self.model_name)
        except Exception as exc:
            raise EmbeddingUnavailable(f"Cannot load embedding model '{self.model_name}': {exc}") from exc

    def chunks(self, text: str) -> list[str]:
        """Overlapping windows small enough that the model reads all of each."""
        tokenizer = self.load().tokenizer
        offsets = tokenizer(
            text, add_special_tokens=False, return_offsets_mapping=True, verbose=False
        )["offset_mapping"]
        return windows(text, offsets)

    def encode(self, texts: list[str]) -> list[list[float]]:
        model = self.load()
        return model.encode(texts, batch_size=self.batch_size, show_progress_bar=False).tolist()


def windows(text: str, offsets: list[tuple[int, int]]) -> list[str]:
    """Cut text into windows of CHUNK_TOKENS, given each token's character span."""
    if not offsets:
        return []
    chunks = []
    for start in range(0, len(offsets), CHUNK_TOKENS - CHUNK_OVERLAP):
        window = offsets[start : start + CHUNK_TOKENS]
        chunks.append(text[window[0][0] : window[-1][1]])
        if start + CHUNK_TOKENS >= len(offsets):
            break
    return chunks
