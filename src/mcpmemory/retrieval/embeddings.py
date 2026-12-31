"""Optional local embeddings with on-demand loading and automatic idle unload (F13).

Pure-Python default backend (`HashingLocalEmbeddingBackend`) keeps default installs
lightweight with zero mandatory ML packages or paid external APIs.
"""

import hashlib
import importlib.util
import math
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from mcpmemory.domain.errors import ValidationDomainError

DEFAULT_MODEL_NAME = "local-ngram-hash"
DEFAULT_MODEL_REVISION = "v1"
DEFAULT_DIMENSIONS = 128
DEFAULT_IDLE_TIMEOUT_SECONDS = 120.0
_TOKEN_RE = re.compile(r"[a-z0-9_.:/-]+")


@dataclass(frozen=True)
class EmbeddingModelSpec:
    """Identity and geometry contract shared by indexing and query vectors."""

    model_name: str
    model_revision: str
    dimensions: int
    normalized: bool = True

    def __post_init__(self) -> None:
        if not self.model_name.strip():
            raise ValidationDomainError(
                "invalid_embedding_spec",
                "model_name não pode ser vazio.",
            )
        if not self.model_revision.strip():
            raise ValidationDomainError(
                "invalid_embedding_spec",
                "model_revision não pode ser vazio.",
            )
        if self.dimensions < 1 or self.dimensions > 4096:
            raise ValidationDomainError(
                "invalid_embedding_spec",
                "dimensions deve estar entre 1 e 4096.",
            )
        if not self.normalized:
            raise ValidationDomainError(
                "invalid_embedding_spec",
                "Vetores de embedding devem ser normalizados (L2).",
            )


@dataclass(frozen=True)
class EmbedderStatus:
    """Observable lifecycle status for an idle-managed local embedder."""

    model_name: str
    model_revision: str
    dimensions: int
    is_loaded: bool
    idle_timeout_seconds: float
    load_count: int
    unload_count: int
    embed_calls: int


class LocalEmbeddingBackend(Protocol):
    """Protocol implemented by local on-demand embedding backends."""

    @property
    def spec(self) -> EmbeddingModelSpec: ...

    @property
    def is_loaded(self) -> bool: ...

    def load(self) -> None: ...

    def unload(self) -> None: ...

    def embed_texts(self, texts: Sequence[str]) -> list[tuple[float, ...]]: ...


def l2_normalize(values: Sequence[float]) -> tuple[float, ...]:
    """Validate finiteness and return an L2-normalized tuple of floats."""
    if not values:
        raise ValidationDomainError("invalid_vector", "Vetor de embedding não pode ser vazio.")
    cleaned: list[float] = []
    sum_sq = 0.0
    for val in values:
        fval = float(val)
        if not math.isfinite(fval):
            raise ValidationDomainError("invalid_vector", "Vetor contém valor não finito.")
        cleaned.append(fval)
        sum_sq += fval * fval
    norm = math.sqrt(sum_sq)
    if norm <= 1e-12:
        # Return a tiny deterministic basis only if explicitly handled by caller; reject here.
        raise ValidationDomainError("invalid_vector", "Vetor de embedding possui norma zero.")
    return tuple(v / norm for v in cleaned)


def validate_vector_for_spec(
    vector: Sequence[float],
    spec: EmbeddingModelSpec,
) -> tuple[float, ...]:
    """Verify dimension match, finiteness and approximate unit norm for a vector."""
    if len(vector) != spec.dimensions:
        raise ValidationDomainError(
            "invalid_vector",
            f"Dimensão do vetor ({len(vector)}) difere do modelo ({spec.dimensions}).",
        )
    return l2_normalize(vector)


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if len(a) != len(b) or not a:
        raise ValidationDomainError(
            "invalid_vector",
            "Vetores devem ter o mesmo tamanho não vazio para calcular similaridade.",
        )
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b, strict=True):
        fx = float(x)
        fy = float(y)
        dot += fx * fy
        norm_a += fx * fx
        norm_b += fy * fy
    denom = math.sqrt(norm_a) * math.sqrt(norm_b)
    if denom <= 1e-12:
        return 0.0
    return dot / denom


