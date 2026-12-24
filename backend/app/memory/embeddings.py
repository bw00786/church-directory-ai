"""Production memory and retrieval: text embeddings.

Three tiers, in quality order, each falling through to the next on missing
config or a runtime error so production memory never stops working:

1. Voyage AI's `voyage-4-large` (`VOYAGE_API_KEY` set) -- highest-quality,
   paid API. Anthropic doesn't offer its own embeddings API and officially
   recommends Voyage AI (see
   https://platform.claude.com/docs/en/build-with-claude/embeddings).
2. `nomic-embed-text-v1.5` (Hugging Face, via sentence-transformers) --
   free, runs locally, no API key or network call required. Competitive
   retrieval quality with Voyage on English text at $0 marginal cost.
3. A deterministic local hashed bag-of-words embedding (the "hashing trick"
   + log-term-frequency weighting -- a real classic information-retrieval
   technique, not a placeholder) -- last resort, no ML dependency at all.

`embedding_provider` config ("auto" | "voyage" | "nomic" | "hashed") selects
the tier; "auto" (default) uses the best one available.

Production-memory embeddings carry the actual model/tier identity. Retrieval
filters by both identity and dimension; incompatible or unlabelled legacy
rows cannot appear in results. Re-embed legacy text with the migration CLI.
"""

from __future__ import annotations

import re
import threading
import time
import zlib
from dataclasses import dataclass

import numpy as np

from app.config import settings
from app.logging_config import get_logger

logger = get_logger(__name__)

_HASH_DIM = 256
_TOKEN_RE = re.compile(r"[a-z0-9]+")
# After a failed load of the local model, how long before it is tried again.
# Loading takes tens of seconds and a missing package fails the same way
# every time, so it is not retried on each call.
MODEL_RETRY_SECONDS = 300.0


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _bucket(token: str) -> int:
    # crc32 (not Python's str hash) so the mapping is stable across runs/processes.
    return zlib.crc32(token.encode("utf-8")) % _HASH_DIM


class _HashedTextEmbedder:
    """Deterministic hashed bag-of-words embedding -- last-resort tier, never fails."""

    dimension = _HASH_DIM

    def embed(self, text: str, input_type: str = "document") -> np.ndarray:
        vector = np.zeros(_HASH_DIM, dtype=float)
        for token in _tokenize(text):
            vector[_bucket(token)] += 1.0
        vector = np.log1p(vector)
        norm = np.linalg.norm(vector)
        return vector / norm if norm > 0 else vector


class _VoyageTextEmbedder:
    """Voyage AI embeddings. Raises if no API key or the call fails --
    tiering/fallback is the caller's (TextEmbedder's) responsibility."""

    def __init__(self) -> None:
        self._client = None

    def _get_client(self):
        if self._client is None:
            import voyageai  # imported lazily so other tiers have no hard dependency on it

            self._client = voyageai.Client(api_key=settings.voyage_api_key)
        return self._client

    def embed(self, text: str, input_type: str = "document") -> np.ndarray:
        """input_type: "document" when storing an observation, "query" when
        searching -- Voyage prepends a different instruction prefix for each,
        which measurably improves retrieval quality."""
        if not settings.voyage_api_key:
            raise RuntimeError("VOYAGE_API_KEY is not set")
        result = self._get_client().embed(
            [text], model=settings.voyage_embedding_model, input_type=input_type
        )
        return np.array(result.embeddings[0], dtype=float)


