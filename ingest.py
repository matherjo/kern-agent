"""
KERN ingest client.
Pushes embedded chunks to ingest.kernai.org with tenant token auth.
Token is hashed server-side and validated against the tenants table.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger("kern.ingest")

BATCH_SIZE = 50  # chunks per HTTP request


@dataclass
class Chunk:
    source:    str          # "imap_email" | "gcal" | "gdrive" | ...
    source_id: str          # message-id, event-id, file-id
    title:     str
    timestamp: str          # ISO-8601
    text:      str
    embedding: list[float]
    metadata:  dict[str, Any] = field(default_factory=dict)

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()[:16]


class KernIngestClient:
    def __init__(self, ingest_url: str, tenant_token: str):
        self.ingest_url   = ingest_url.rstrip("/")
        self.tenant_token = tenant_token

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.tenant_token}",
            "Content-Type":  "application/json",
        }

    def push(self, chunks: list[Chunk]) -> tuple[int, int]:
        """Push chunks in batches. Returns (ok_count, fail_count)."""
        ok = fail = 0
        for i in range(0, len(chunks), BATCH_SIZE):
            batch = chunks[i : i + BATCH_SIZE]
            payload = {
                "chunks": [
                    {
                        "id":        c.content_hash,
                        "source":    c.source,
                        "source_id": c.source_id,
                        "title":     c.title,
                        "timestamp": c.timestamp,
                        "text":      c.text,
                        "embedding": c.embedding,
                        "metadata":  c.metadata,
                    }
                    for c in batch
                ]
            }
            try:
                r = httpx.post(
                    f"{self.ingest_url}",
                    json=payload,
                    headers=self._headers(),
                    timeout=30,
                )
                if r.status_code == 403:
                    log.error("Ingest rejected token — tenant suspended or invalid")
                    return ok, fail + len(batch)
                r.raise_for_status()
                ok += len(batch)
                log.info("Pushed %d chunks (batch %d)", len(batch), i // BATCH_SIZE + 1)
            except httpx.HTTPStatusError as e:
                log.warning("Ingest batch failed: %s", e)
                fail += len(batch)
            except Exception as e:
                log.warning("Ingest request error: %s", e)
                fail += len(batch)
        return ok, fail
