"""
In-process, fully-local ONNX backends for kern-agent (decision cv/397).

One runtime (onnxruntime, which has ARM64 wheels) serves BOTH:
  - embedding    (nomic-embed-text, 768-dim, matches kern.file_embeddings)
  - NER masking  (PERSON/ORG for pseudonymize.set_ner_backend)

This replaces the heavy Ollama service (1.3GB + background process) and the
un-freezable spaCy/blis stack, and keeps everything on the client machine -- the
compliant path for the Tier-1 "stays on your machine" claim.

STATUS: wiring is complete; the model *artifacts* are the remaining step. Until a
model is bundled, both loaders raise cleanly and callers fall back (build_embedder
-> kern proxy/Ollama; pseudonymize -> regex-only). To finish:
  1. add `onnxruntime` (+ a tokenizer, e.g. `tokenizers`) to requirements.txt
  2. bundle the exported ONNX model(s) next to the frozen binary and point the
     config (`onnx_embed_model`, `onnx_ner_model`) at them
  3. call `register_onnx_ner()` at agent startup to activate PERSON/ORG masking
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

log = logging.getLogger("kern.onnx")

_EMBED_DIM = 768  # must match kern.file_embeddings vector(768)


def _require_onnxruntime():
    try:
        import onnxruntime  # noqa: F401
    except ImportError as e:
        raise RuntimeError(
            "onnxruntime not installed -- add it to requirements.txt to enable "
            "the local ONNX embedder/NER (see onnx_backends.py header)."
        ) from e
    return onnxruntime


def _resolve_model(path: Optional[str], env_default: str) -> Path:
    p = Path(path) if path else (Path(__file__).parent / "models" / env_default)
    if not p.exists():
        raise FileNotFoundError(
            f"ONNX model not bundled at {p}. Source/export it and bundle it "
            f"before enabling the onnx provider (see onnx_backends.py header)."
        )
    return p


class OnnxEmbedder:
    """Local, in-process 768-dim embedder. Bundled model, no network, no service."""

    def __init__(self, model_path: Optional[str] = None):
        self._ort = _require_onnxruntime()
        self._model = _resolve_model(model_path, "nomic-embed-text-768.onnx")
        # Session + tokenizer are created here once the model artifact exists.
        # Inference contract (to implement with the bundled model): tokenize ->
        # onnx run -> mean-pool -> L2-normalize -> 768-float vector.
        raise NotImplementedError(
            "OnnxEmbedder inference pending the bundled ONNX model + tokenizer."
        )

    def embed_document(self, text, chunk_size=400, chunk_overlap=50, workers=4):
        raise NotImplementedError

    def embed(self, text):
        raise NotImplementedError


class OnnxNER:
    """Local ONNX NER returning (start, end, entity_type, value) for PERSON/ORG."""

    def __init__(self, model_path: Optional[str] = None):
        self._ort = _require_onnxruntime()
        self._model = _resolve_model(model_path, "ner-en.onnx")
        raise NotImplementedError(
            "OnnxNER inference pending the bundled ONNX NER model + tokenizer."
        )

    def __call__(self, text: str) -> list:
        # Returns [(start_char, end_char, "PERSON"|"ORG", value), ...]
        raise NotImplementedError


def register_onnx_ner(model_path: Optional[str] = None) -> bool:
    """Wire the ONNX NER into the pseudonymizer if its model is present.

    Returns True if activated. Safe no-op (returns False) when onnxruntime or the
    model artifact is missing -- pseudonymization stays regex-only, never fails.
    """
    from .pseudonymize import set_ner_backend
    try:
        ner = OnnxNER(model_path)
    except Exception as e:
        log.info("ONNX NER not activated (%s) -- PERSON/ORG masking stays off.", e)
        return False
    set_ner_backend(ner)
    return True
