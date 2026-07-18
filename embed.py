"""
Embedding providers for kern-agent.

Supported providers (set embed_provider in config.json):
  ollama  — local nomic-embed-text (default, free, private, slow)
  openai  — text-embedding-3-small at 768-dim (fast, ~$0.02/1M tokens)
  voyage  — voyage-3 at 1024-dim or voyage-3-lite at 512-dim (fast, similar price)

API keys stored in OS keychain:
  openai  → keyring key "openai_api_key"
  voyage  → keyring key "voyage_api_key"
"""
from __future__ import annotations

import json
import logging
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Generator

import httpx

log = logging.getLogger("kern.embed")

_EMBED_DIM = 1024  # must match kern.file_embeddings vector(1024)


# ── Text chunking ─────────────────────────────────────────────────────────────

def chunk_text(text: str, size: int = 400, overlap: int = 50) -> list[str]:
    words = text.split()
    if not words:
        return []
    chunks, i = [], 0
    while i < len(words):
        chunks.append(" ".join(words[i : i + size]))
        i += size - overlap
    return chunks


# ── Ollama (local) ────────────────────────────────────────────────────────────

class OllamaEmbedder:
    def __init__(self, base_url: str = "http://localhost:11434", model: str = "nomic-embed-text"):
        self.base_url = base_url.rstrip("/")
        self.model    = model

    def is_available(self) -> bool:
        try:
            r = httpx.get(f"{self.base_url}/api/tags", timeout=5)
            models = [m["name"] for m in r.json().get("models", [])]
            return any(self.model in m for m in models)
        except Exception:
            return False

    def _embed_one(self, text: str) -> list[float] | None:
        try:
            r = httpx.post(
                f"{self.base_url}/api/embeddings",
                json={"model": self.model, "prompt": text},
                timeout=60,
            )
            r.raise_for_status()
            return r.json()["embedding"]
        except Exception:
            return None

    def embed_document(self, text: str, chunk_size: int = 400, chunk_overlap: int = 50,
                       workers: int = 4) -> list[tuple[str, list[float]]]:
        chunks = chunk_text(text, chunk_size, chunk_overlap)
        if not chunks:
            return []
        results: list[tuple[str, list[float]] | None] = [None] * len(chunks)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self._embed_one, c): i for i, c in enumerate(chunks)}
            for fut in as_completed(futures):
                idx = futures[fut]
                vec = fut.result()
                if vec:
                    results[idx] = (chunks[idx], vec)
        return [r for r in results if r is not None]

    # kept for sync.py compat check
    def embed(self, text: str) -> list[float] | None:
        return self._embed_one(text)


# ── OpenAI ────────────────────────────────────────────────────────────────────

