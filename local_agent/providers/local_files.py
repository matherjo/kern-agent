"""
Local files provider — indexes text, markdown, PDF, and DOCX files from a directory.

Config keys (sources[] entry in config.json):
  path        — absolute path to directory to index
  extensions  — list of extensions to include, default [".md", ".txt"]
  follow_symlinks — bool, default false
  max_file_kb — skip files larger than this, default 500
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator

from ..config import load_state, update_state
from ..ingest import Chunk

log = logging.getLogger("kern.local_files")

_SKIP_EXT = {
    ".jpg", ".jpeg", ".png", ".gif", ".heic", ".heif", ".webp", ".bmp", ".tiff", ".tif",
    ".mp4", ".mov", ".avi", ".mkv", ".mp3", ".wav", ".aac", ".m4a",
    ".gz", ".tar", ".rar", ".7z", ".zip", ".exe", ".dmg", ".pkg", ".iso",
    ".psd", ".ai", ".sketch", ".fig", ".xcf",
    ".pyc", ".pyo", ".class", ".o", ".so", ".dylib", ".dll",
    ".pages", ".numbers", ".key",  # Apple containers — not plain text
}

_FRONTMATTER_RE = re.compile(r"^---\s*\n.*?\n---\s*\n", re.DOTALL)
_FRONTMATTER_KEY_RE = re.compile(r"^(\w[\w\s]*):\s*(.+)$", re.MULTILINE)

_DEFAULT_EXTENSIONS = [".md", ".txt"]
_DEFAULT_MAX_KB     = 500
_SKIP_DIRS          = {".git", ".venv", "__pycache__", "node_modules", ".obsidian"}


def _read_file(p: Path) -> str | None:
    """Extract plain text from a file, dispatching on extension."""
    ext = p.suffix.lower()

    if ext in (".md", ".txt", ".csv"):
        try:
            return p.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            log.warning("Cannot read %s: %s", p, e)
            return None

    if ext == ".pdf":
        try:
            import pdfplumber  # type: ignore
            pages: list[str] = []
            with pdfplumber.open(p) as pdf:
                for page in pdf.pages:
                    t = page.extract_text()
                    if t:
                        pages.append(t)
            return "\n\n".join(pages) if pages else None
        except ImportError:
            log.warning("pdfplumber not installed — skipping %s. Run: pip install pdfplumber", p.name)
            return None
        except Exception as e:
            log.warning("PDF read error %s: %s", p.name, e)
            return None

    if ext == ".docx":
        try:
            from docx import Document  # type: ignore
            doc = Document(str(p))
            paras = [para.text for para in doc.paragraphs if para.text.strip()]
            return "\n\n".join(paras) if paras else None
        except ImportError:
            log.warning("python-docx not installed — skipping %s. Run: pip install python-docx", p.name)
            return None
        except Exception as e:
            log.warning("DOCX read error %s: %s", p.name, e)
            return None

    # Fallback: attempt plain-text read
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        log.warning("Cannot read %s: %s", p, e)
        return None


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """Return (metadata_dict, body_without_frontmatter)."""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    block = m.group(0)
    meta  = {}
    for key, val in _FRONTMATTER_KEY_RE.findall(block):
        meta[key.strip().lower()] = val.strip()
    return meta, text[m.end():]


class LocalFilesProvider:
    source_type = "local_files"

    def __init__(self, source_cfg: dict):
        self.path            = Path(source_cfg["path"]).expanduser().resolve()
        self.extensions      = set(source_cfg.get("extensions", _DEFAULT_EXTENSIONS))
        self.follow_symlinks = source_cfg.get("follow_symlinks", False)
        self.max_bytes       = int(source_cfg.get("max_file_kb", _DEFAULT_MAX_KB)) * 1024
        self.label           = source_cfg.get("label", "vault")
        self.state_key       = f"local_files_{self.label}_hashes"
        self.orphaned_paths: list[dict] = []  # populated after fetch_new() is consumed

    def _iter_files(self) -> Generator[Path, None, None]:
        if not self.path.exists():
            log.error("local_files path does not exist: %s", self.path)
            return
        for p in sorted(self.path.rglob("*")):
            if not self.follow_symlinks and p.is_symlink():
                continue
            if not p.is_file():
                continue
            if any(part in _SKIP_DIRS for part in p.parts):
                continue
            if p.suffix.lower() in _SKIP_EXT:
                continue
            if p.suffix.lower() not in self.extensions:
                continue
            if p.stat().st_size > self.max_bytes:
                log.debug("Skipping oversized file: %s (%d KB)", p.name, p.stat().st_size // 1024)
                continue
            yield p

    def fetch_new(self) -> Generator[Chunk, None, None]:
        state      = load_state()
        hash_store = dict(state.get(self.state_key, {}))
        updated    = dict(hash_store)
        dirty      = 0

        for p in self._iter_files():
            text = _read_file(p)
            if not text or not text.strip():
                continue

            h = _content_hash(text)
            path_key = str(p)

            if hash_store.get(path_key) == h:
                continue  # unchanged since last sync

            if p.suffix.lower() in (".md", ".txt"):
                meta, body = _parse_frontmatter(text)
            else:
                meta, body = {}, text

            if not body.strip():
                continue

            title    = meta.get("title") or p.stem.replace("-", " ").replace("_", " ")
            tags     = meta.get("tags", "")
            mtime    = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat()
            rel_path = str(p.relative_to(self.path))

            yield Chunk(
                source=self.source_type,
                source_id=rel_path,
                title=title,
                timestamp=mtime,
                text=f"{title}\n\n{body}".strip(),
                embedding=[],
                metadata={"path": rel_path, "tags": tags, "vault": self.label},
            )

            updated[path_key] = h
            dirty += 1

            # Checkpoint every 50 files so interruptions don't lose all progress
            if dirty % 50 == 0:
                update_state(**{self.state_key: updated})

        # Detect files that were in state but not seen in this scan = deleted/moved
        self.orphaned_paths = [
            {
                "abs_path":  abs_p,
                "source_id": str(Path(abs_p).relative_to(self.path)) if Path(abs_p).is_relative_to(self.path) else abs_p,
                "label":     self.label,
            }
            for abs_p in set(hash_store.keys()) - set(updated.keys())
        ]
        if self.orphaned_paths:
            for item in self.orphaned_paths:
                updated.pop(item["abs_path"], None)
            log.info("Detected %d orphaned files in '%s'", len(self.orphaned_paths), self.label)

        update_state(**{self.state_key: updated})
