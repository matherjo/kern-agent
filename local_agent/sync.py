"""
Sync engine — orchestrates: provider → embed → ingest.
One call to run_once() completes a full sync cycle across all configured sources.
"""
from __future__ import annotations

import json as _json
import logging
import sys
import time
import urllib.request

from .config import load_config, get_secret, update_state
from .embed  import build_embedder, OllamaEmbedder
from .ingest import KernIngestClient, Chunk
from .pseudonymize import Pseudonymiser
from .providers import PROVIDERS

log = logging.getLogger("kern.sync")

_PUSH_BATCH = 200


def _post_deletions(api_url: str, api_key: str, orphaned: list[dict]):
    try:
        body = _json.dumps({"deletions": orphaned}).encode()
        req  = urllib.request.Request(
            f"{api_url.rstrip('/')}/api/v1/sync/deletions",
            data=body,
            headers={"Content-Type": "application/json", "x-kern-key": api_key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as _:
            pass
    except Exception:
        pass


def _post_progress(api_url: str, api_key: str, payload: dict):
    try:
        body = _json.dumps(payload).encode()
        req  = urllib.request.Request(
            f"{api_url.rstrip('/')}/api/v1/sync/progress",
            data=body,
            headers={"Content-Type": "application/json", "x-kern-key": api_key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as _:
            pass
    except Exception:
        pass  # never block sync on reporting failure


class SyncEngine:
    def __init__(self):
        cfg = load_config()
        token = get_secret("tenant_token")
        if not token:
            raise RuntimeError("No tenant token configured. Run: kern-agent setup")

        self.embedder      = build_embedder(cfg)
        self.client        = KernIngestClient(ingest_url=cfg["ingest_url"], tenant_token=token)
        self.chunk_size    = cfg["chunk_size"]
        self.chunk_overlap = cfg["chunk_overlap"]
        self.sources       = cfg.get("sources", [])
        self.api_url       = cfg.get("api_url", "https://app.kernai.org")
        self.api_key       = cfg.get("api_key", "")
        # Client-side pseudonymization: mask PII/entities before anything is
        # embedded or uploaded. Reversal map stays local (see pseudonymize.py).
        self.pseudonymizer = Pseudonymiser()

        provider_name = type(self.embedder).__name__.replace("Embedder", "")
        log.info("Embed provider: %s", provider_name)

    def _report(self, phase: str, source: str, current: int, total_pushed: int,
                sources_done: list[str], sources_pending: list[str]):
        _post_progress(self.api_url, self.api_key, {
            "phase":           phase,
            "source":          source,
            "current":         current,
            "total_pushed":    total_pushed,
            "sources_done":    sources_done,
            "sources_pending": sources_pending,
        })

    def run_once(self) -> dict:
        if isinstance(self.embedder, OllamaEmbedder) and not self.embedder.is_available():
            log.error("Ollama not available at %s — is it running?", self.embedder.base_url)
            return {"error": "ollama_unavailable"}

        stats = {"sources": 0, "raw_chunks": 0, "embedded": 0, "pushed_ok": 0, "pushed_fail": 0}
        source_labels = [s.get("label", s.get("type")) for s in self.sources]
        sources_done: list[str] = []

        # Report sync start
        self._report("starting", "", 0, 0, [], source_labels)

        for source_cfg in self.sources:
            source_type = source_cfg.get("type")
            if source_type not in PROVIDERS:
                log.warning("Unknown source type '%s' — skipping", source_type)
                continue

            label = source_cfg.get("label", source_type)
            sources_pending = [l for l in source_labels if l not in sources_done and l != label]
            provider = PROVIDERS[source_type](source_cfg)
            stats["sources"] += 1

            batch: list[Chunk] = []
            source_raw = 0
            source_embedded = 0
            _print_progress(label, "scanning…")
            self._report("scanning", label, 0, stats["pushed_ok"], sources_done, sources_pending)

            for raw_chunk in provider.fetch_new():
                stats["raw_chunks"] += 1
                source_raw += 1

                # Mask before embedding/upload -- raw values never leave the machine.
                masked_text = self.pseudonymizer.tokenize(raw_chunk.text)
                embedded_pairs = self.embedder.embed_document(
                    masked_text, self.chunk_size, self.chunk_overlap
                )
                for chunk_text, vector in embedded_pairs:
                    stats["embedded"] += 1
                    source_embedded += 1
                    batch.append(Chunk(
                        source=raw_chunk.source,
                        source_id=raw_chunk.source_id,
                        title=raw_chunk.title,
                        timestamp=raw_chunk.timestamp,
                        text=chunk_text,
                        embedding=vector,
                        metadata=raw_chunk.metadata,
                    ))

                _print_progress(label, f"{source_raw} messages → {source_embedded} signals…")

                if len(batch) >= _PUSH_BATCH:
                    ok, fail = self.client.push(batch)
                    stats["pushed_ok"]   += ok
                    stats["pushed_fail"] += fail
                    batch = []
                    self._report("syncing", label, source_raw, stats["pushed_ok"],
                                 sources_done, sources_pending)

            if batch:
                ok, fail = self.client.push(batch)
                stats["pushed_ok"]   += ok
                stats["pushed_fail"] += fail

            if source_raw == 0:
                _print_done(label, "up to date")
            else:
                _print_done(label, f"{source_raw} messages → {source_embedded} signals")

            # Report orphaned files (local_files provider only)
            orphaned = getattr(provider, "orphaned_paths", [])
            if orphaned and self.api_key:
                _post_deletions(self.api_url, self.api_key, orphaned)
                log.info("Reported %d orphaned files to VPS", len(orphaned))

            sources_done.append(label)
            self._report("syncing", label, source_raw, stats["pushed_ok"],
                         sources_done, [l for l in source_labels if l not in sources_done])

        update_state(last_sync=time.time(), last_sync_stats=stats)
        total = stats["pushed_ok"]
        print(f"\n  KERN  {total} signals indexed · fidelity updating on VPS", flush=True)
        self._report("complete", "", total, total, sources_done, [])
        return stats


def _print_progress(label: str, msg: str):
    line = f"  ◎  {label.upper():<22} {msg}"
    print(f"\r{line:<70}", end="", flush=True)


def _print_done(label: str, msg: str):
    line = f"  ✓  {label.upper():<22} {msg}"
    print(f"\r{line:<70}", flush=True)
