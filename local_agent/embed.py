"""
Embedding providers for kern-agent.

COMPLIANCE (MSA 2.3 + Rider A7): client text may only be embedded LOCALLY or by a
sub-processor NAMED in Rider A7 with a zero-training DPA. Cloud embedders that are
not named (OpenAI / Together / Voyage) are an MSA breach and were removed
(decision cv/397; Together was also stripped from vps-kern-api, Gap-4). Text is
pseudonymized before it reaches any embedder (see pseudonymize.py).

Supported providers (embed_provider in config.json):
  kern    — default. Masked text -> KERN's first-party ingest-api /v1/embed
            (KERN embeds server-side on its own local model; no external
            sub-processor; client uses its tenant token).
  ollama  — fully local nomic-embed-text (nothing leaves the machine).
  onnx    — fully local, in-process via onnxruntime + a bundled ONNX model
            (target for the self-contained Tier-1 agent; needs the model file
            bundled -- see onnx_backends.py).
"""
from __future__ import annotations

import json
import logging
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx

log = logging.getLogger("kern.embed")

# Must match kern.file_embeddings vector(768) (migration_009; ingest validation
# rejects any other dimension). nomic-embed-text is natively 768.
_EMBED_DIM = 768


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


# ── Ollama (fully local) ───────────────────────────────────────────────────────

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

    def embed(self, text: str) -> list[float] | None:
        return self._embed_one(text)


# ── KERN first-party proxy (masked text -> KERN server-side embed) ─────────────

class KernProxyEmbedder:
    """
    Sends (already pseudonymized) text chunks to KERN's first-party ingest-api
    /v1/embed endpoint, which embeds server-side on KERN's own local model. No
    external sub-processor touches the data; the client authenticates with its
    tenant token (same credential as /v1/ingest). Compliant under MSA 2.3.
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


# ── Factory ─────────────────────────────────────────────────────────────────

def build_embedder(cfg: dict):
    """
    Return the configured embedder. Only compliant (local or first-party)
    providers exist. embed_provider: kern (default) | ollama | onnx.
    """
    from .config import get_secret

    provider = cfg.get("embed_provider", "kern")

    if provider == "onnx":
        try:
            from .onnx_backends import OnnxEmbedder
            return OnnxEmbedder(model_path=cfg.get("onnx_embed_model"))
        except Exception as e:
            log.warning("embed_provider=onnx unavailable (%s) — falling back to kern proxy/Ollama", e)

    if provider in ("kern", "onnx"):
        token = cfg.get("tenant_token") or get_secret("tenant_token")
        api_url = cfg.get("ingest_url", "https://ingest.kernai.org").rsplit("/v1/", 1)[0]
        if token:
            return KernProxyEmbedder(api_url, token)
        log.warning("embed_provider=kern but no tenant_token — falling back to Ollama")

    return OllamaEmbedder(
        base_url=cfg.get("ollama_url", "http://localhost:11434"),
        model=cfg.get("embed_model", "nomic-embed-text"),
    )