class _NomicTextEmbedder:
    """Locally-run nomic-embed-text-v1.5 (Hugging Face) via sentence-transformers.

    Free (no API key/network call), competitive retrieval quality. Loads the
    model (~550MB) once per process and caches it at class scope since
    loading is expensive; every subsequent embed() call is a local CPU/GPU
    forward pass. Uses `trust_remote_code=True` (this model ships custom
    modeling code) -- pin NOMIC_MODEL_REVISION to a specific commit in
    production to avoid trusting a moving target.

    Raises if sentence-transformers/the model can't be loaded or inference
    fails -- tiering/fallback is the caller's (TextEmbedder's) responsibility.
    """

    _model = None  # shared across instances: the (large) model loads once per process
    _load_lock = threading.Lock()
    _failed_at: float | None = None

    @classmethod
    def loaded(cls) -> bool:
        return cls._model is not None

    @classmethod
    def load_state(cls) -> str:
        if cls._model is not None:
            return "loaded"
        if cls._load_lock.locked():
            return "loading"
        return "failed" if cls._failed_at is not None else "not_loaded"

    def _get_model(self):
        cls = _NomicTextEmbedder
        if cls._model is not None:
            return cls._model
        # One load at a time: two concurrent loads would hold the model twice.
        with cls._load_lock:
            if cls._model is None:
                cls._model = self._load()
        return cls._model

    @staticmethod
    def _load():
        cls = _NomicTextEmbedder
        if cls._failed_at is not None and time.monotonic() - cls._failed_at < MODEL_RETRY_SECONDS:
            raise RuntimeError("local embedding model unavailable; the last load failed")
        try:
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(
                settings.nomic_model_name,
                trust_remote_code=True,
                revision=settings.nomic_model_revision or None,
            )
        except Exception:
            cls._failed_at = time.monotonic()
            raise
        cls._failed_at = None
        return model

    def embed(self, text: str, input_type: str = "document") -> np.ndarray:
        """input_type: nomic-embed-text-v1.5 requires a task-instruction
        prefix -- "search_document: " when storing, "search_query: " when
        searching -- this is how the model was trained/expects to be used."""
        prefix = "search_query: " if input_type == "query" else "search_document: "
        vector = self._get_model().encode(prefix + text, normalize_embeddings=True)
        return np.asarray(vector, dtype=float)


@dataclass(frozen=True)
class EmbeddedText:
    vector: np.ndarray
    space: str


class TextEmbedder:
    """Picks the best available embedding tier per `embedding_provider`."""

    def __init__(self) -> None:
        self._voyage = _VoyageTextEmbedder()
        self._nomic = _NomicTextEmbedder()
        self._hashed = _HashedTextEmbedder()
        self._warned: set = set()
        self.last_space: str | None = None

    def ready_without_loading(self) -> bool:
        """Can a query be embedded now without first loading the local model?
        The director's cycle asks this instead of paying for a cold load."""
        provider = settings.embedding_provider
        if provider == "nomic" or (provider == "auto" and not settings.voyage_api_key):
            return _NomicTextEmbedder.loaded()
        return True

    def warm(self) -> str:
        """Embed one short text so the first real call is not the slow one.
        Meant to run off the event loop before a service. Returns the
        embedding space that answered."""
        return self.embed_with_metadata("warm-up", input_type="query").space

    def status(self) -> dict:
        return {
            "provider": settings.embedding_provider,
            "space": self.last_space,
            "local_model": _NomicTextEmbedder.load_state(),
            "ready_without_loading": self.ready_without_loading(),
        }

    def embed(self, text: str, input_type: str = "document") -> np.ndarray:
        return self.embed_with_metadata(text, input_type).vector

    def embed_with_metadata(self, text: str, input_type: str = "document") -> EmbeddedText:
        provider = settings.embedding_provider
        voyage = (self._voyage, f"voyage:{settings.voyage_embedding_model}")
        nomic = (self._nomic, f"nomic:{settings.nomic_model_name}@{settings.nomic_model_revision or 'unpinned'}")
        tiers = {"hashed": [], "voyage": [voyage], "nomic": [nomic],
                 "auto": ([voyage] if settings.voyage_api_key else []) + [nomic]}
        if provider not in tiers:
            raise ValueError(f"Unknown embedding provider: {provider}")
        for embedder, space in tiers[provider]:
            vector = self._embed_or_none(embedder, text, input_type)
            if vector is not None:
                return self._embedded(vector, f"{space}:{vector.size}")
        vector = self._hashed.embed(text, input_type=input_type)
        return self._embedded(vector, "hashed:crc32-logtf-v1:256")

    def _embedded(self, vector: np.ndarray, space: str) -> EmbeddedText:
        self.last_space = space
        return EmbeddedText(vector, space)

    def _embed_or_none(self, embedder, text: str, input_type: str) -> np.ndarray | None:
        name = type(embedder).__name__
        try:
            vector = np.asarray(embedder.embed(text, input_type=input_type), dtype=float)
            if vector.ndim != 1 or not vector.size or not np.isfinite(vector).all():
                raise ValueError("Invalid embedding response")
        except Exception as error:
            # Once per kind of failure, not on every call: this runs for each
            # observation written and each director cycle.
            key = (name, type(error).__name__)
            if key not in self._warned:
                self._warned.add(key)
                logger.warning("%s embedding failed; falling back", name, exc_info=True)
            return None
        self._warned = {key for key in self._warned if key[0] != name}
        return vector


text_embedder = TextEmbedder()
