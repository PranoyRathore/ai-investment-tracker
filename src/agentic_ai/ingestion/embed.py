"""Create vectors and save them through database/passages.py.

All embedding calls go through one Embedder, so the provider can change later. The worker
paces itself with its own per-minute count rather than waiting for rate-limit errors, and
treats a daily-quota rejection as a pause until the quota resets.
"""

import hashlib
import logging
import os
import re
import time
from collections import deque

import numpy as np

from agentic_ai.config import cached_config

log = logging.getLogger("agentic_ai.ingestion")


class RateLimited(Exception):
    """The per-minute limit was hit; wait a minute and try again."""


class QuotaExhausted(Exception):
    """The daily quota is used up; wait for the reset at midnight Pacific time."""


class RateLimiter:
    """Allows at most `per_minute` items in any 60-second window."""

    def __init__(self, per_minute: int, clock=time.monotonic, sleep=time.sleep):
        self.per_minute = max(1, per_minute)
        self.events: deque[tuple[float, int]] = deque()
        self.clock, self.sleep = clock, sleep

    def _used(self, now: float) -> int:
        while self.events and now - self.events[0][0] >= 60:
            self.events.popleft()
        return sum(n for _, n in self.events)

    def acquire(self, n: int = 1) -> None:
        n = min(n, self.per_minute)
        while True:
            now = self.clock()
            if self._used(now) + n <= self.per_minute:
                self.events.append((now, n))
                return
            wait = 60 - (now - self.events[0][0]) + 0.05
            self.sleep(max(wait, 0.05))


def _normalize(vectors: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms == 0] = 1
    return (vectors / norms).astype(np.float32)


def _classify_error(error: Exception) -> Exception | None:
    text = str(error)
    if "429" in text or "RESOURCE_EXHAUSTED" in text or "quota" in text.lower():
        if re.search(r"per ?day|PerDay|daily", text, re.I):
            return QuotaExhausted(text[:1500])
        return RateLimited(text[:1500])
    return None


class GeminiEmbedder:
    """Google's Gemini embedding API, through langchain-google-genai."""

    def __init__(self, cfg: dict | None = None):
        cfg = cfg or cached_config("ingestion")["embedding"]
        from langchain_google_genai import GoogleGenerativeAIEmbeddings

        self.model = cfg["model"]
        self.dimensions = cfg.get("dimensions", 768)
        self.document_format = cfg.get("document_format", "{text}")
        self.query_format = cfg.get("query_format", "{query}")
        self.client = GoogleGenerativeAIEmbeddings(
            model=self.model if "/" in self.model else f"models/{self.model}",
            output_dimensionality=self.dimensions,
        )

    def embed_documents(self, items: list[tuple[str, str]]) -> np.ndarray:
        texts = [self.document_format.format(title=title, text=text) for title, text in items]
        try:
            vectors = self.client.embed_documents(
                texts, batch_size=len(texts), output_dimensionality=self.dimensions
            )
        except Exception as e:
            raise _classify_error(e) or e
        if len(vectors) != len(texts):
            raise RuntimeError(f"Expected {len(texts)} vectors, got {len(vectors)}")
        return _normalize(np.asarray(vectors, dtype=np.float32))

    def embed_query(self, query: str) -> np.ndarray:
        try:
            vector = self.client.embed_query(
                self.query_format.format(query=query), output_dimensionality=self.dimensions
            )
        except Exception as e:
            raise _classify_error(e) or e
        return _normalize(np.asarray([vector], dtype=np.float32))[0]


class LocalEmbedder:
    """A local embedding model run with fastembed (ONNX, no PyTorch): no API, no quota and no
    cost. The weights are downloaded once into models/. Passages are embedded longest-last,
    so each batch holds texts of similar length and less padding is computed."""

    is_local = True

    def __init__(self, cfg: dict | None = None):
        cfg = cfg or cached_config("ingestion")["embedding"]
        from fastembed import TextEmbedding

        from agentic_ai.config import ROOT

        self.model = cfg["model"]
        self.dimensions = cfg.get("dimensions", 768)
        self.document_format = cfg.get("document_format", "{title}\n{text}")
        self.batch_size = cfg.get("model_batch_size", 32)
        self.client = TextEmbedding(self.model, cache_dir=str(ROOT / cfg.get("cache_dir", "models")),
                                    threads=cfg.get("threads") or os.cpu_count())

    def embed_documents(self, items: list[tuple[str, str]]) -> np.ndarray:
        texts = [self.document_format.format(title=title, text=text).strip() for title, text in items]
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        vectors = list(self.client.embed([texts[i] for i in order], batch_size=self.batch_size))
        out = np.zeros((len(texts), self.dimensions), dtype=np.float32)
        for slot, i in enumerate(order):
            out[i] = vectors[slot]
        if out.shape[1] != self.dimensions:
            raise RuntimeError(f"{self.model} returned {out.shape[1]} dimensions, expected {self.dimensions}")
        return _normalize(out)

    def embed_query(self, query: str) -> np.ndarray:
        # query_embed adds the model's own search instruction (for bge models).
        vector = next(iter(self.client.query_embed([query])))
        return _normalize(np.asarray([vector], dtype=np.float32))[0]


class FakeEmbedder:
    """A deterministic stand-in for tests: hashed word counts, so passages that share words
    are close. It makes no network calls."""

    model = "fake-embedder"

    def __init__(self, dimensions: int = 768):
        self.dimensions = dimensions

    def _vector(self, text: str) -> np.ndarray:
        v = np.zeros(self.dimensions, dtype=np.float32)
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            if len(word) < 3:
                continue
            stem = word[:6]
            h = int(hashlib.md5(stem.encode()).hexdigest(), 16)
            v[h % self.dimensions] += 1.0 if (h >> 20) & 1 else -1.0
        if not v.any():
            v[0] = 1.0
        return v

    def embed_documents(self, items: list[tuple[str, str]]) -> np.ndarray:
        return _normalize(np.stack([self._vector(text) for _, text in items]))

    def embed_query(self, query: str) -> np.ndarray:
        return _normalize(np.stack([self._vector(query)]))[0]


_PROVIDERS = {"fastembed": LocalEmbedder, "google_genai": GeminiEmbedder}


def configured_model() -> str:
    return cached_config("ingestion")["embedding"]["model"]


def get_embedder():
    """The embedder named in configs/ingestion.yaml. EMBEDDER=fake in the environment selects
    the fake one used by tests."""
    if os.getenv("EMBEDDER", "").lower() == "fake":
        return FakeEmbedder()
    cfg = cached_config("ingestion")["embedding"]
    provider = cfg.get("provider", "google_genai")
    if provider not in _PROVIDERS:
        raise ValueError(f"Unknown embedding provider {provider!r} in configs/ingestion.yaml")
    return _PROVIDERS[provider](cfg)


def passage_title(row: dict) -> str:
    """The short header added before embedding, such as "Travelers, 10-K 2025Q4, Risk Factors".
    The citation still uses the original passage text."""
    from agentic_ai.ingestion.segment import section_title

    where = row.get("speaker") or section_title(row.get("section"), row.get("doc_type"))
    doc = " ".join(x for x in (row.get("doc_type"), row.get("fiscal_period")) if x)
    return ", ".join(x for x in (row.get("company") or row.get("ticker"), doc, where) if x)