def _normalize_text(raw: str) -> str:
    decomposed = unicodedata.normalize("NFKD", raw.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _extract_features(raw: str) -> list[tuple[str, float]]:
    normalized = _normalize_text(raw)
    tokens = _TOKEN_RE.findall(normalized)
    features: list[tuple[str, float]] = []
    for tok in tokens:
        features.append((f"w:{tok}", 2.0))
        if len(tok) >= 4:
            features.append((f"s:{tok[:4]}", 1.2))
        if len(tok) >= 3:
            for size in (3, 4):
                if len(tok) >= size:
                    for idx in range(len(tok) - size + 1):
                        features.append((f"g{size}:{tok[idx : idx + size]}", 0.55))
    return features


def _hash_feature(feature: str, dimensions: int) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    bucket = int.from_bytes(digest[:4], "little") % dimensions
    sign = 1.0 if (digest[4] & 1) == 0 else -1.0
    return bucket, sign


class HashingLocalEmbeddingBackend:
    """Zero-dependency deterministic local embedding backend using signed feature hashing."""

    def __init__(
        self,
        *,
        model_name: str = DEFAULT_MODEL_NAME,
        model_revision: str = DEFAULT_MODEL_REVISION,
        dimensions: int = DEFAULT_DIMENSIONS,
    ) -> None:
        self._spec = EmbeddingModelSpec(
            model_name=model_name,
            model_revision=model_revision,
            dimensions=dimensions,
            normalized=True,
        )
        self._loaded = False
        self._cache: dict[str, tuple[float, ...]] | None = None

    @property
    def spec(self) -> EmbeddingModelSpec:
        return self._spec

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    def load(self) -> None:
        self._cache = {}
        self._loaded = True

    def unload(self) -> None:
        if self._cache is not None:
            self._cache.clear()
        self._cache = None
        self._loaded = False

    def embed_texts(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        if not self._loaded or self._cache is None:
            self.load()
        assert self._cache is not None  # noqa: S101
        dims = self._spec.dimensions
        vectors: list[tuple[float, ...]] = []
        for text in texts:
            cached = self._cache.get(text)
            if cached is not None:
                vectors.append(cached)
                continue
            acc = [0.0] * dims
            features = _extract_features(text)
            if not features:
                acc[0] = 1.0
            else:
                for feat, weight in features:
                    bucket, sign = _hash_feature(feat, dims)
                    acc[bucket] += sign * weight
            vec = l2_normalize(acc)
            self._cache[text] = vec
            vectors.append(vec)
        return vectors


class IdleManagedEmbedder:
    """Thread-safe wrapper loading a local embedder on demand and unloading when idle."""

    def __init__(
        self,
        backend: LocalEmbeddingBackend,
        *,
        idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        start_timer: bool = True,
    ) -> None:
        if idle_timeout_seconds <= 0:
            raise ValidationDomainError(
                "invalid_idle_timeout",
                "idle_timeout_seconds deve ser positivo.",
            )
        self._backend = backend
        self._idle_timeout_seconds = idle_timeout_seconds
        self._clock = clock
        self._start_timer = start_timer
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None
        self._last_used_at: float | None = None
        self._load_count = 0
        self._unload_count = 0
        self._embed_calls = 0

    @property
    def spec(self) -> EmbeddingModelSpec:
        return self._backend.spec

    @property
    def is_loaded(self) -> bool:
        with self._lock:
            return self._backend.is_loaded

    def _cancel_timer_unlocked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm_timer_unlocked(self) -> None:
        self._cancel_timer_unlocked()
        if not self._start_timer:
            return
        timer = threading.Timer(self._idle_timeout_seconds, self.maybe_unload_if_idle)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def embed_texts(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        """Lazily load backend if needed, compute normalized embeddings and refresh idle timer."""
        with self._lock:
            if not self._backend.is_loaded:
                self._backend.load()
                self._load_count += 1
            vectors = self._backend.embed_texts(texts)
            self._embed_calls += 1
            self._last_used_at = self._clock()
            self._arm_timer_unlocked()
            return vectors

    def maybe_unload_if_idle(self) -> bool:
        """Unload backend resources if elapsed idle time reached `idle_timeout_seconds`."""
        with self._lock:
            if not self._backend.is_loaded or self._last_used_at is None:
                return False
            if (self._clock() - self._last_used_at) < self._idle_timeout_seconds:
                return False
            self._cancel_timer_unlocked()
            self._backend.unload()
            self._unload_count += 1
            return True

    def unload(self) -> bool:
        """Immediately release loaded backend resources."""
        with self._lock:
            self._cancel_timer_unlocked()
            if not self._backend.is_loaded:
                return False
            self._backend.unload()
            self._unload_count += 1
            return True

    def status(self) -> EmbedderStatus:
        """Return current lifecycle and usage counters without loading the model."""
        with self._lock:
            return EmbedderStatus(
                model_name=self._backend.spec.model_name,
                model_revision=self._backend.spec.model_revision,
                dimensions=self._backend.spec.dimensions,
                is_loaded=self._backend.is_loaded,
                idle_timeout_seconds=self._idle_timeout_seconds,
                load_count=self._load_count,
                unload_count=self._unload_count,
                embed_calls=self._embed_calls,
            )


def create_local_embedder(
    *,
    model_name: str | None = None,
    dimensions: int = DEFAULT_DIMENSIONS,
    idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    start_timer: bool = True,
) -> IdleManagedEmbedder:
    """Create a local-only idle-managed embedder; never falls back to paid external APIs."""
    selected = (model_name or DEFAULT_MODEL_NAME).strip()
    if selected.startswith("fastembed:"):
        if importlib.util.find_spec("fastembed") is None:
            raise ValidationDomainError(
                "embedding_model_unavailable",
                "Pacote opcional 'fastembed' não instalado. Use o modelo local padrão "
                f"'{DEFAULT_MODEL_NAME}' ou instale fastembed manualmente.",
            )
        raise ValidationDomainError(
            "embedding_model_unavailable",
            "Integração direta com 'fastembed:' ainda não configurada neste ambiente.",
        )
    if selected.startswith("st:"):
        if importlib.util.find_spec("sentence_transformers") is None:
            raise ValidationDomainError(
                "embedding_model_unavailable",
                "Pacote opcional 'sentence-transformers' não instalado. Use o modelo local "
                f"padrão '{DEFAULT_MODEL_NAME}' ou instale manualmente.",
            )
        raise ValidationDomainError(
            "embedding_model_unavailable",
            "Integração direta com 'st:' ainda não configurada neste ambiente.",
        )
    backend = HashingLocalEmbeddingBackend(
        model_name=selected,
        model_revision=DEFAULT_MODEL_REVISION,
        dimensions=dimensions,
    )
    return IdleManagedEmbedder(
        backend,
        idle_timeout_seconds=idle_timeout_seconds,
        clock=clock,
        start_timer=start_timer,
    )
