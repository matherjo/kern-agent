"""
Google Calendar provider via CalDAV.
No Google API key required — uses CalDAV with an app password.
Works with Google Workspace and personal Gmail calendars.

Config keys:
  username    — Google account email
  secret_key  — keyring key for the app password
  calendar_url — CalDAV URL, default auto-derived from username
  max_age_days — events to look back, default 90
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from typing import Generator
from urllib.parse import quote

import httpx

from ..config import get_secret
from ..ingest import Chunk

log = logging.getLogger("kern.gcal")

_CALDAV_BASE = "https://www.google.com/calendar/dav/{email}/events"
_NS = {
    "d":   "DAV:",
    "cs":  "urn:ietf:params:xml:ns:caldav",
    "gc":  "http://schemas.google.com/gCal/2005",
}

_REPORT_BODY = """\
<?xml version="1.0" encoding="UTF-8"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop>
    <d:getetag/>
    <c:calendar-data/>
  </d:prop>
  <c:filter>
    <c:comp-filter name="VCALENDAR">
      <c:comp-filter name="VEVENT">
        <c:time-range start="{start}" end="{end}"/>
      </c:comp-filter>
    </c:comp-filter>
  </c:filter>
</c:calendar-query>"""


def _parse_ical_value(block: str, key: str) -> str:
    m = re.search(rf"^{key}[;:][^\n]*:(.+)$", block, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _ical_to_chunks(ical_data: str, username: str) -> Generator[Chunk, None, None]:
    for event_block in re.split(r"BEGIN:VEVENT", ical_data)[1:]:
        uid       = _parse_ical_value(event_block, "UID") or "unknown"
        summary   = _parse_ical_value(event_block, "SUMMARY") or "(no title)"
        dtstart   = _parse_ical_value(event_block, "DTSTART")
        location  = _parse_ical_value(event_block, "LOCATION")
        attendees = re.findall(r"ATTENDEE[^:]*:mailto:(.+)", event_block)
        desc      = _parse_ical_value(event_block, "DESCRIPTION").replace("\\n", "\n")[:2000]

        # Parse timestamp
        ts = datetime.now(timezone.utc).isoformat()
        for fmt in ("%Y%m%dT%H%M%SZ", "%Y%m%dT%H%M%S", "%Y%m%d"):
            try:
                ts = datetime.strptime(dtstart[:len(fmt.replace("%", "XX").replace("X",""))], fmt)\
                             .replace(tzinfo=timezone.utc).isoformat()
                break
            except Exception:
                pass

        attendee_str = ", ".join(attendees[:20])
        text = f"Meeting: {summary}\nDate: {dtstart}\nAttendees: {attendee_str}\nLocation: {location}\n\n{desc}"

        yield Chunk(
            source="gcal",
            source_id=uid,
            title=summary,
            timestamp=ts,
            text=text.strip(),
            embedding=[],
            metadata={"attendees": attendees, "location": location},
        )


class GoogleCalendarProvider:
    source_type = "gcal"

    def __init__(self, source_cfg: dict):
        self.username   = source_cfg["username"]
        self.secret_key = source_cfg["secret_key"]
        self.max_age    = int(source_cfg.get("max_age_days", 90))
        self.caldav_url = source_cfg.get(
            "calendar_url",
            _CALDAV_BASE.format(email=quote(self.username)),
        )

    def _password(self) -> str:
        pw = get_secret(self.secret_key)
        if not pw:
            raise RuntimeError(f"No password found in keyring for key '{self.secret_key}'")
        return pw

    def fetch_new(self) -> Generator[Chunk, None, None]:
        now   = datetime.now(timezone.utc)
        start = (now - timedelta(days=self.max_age)).strftime("%Y%m%dT000000Z")
        end   = (now + timedelta(days=30)).strftime("%Y%m%dT000000Z")
        body  = _REPORT_BODY.format(start=start, end=end)

        try:
            r = httpx.request(
                "REPORT",
                self.caldav_url,
                content=body.encode(),
                headers={"Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
                auth=(self.username, self._password()),
                timeout=30,
            )
            r.raise_for_status()
        except Exception as e:
            log.error("CalDAV fetch failed for %s: %s", self.username, e)
            return

        ical_blocks = re.findall(r"BEGIN:VCALENDAR.*?END:VCALENDAR", r.text, re.DOTALL)
        total = 0
        for block in ical_blocks:
            for chunk in _ical_to_chunks(block, self.username):
                total += 1
                yield chunk
        log.info("[gcal/%s] %d events fetched", self.username, total)
