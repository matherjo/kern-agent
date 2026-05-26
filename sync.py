"""
Sync engine — orchestrates: provider → embed → ingest.
One call to run_once() completes a full sync cycle across all configured sources.
"""
from __future__ import annotations

import logging
import time

from .config import load_config, get_secret, update_state, load_state
from .embed  import OllamaEmbedder
from .ingest import KernIngestClient, Chunk
from .providers import PROVIDERS

log = logging.getLogger("kern.sync")


class SyncEngine:
    def __init__(self):
        cfg = load_config()
        token = get_secret("tenant_token")
        if not token:
            raise RuntimeError("No tenant token configured. Run: kern-agent setup")

        self.embedder = OllamaEmbedder(
            base_url=cfg["ollama_url"],
            model=cfg["embed_model"],
        )
        self.client = KernIngestClient(
            ingest_url=cfg["ingest_url"],
            tenant_token=token,
        )
        self.chunk_size    = cfg["chunk_size"]
        self.chunk_overlap = cfg["chunk_overlap"]
        self.sources       = cfg.get("sources", [])

    def run_once(self) -> dict:
        if not self.embedder.is_available():
            log.error("Ollama not available at %s — is it running?", self.embedder.base_url)
            return {"error": "ollama_unavailable"}

        stats = {"sources": 0, "raw_chunks": 0, "embedded": 0, "pushed_ok": 0, "pushed_fail": 0}

        for source_cfg in self.sources:
            source_type = source_cfg.get("type")
            if source_type not in PROVIDERS:
                log.warning("Unknown source type '%s' — skipping", source_type)
                continue

            log.info("Syncing source: %s (%s)", source_cfg.get("label", source_type), source_type)
            provider = PROVIDERS[source_type](source_cfg)
            stats["sources"] += 1

            batch: list[Chunk] = []

            for raw_chunk in provider.fetch_new():
                stats["raw_chunks"] += 1
                embedded_pairs = self.embedder.embed_document(
                    raw_chunk.text, self.chunk_size, self.chunk_overlap
                )
                for chunk_text, vector in embedded_pairs:
                    stats["embedded"] += 1
                    batch.append(Chunk(
                        source=raw_chunk.source,
                        source_id=raw_chunk.source_id,
                        title=raw_chunk.title,
                        timestamp=raw_chunk.timestamp,
                        text=chunk_text,
                        embedding=vector,
                        metadata=raw_chunk.metadata,
                    ))

                # Push in batches to avoid holding everything in memory
                if len(batch) >= 200:
                    ok, fail = self.client.push(batch)
                    stats["pushed_ok"]   += ok
                    stats["pushed_fail"] += fail
                    batch = []

            if batch:
                ok, fail = self.client.push(batch)
                stats["pushed_ok"]   += ok
                stats["pushed_fail"] += fail

        update_state(last_sync=time.time(), last_sync_stats=stats)
        log.info("Sync complete: %s", stats)
        return stats
