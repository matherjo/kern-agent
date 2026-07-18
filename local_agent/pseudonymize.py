"""
Freeze-friendly client-side pseudonymization for kern-agent.

Masks PII / commercially-sensitive identifiers in text BEFORE it is embedded or
uploaded, so raw values never leave the machine. The reversal map is a local
SQLite file (never transmitted); tokens are stable, so vector-search similarity
is preserved across runs and identical values always map to the same token.

Design (see decision cv/397): dependency-light and freeze-safe -- stdlib + regex
only, no spaCy/blis (which have no ARM64 wheels and can't be frozen). The named-
entity layer (PERSON/ORG) is a pluggable seam (`set_ner_backend`) intended for a
bundled ONNX NER model. Unlike the old server-side ne_pse, this NEVER fails
closed: if no NER backend is present, the deterministic regex layer + injection
guard still run, so sync is never blocked -- entity masking just degrades to
regex-only with a one-time warning.
"""
import logging
import re
import sqlite3
import string
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .config import config_dir

log = logging.getLogger("kern.pseudonymize")

# ── Prompt-injection sanitizer (ported from injection_guard.py) ────────────────
_INJECTION_PATTERNS = [
    re.compile(r"\[SYSTEM[:\s][^\]]*\]", re.IGNORECASE),
    re.compile(r"<system>.*?</system>", re.IGNORECASE | re.DOTALL),
    re.compile(r"ignore\s+(all\s+)?previous\s+instructions?", re.IGNORECASE),
    re.compile(r"disregard\s+(your\s+)?(previous|prior|above)", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+(a|an)\s+\w+", re.IGNORECASE),
    re.compile(r"new\s+instructions?:", re.IGNORECASE),
    re.compile(r"override\s+(your\s+)?(system\s+)?prompt", re.IGNORECASE),
    re.compile(r"act\s+as\s+if\s+you\s+(have\s+no|are\s+not)", re.IGNORECASE),
    re.compile(r"forget\s+(everything|all)\s+(you|above)", re.IGNORECASE),
    re.compile(r"(do\s+not|don't)\s+follow\s+(your\s+)?(previous|prior|above)", re.IGNORECASE),
    re.compile(r"your\s+new\s+(role|persona|identity|instructions?)\s+is", re.IGNORECASE),
    re.compile(r"<\|im_start\|>.*?<\|im_end\|>", re.IGNORECASE | re.DOTALL),
    re.compile(r"\[INST\].*?\[/INST\]", re.IGNORECASE | re.DOTALL),
]


def sanitize(text: str) -> str:
    """Replace prompt-injection patterns with [REDACTED]."""
    for pattern in _INJECTION_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def has_injection(text: str) -> bool:
    return any(p.search(text) for p in _INJECTION_PATTERNS)


# ── PII regex patterns ─────────────────────────────────────────────────────────
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_RE_PHONE = re.compile(
    r"(?<!\d)(\+?[0-9]{1,3}[\s\-.]?)?(\(?\d{2,4}\)?[\s\-.]?)(\d{2,4}[\s\-.]?){2,}\d{2,4}(?!\d)"
)
_RE_AMT = re.compile(
    r"(?:€|£|\$|USD|EUR|GBP)\s*[\d,]+(?:\.\d{1,2})?|[\d,]+(?:\.\d{1,2})?\s*(?:€|£|\$|USD|EUR|GBP)"
)
_RE_DOMAIN = re.compile(
    r"\b(?:[a-z0-9\-]+\.)+(?:com|org|io|net|co|fr|uk|de|ai)\b", re.IGNORECASE
)

_SAFE_DOMAINS = {
    "google.com", "gmail.com", "apple.com", "microsoft.com",
    "github.com", "linkedin.com", "notion.so", "stripe.com",
    "resend.com", "brevo.com", "kernai.org",
}


def _counter_to_suffix(n: int) -> str:
    """0 -> A, 1 -> B, ..., 25 -> Z, 26 -> AA (stable spreadsheet-style suffix)."""
    letters = string.ascii_uppercase
    result = ""
    n += 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = letters[rem] + result
    return result


# ── NER seam (pluggable; ONNX model wired here in increment 2 / P1b-part-2) ─────
# A backend is: Callable[[str], list[tuple[int, int, str, str]]]
#   -> list of (start_char, end_char, entity_type, value) for PERSON/ORG spans.
_ner_backend: Optional[Callable[[str], list]] = None
_ner_warned = False


def set_ner_backend(fn: Optional[Callable[[str], list]]) -> None:
    """Register an ONNX-based NER backend. Absent -> regex-only, no fail-closed."""
    global _ner_backend
    _ner_backend = fn


class Pseudonymiser:
    """Reversible PII tokenizer backed by a local SQLite map (never transmitted)."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._db_path = Path(db_path) if db_path else (config_dir() / "pseudonym_map.db")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._cached_conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        if self._cached_conn is not None:
            try:
                self._cached_conn.execute("SELECT 1")
                return self._cached_conn
            except sqlite3.Error:
                try:
                    self._cached_conn.close()
                except Exception:
                    pass
                self._cached_conn = None
        conn = sqlite3.connect(str(self._db_path), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        self._cached_conn = conn
        return conn

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS tokens ("
                "token TEXT PRIMARY KEY, value_hash TEXT NOT NULL, value TEXT NOT NULL, "
                "entity_type TEXT NOT NULL, first_seen TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_tokens_value "
                "ON tokens (value_hash, entity_type)"
            )

    @staticmethod
    def _value_hash(value: str) -> str:
        import hashlib
        return hashlib.sha256(value.strip().lower().encode()).hexdigest()[:32]

    def _get_or_create_token(self, value: str, entity_type: str) -> str:
        vh = self._value_hash(value)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT token FROM tokens WHERE value_hash = ? AND entity_type = ?",
                (vh, entity_type),
            ).fetchone()
            if row:
                return row["token"]
            count = conn.execute(
                "SELECT COUNT(*) FROM tokens WHERE entity_type = ?", (entity_type,)
            ).fetchone()[0]
            token = f"[{entity_type}_{_counter_to_suffix(count)}]"
            conn.execute(
                "INSERT INTO tokens (token, value_hash, value, entity_type, first_seen) "
                "VALUES (?, ?, ?, ?, ?)",
                (token, vh, value, entity_type, datetime.now(timezone.utc).isoformat()),
            )
            return token

    def get_value(self, token: str) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM tokens WHERE token = ?", (token,)).fetchone()
        return row["value"] if row else None

    # ── Passes ─────────────────────────────────────────────────────────────────
    def _replace_emails(self, text: str) -> str:
        return _RE_EMAIL.sub(lambda m: self._get_or_create_token(m.group(0), "EMAIL"), text)

    def _replace_amounts(self, text: str) -> str:
        return _RE_AMT.sub(lambda m: self._get_or_create_token(m.group(0), "AMT"), text)

    def _replace_phones(self, text: str) -> str:
        def repl(m):
            if len(re.sub(r"\s", "", m.group(0))) < 8:
                return m.group(0)  # too short: likely a year/id, not a phone
            return self._get_or_create_token(m.group(0), "PHONE")
        return _RE_PHONE.sub(repl, text)

    def _replace_domains(self, text: str) -> str:
        def repl(m):
            domain = m.group(0).lower()
            if domain in _SAFE_DOMAINS:
                return m.group(0)
            return self._get_or_create_token(domain, "DOMAIN")
        return _RE_DOMAIN.sub(repl, text)

    def _replace_ner(self, text: str) -> str:
        global _ner_warned
        if _ner_backend is None:
            if not _ner_warned:
                log.warning(
                    "No NER backend registered -- PERSON/ORG masking is OFF "
                    "(regex PII + injection guard still applied). Bundle the ONNX "
                    "NER model to enable entity masking."
                )
                _ner_warned = True
            return text
        try:
            spans = _ner_backend(text)
        except Exception as e:
            log.warning("NER backend failed, skipping entity masking: %s", e)
            return text
        # Apply end-to-start so char offsets stay valid.
        for start, end, entity_type, value in sorted(spans, key=lambda s: s[0], reverse=True):
            token = self._get_or_create_token(value, entity_type)
            text = text[:start] + token + text[end:]
        return text

    # ── Public API ───────────────────────────────────────────────────────────
    def tokenize(self, text: str) -> str:
        """Mask injection patterns + PII + (if available) named entities. Never raises."""
        text = sanitize(text)
        text = self._replace_emails(text)
        text = self._replace_amounts(text)
        text = self._replace_phones(text)
        text = self._replace_domains(text)
        text = self._replace_ner(text)
        return text

    def detokenize(self, text: str) -> str:
        """Reverse tokens back to their original values (local-only)."""
        def repl(m):
            return self.get_value(m.group(0)) or m.group(0)
        return re.compile(r"\[[A-Z]+_[A-Z]+\]").sub(repl, text)
