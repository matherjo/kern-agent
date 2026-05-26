"""
Local Ollama embedding wrapper.
Chunks text, calls nomic-embed-text, returns list of (chunk_text, vector) pairs.
"""
from __future__ import annotations

import re
from typing import Generator

import httpx


def _words(text: str) -> list[str]:
    return text.split()


def chunk_text(text: str, size: int = 400, overlap: int = 50) -> list[str]:
    words = _words(text)
    if not words:
        return []
    chunks, i = [], 0
    while i < len(words):
        chunks.append(" ".join(words[i : i + size]))
        i += size - overlap
    return chunks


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

    def embed(self, text: str) -> list[float] | None:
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

    def embed_document(
        self,
        text: str,
        chunk_size: int = 400,
        chunk_overlap: int = 50,
    ) -> list[tuple[str, list[float]]]:
        """Chunk text and embed each chunk. Returns [(chunk_text, vector), ...]."""
        results = []
        for chunk in chunk_text(text, chunk_size, chunk_overlap):
            vec = self.embed(chunk)
            if vec:
                results.append((chunk, vec))
        return results
