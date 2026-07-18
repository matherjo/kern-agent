"""
IMAP email provider.
Works with Gmail (app password), Outlook, Fastmail, or any IMAP server.

Config keys (stored in config.json sources[]):
  host       — IMAP host, e.g. "imap.gmail.com"
  port       — int, default 993
  username   — email address
  secret_key — keyring key for the app password, e.g. "imap_gmail_pass"
  folders    — list of IMAP folder names, default ["INBOX"]
  max_age_days — only fetch messages newer than this, default 90
"""
from __future__ import annotations

import email
import imaplib
import logging
import re
import ssl
from datetime import datetime, timezone, timedelta
from email.header import decode_header
from typing import Generator

from ..config import get_secret, load_state, update_state
from ..ingest import Chunk

log = logging.getLogger("kern.imap")

_MAX_BODY_CHARS = 8_000


def _decode_header_value(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    parts = decode_header(raw)
    out = []
    for fragment, charset in parts:
        if isinstance(fragment, bytes):
            out.append(fragment.decode(charset or "utf-8", errors="replace"))
        else:
            out.append(fragment)
    return " ".join(out)


def _extract_body(msg: email.message.Message) -> str:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    body += payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                    if len(body) >= _MAX_BODY_CHARS:
                        break
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            body = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
    # Strip quoted replies (lines starting with ">")
    lines = [l for l in body.splitlines() if not l.strip().startswith(">")]
    return "\n".join(lines)[:_MAX_BODY_CHARS]


class ImapEmailProvider:
    source_type = "imap_email"

    def __init__(self, source_cfg: dict):
        self.host        = source_cfg["host"]
        self.port        = int(source_cfg.get("port", 993))
        self.username    = source_cfg["username"]
        self.secret_key  = source_cfg["secret_key"]
        self.folders     = source_cfg.get("folders", ["INBOX"])
        self.max_age     = int(source_cfg.get("max_age_days", 90))
        self.source_id   = f"imap_{self.username}"

    def _password(self) -> str:
        pw = get_secret(self.secret_key)
        if not pw:
            raise RuntimeError(f"No password found in keyring for key '{self.secret_key}'")
        return pw

    def _connect(self) -> imaplib.IMAP4_SSL:
        ctx  = ssl.create_default_context()
        conn = imaplib.IMAP4_SSL(self.host, self.port, ssl_context=ctx)
        conn.login(self.username, self._password())
        return conn

    def fetch_new(self) -> Generator[Chunk, None, None]:
        state_key  = f"{self.source_id}_last_uid"
        state      = load_state()
        last_uid   = int(state.get(state_key, 0))
        since_date = (datetime.now(timezone.utc) - timedelta(days=self.max_age)).strftime("%d-%b-%Y")
        new_max    = last_uid

        try:
            conn = self._connect()
        except Exception as e:
            log.error("IMAP connect failed for %s: %s", self.username, e)
            return

        try:
            for folder in self.folders:
                try:
                    conn.select(f'"{folder}"', readonly=True)
                except Exception as e:
                    log.warning("Cannot select folder %s: %s", folder, e)
                    continue

                search_crit = f"(SINCE {since_date})" if last_uid == 0 else f"(UID {last_uid + 1}:*)"
                _, data = conn.uid("search", None, search_crit)
                uids = data[0].split() if data[0] else []
                log.info("[%s/%s] %d messages to process", self.username, folder, len(uids))

                for uid_bytes in uids:
                    uid = int(uid_bytes)
                    try:
                        _, msg_data = conn.uid("fetch", uid_bytes, "(RFC822)")
                        # Some servers (iCloud) return only a metadata line for RFC822;
                        # fall back to BODY[] which always returns the full message.
                        if not msg_data or not isinstance(msg_data[0], (tuple, list)) or len(msg_data[0]) < 2:
                            _, msg_data = conn.uid("fetch", uid_bytes, "(BODY[])")
                        if not msg_data or not isinstance(msg_data[0], (tuple, list)) or len(msg_data[0]) < 2:
                            new_max = max(new_max, uid)
                            continue
                        raw = msg_data[0][1]
                        if not isinstance(raw, (bytes, bytearray)):
                            new_max = max(new_max, uid)
                            continue
                        msg = email.message_from_bytes(raw)

                        subject = _decode_header_value(msg.get("Subject", ""))
                        sender  = _decode_header_value(msg.get("From", ""))
                        date_str = msg.get("Date", "")
                        msg_id  = msg.get("Message-ID", f"uid_{uid}").strip("<>")
                        body    = _extract_body(msg)

                        if not body.strip():
                            new_max = max(new_max, uid)
                            continue

                        try:
                            ts = email.utils.parsedate_to_datetime(date_str).isoformat()
                        except Exception:
                            ts = datetime.now(timezone.utc).isoformat()

                        text = f"From: {sender}\nSubject: {subject}\n\n{body}"
                        yield Chunk(
                            source=self.source_type,
                            source_id=msg_id,
                            title=subject or "(no subject)",
                            timestamp=ts,
                            text=text,
                            embedding=[],
                            metadata={"folder": folder, "from": sender},
                        )
                        new_max = max(new_max, uid)

                    except Exception as e:
                        log.warning("Failed to process UID %d: %s", uid, e)

        finally:
            try:
                conn.logout()
            except Exception:
                pass

        if new_max > last_uid:
            update_state(**{state_key: new_max})