class OpenAIEmbedder:
    """
    Uses text-embedding-3-small with dimensions=768 to match the existing
    pgvector column without a DB migration.
    """
    MODEL   = "text-embedding-3-small"
    API_URL = "https://api.openai.com/v1/embeddings"
    BATCH   = 100  # max inputs per request

    def __init__(self, api_key: str):
        self.api_key = api_key

    def is_available(self) -> bool:
        return bool(self.api_key)

    def _request(self, inputs: list[str]) -> list[list[float]]:
        body = json.dumps({
            "model":      self.MODEL,
            "input":      inputs,
            "dimensions": 1024,
        }).encode()
        req = urllib.request.Request(
            self.API_URL,
            data=body,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type":  "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        # data["data"] is sorted by index
        return [item["embedding"] for item in sorted(data["data"], key=lambda x: x["index"])]

    def embed_document(self, text: str, chunk_size: int = 400, chunk_overlap: int = 50,
                       workers: int = 4) -> list[tuple[str, list[float]]]:
        chunks = chunk_text(text, chunk_size, chunk_overlap)
        if not chunks:
            return []
        # Send in batches; use threads for multiple batches
        batches = [chunks[i : i + self.BATCH] for i in range(0, len(chunks), self.BATCH)]
        all_vecs: list[list[float]] = []

        def _fetch_batch(b: list[str]) -> list[list[float]]:
            try:
                return self._request(b)
            except Exception as e:
                log.warning("OpenAI embed batch failed: %s", e)
                return []

        with ThreadPoolExecutor(max_workers=min(workers, len(batches))) as pool:
            futures = [pool.submit(_fetch_batch, b) for b in batches]
            for fut in futures:
                all_vecs.extend(fut.result())

        return [(c, v) for c, v in zip(chunks, all_vecs) if v]

    def embed(self, text: str) -> list[float] | None:
        try:
            vecs = self._request([text])
            return vecs[0] if vecs else None
        except Exception:
            return None


# ── Together AI ───────────────────────────────────────────────────────────────

class TogetherEmbedder:
    """
    Together AI — serves nomic-embed-text-v1.5 (768-dim) via OpenAI-compatible API.
    Same model as local Ollama, no DB migration needed. ~$0.008/1M tokens.
    """
    MODEL      = "intfloat/multilingual-e5-large-instruct"
    API_URL    = "https://api.together.xyz/v1/embeddings"
    BATCH      = 100
    MAX_CHARS  = 800   # 512-token limit; multilingual BPE aggressive — 800 chars ≈ 400 tokens safe

    def __init__(self, api_key: str):
        self.api_key = api_key

    def is_available(self) -> bool:
        return bool(self.api_key)

    def _request(self, inputs: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self.MODEL, "input": inputs}).encode()
        req = urllib.request.Request(
            self.API_URL,
            data=body,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type":  "application/json",
                "User-Agent":    "kern-agent/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        return [item["embedding"] for item in sorted(data["data"], key=lambda x: x["index"])]

    def _safe_chunk(self, text: str) -> str:
        return text[:self.MAX_CHARS] if len(text) > self.MAX_CHARS else text

    def embed_document(self, text: str, chunk_size: int = 400, chunk_overlap: int = 50,
                       workers: int = 4) -> list[tuple[str, list[float]]]:
        chunks = chunk_text(text, chunk_size, chunk_overlap)
        if not chunks:
            return []
        safe_chunks = [self._safe_chunk(c) for c in chunks]
        batches = [safe_chunks[i : i + self.BATCH] for i in range(0, len(safe_chunks), self.BATCH)]
        all_vecs: list[list[float]] = []

        def _fetch_batch(b: list[str]) -> list[list[float]]:
            try:
                return self._request(b)
            except urllib.error.HTTPError as e:
                if e.code == 400 and len(b) > 1:
                    # Retry one-by-one to salvage the passing chunks
                    results = []
                    for item in b:
                        try:
                            results.extend(self._request([item]))
                        except Exception:
                            results.append([])
                    return [v for v in results if v]
                log.warning("Together embed failed %s (skipping chunk)", e.code)
                return []
            except Exception as e:
                log.warning("Together embed failed: %s (skipping chunk)", e)
                return []

        with ThreadPoolExecutor(max_workers=min(workers, len(batches))) as pool:
            futures = [pool.submit(_fetch_batch, b) for b in batches]
            for fut in futures:
                all_vecs.extend(fut.result())

        return [(chunks[i], v) for i, v in enumerate(all_vecs) if v]

    def embed(self, text: str) -> list[float] | None:
        try:
            vecs = self._request([text])
            return vecs[0] if vecs else None
        except Exception:
            return None


# ── Voyage AI ─────────────────────────────────────────────────────────────────

class VoyageEmbedder:
    """
    voyage-3: 1024-dim (higher quality)
    voyage-3-lite: 512-dim (cheaper/faster)

    Neither matches 768-dim exactly. Using voyage-3-lite requires a DB migration
    to vector(512). Using voyage-3 requires vector(1024). Pick one and migrate
    before switching. voyage-3-lite is the cost-optimal choice.
    """
    API_URL = "https://api.voyageai.com/v1/embeddings"
    BATCH   = 128

    def __init__(self, api_key: str, model: str = "voyage-3-lite"):
        self.api_key = api_key
        self.model   = model

    def is_available(self) -> bool:
        return bool(self.api_key)

    def _request(self, inputs: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self.model, "input": inputs}).encode()
        req = urllib.request.Request(
            self.API_URL,
            data=body,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type":  "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        return [item["embedding"] for item in data["data"]]

    def embed_document(self, text: str, chunk_size: int = 400, chunk_overlap: int = 50,
                       workers: int = 4) -> list[tuple[str, list[float]]]:
        chunks = chunk_text(text, chunk_size, chunk_overlap)
        if not chunks:
            return []
        batches = [chunks[i : i + self.BATCH] for i in range(0, len(chunks), self.BATCH)]
        all_vecs: list[list[float]] = []

        def _fetch_batch(b: list[str]) -> list[list[float]]:
            try:
                return self._request(b)
            except Exception as e:
                log.warning("Voyage embed batch failed: %s", e)
                return []

        with ThreadPoolExecutor(max_workers=min(workers, len(batches))) as pool:
            futures = [pool.submit(_fetch_batch, b) for b in batches]
            for fut in futures:
                all_vecs.extend(fut.result())

        return [(c, v) for c, v in zip(chunks, all_vecs) if v]

    def embed(self, text: str) -> list[float] | None:
        try:
            vecs = self._request([text])
            return vecs[0] if vecs else None
        except Exception:
            return None


# ── KERN Proxy (server-side Together AI, KERN key never on client) ────────────

class KernProxyEmbedder:
    """
    Sends raw text chunks to the KERN ingest-api embed endpoint.
    Together AI key lives on the VPS — clients never touch it.
    Auth: tenant token (same credential used for /v1/ingest).
    """
    BATCH = 100

    def __init__(self, api_url: str, tenant_token: str):
        self.embed_url    = api_url.rstrip("/") + "/v1/embed"
        self.tenant_token = tenant_token

    def is_available(self) -> bool:
        return bool(self.tenant_token)

    def _request(self, inputs: list[str]) -> list[list[float]]:
        body = json.dumps({"inputs": inputs}).encode()
        req  = urllib.request.Request(
            self.embed_url,
            data=body,
            headers={
                "Authorization": f"Bearer {self.tenant_token}",
                "Content-Type":  "application/json",
                "User-Agent":    "kern-agent/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        return data["embeddings"]

    def embed_document(self, text: str, chunk_size: int = 400, chunk_overlap: int = 50,
                       workers: int = 4) -> list[tuple[str, list[float]]]:
        chunks = chunk_text(text, chunk_size, chunk_overlap)
        if not chunks:
            return []

        all_vecs: list[list[float]] = []
        for i in range(0, len(chunks), self.BATCH):
            batch = chunks[i : i + self.BATCH]
            try:
                all_vecs.extend(self._request(batch))
            except Exception as e:
                log.warning("KERN embed proxy batch failed: %s", e)
                all_vecs.extend([] for _ in batch)

        return [(c, v) for c, v in zip(chunks, all_vecs) if v]

    def embed(self, text: str) -> list[float] | None:
        try:
            vecs = self._request([text])
            return vecs[0] if vecs else None
        except Exception:
            return None


# ── Factory ───────────────────────────────────────────────────────────────────

def build_embedder(cfg: dict):
    """
    Return the configured embedder. Falls back to Ollama if API key missing.
    embed_provider: kern (default) | together | openai | voyage | ollama
    kern = KERN proxy (Together AI key stays on VPS, clients use tenant token)
    """
    from .config import get_secret

    provider = cfg.get("embed_provider", "kern")

    if provider == "kern":
        token = cfg.get("tenant_token") or get_secret("tenant_token")
        api_url = cfg.get("ingest_url", "https://ingest.kernai.org").rsplit("/v1/", 1)[0]
        if not token:
            log.warning("embed_provider=kern but no tenant_token — falling back to Ollama")
        else:
            return KernProxyEmbedder(api_url, token)

    if provider == "together":
        key = cfg.get("together_api_key") or get_secret("together_api_key")
        if not key:
            log.warning("embed_provider=together but no together_api_key — falling back to Ollama")
        else:
            return TogetherEmbedder(key)

    if provider == "openai":
        key = cfg.get("openai_api_key") or get_secret("openai_api_key")
        if not key:
            log.warning("embed_provider=openai but no openai_api_key — falling back to Ollama")
        else:
            return OpenAIEmbedder(key)

    if provider == "voyage":
        key = cfg.get("voyage_api_key") or get_secret("voyage_api_key")
        model = cfg.get("voyage_model", "voyage-3-lite")
        if not key:
            log.warning("embed_provider=voyage but no voyage_api_key — falling back to Ollama")
        else:
            return VoyageEmbedder(key, model)

    return OllamaEmbedder(
        base_url=cfg.get("ollama_url", "http://localhost:11434"),
        model=cfg.get("embed_model", "nomic-embed-text"),
    )
