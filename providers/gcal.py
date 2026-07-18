"""
Google Calendar provider — Google Calendar REST API v3 with OAuth2.

Auth: refresh_token stored in OS keychain as JSON under source_cfg["secret_key"].
      Credentials bootstrapped from Infisical /Google by infisical.py.

Incremental sync via syncToken — only fetches changed events since last run.
On first run or expired token (410): full fetch within time window.

Config keys (sources[] entry):
  secret_key      — keyring key holding JSON with client_id/client_secret/refresh_token
  max_age_days    — look-back window, default 90
  look_ahead_days — look-forward window, default 30
  calendar_id     — calendar to sync, default "primary"
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from typing import Generator

from ..config import get_secret, load_state, update_state
from ..ingest import Chunk

log = logging.getLogger("kern.gcal")

_TOKEN_URL   = "https://oauth2.googleapis.com/token"
_EVENTS_URL  = "https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events"


def _refresh_access_token(creds: dict) -> str:
    body = urllib.parse.urlencode({
        "client_id":     creds["client_id"],
        "client_secret": creds["client_secret"],
        "refresh_token": creds["refresh_token"],
        "grant_type":    "refresh_token",
    }).encode()
    req = urllib.request.Request(
        creds.get("token_uri", _TOKEN_URL),
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read())
    if "access_token" not in data:
        raise RuntimeError(f"Token refresh failed: {data.get('error_description', data)}")
    return data["access_token"]


def _fetch_events_page(url: str, params: dict, access_token: str) -> dict:
    full_url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        full_url,
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _event_to_chunk(event: dict) -> Chunk | None:
    uid     = event.get("id", "unknown")
    summary = event.get("summary", "(no title)")
    status  = event.get("status", "confirmed")

    if status == "cancelled":
        return None

    # Parse start time
    start_raw = event.get("start", {})
    start_str = start_raw.get("dateTime") or start_raw.get("date", "")
    end_raw   = event.get("end", {})
    end_str   = end_raw.get("dateTime") or end_raw.get("date", "")

    ts = datetime.now(timezone.utc).isoformat()
    if start_str:
        try:
            ts = datetime.fromisoformat(start_str.replace("Z", "+00:00")).isoformat()
        except Exception:
            pass

    location   = event.get("location", "")
    desc       = (event.get("description") or "")[:2000]
    video_link = event.get("hangoutLink") or (
        event.get("conferenceData", {}).get("entryPoints", [{}])[0].get("uri", "")
    )

    attendees = [
        a.get("email", "")
        for a in event.get("attendees", [])
        if a.get("email") and not a.get("self")
    ]
    organizer = event.get("organizer", {}).get("email", "")

    parts = [f"Meeting: {summary}", f"When: {start_str}" + (f" → {end_str}" if end_str else "")]
    if attendees:
        parts.append(f"Attendees: {', '.join(attendees[:20])}")
    if organizer and organizer not in attendees:
        parts.append(f"Organiser: {organizer}")
    if location:
        parts.append(f"Location: {location}")
    if video_link:
        parts.append(f"Video: {video_link}")
    if desc.strip():
        parts.append(f"\n{desc.strip()}")

    return Chunk(
        source="gcal",
        source_id=uid,
        title=summary,
        timestamp=ts,
        text="\n".join(parts),
        embedding=[],
        metadata={
            "attendees": attendees,
            "location":  location,
            "start":     start_str,
            "end":       end_str,
        },
    )


class GoogleCalendarProvider:
    source_type = "gcal"

    def __init__(self, source_cfg: dict):
        self.secret_key       = source_cfg["secret_key"]
        self.calendar_id      = source_cfg.get("calendar_id", "primary")
        self.max_age_days     = int(source_cfg.get("max_age_days", 90))
        self.look_ahead_days  = int(source_cfg.get("look_ahead_days", 30))
        self.label            = source_cfg.get("label", "google_calendar")
        self.state_key        = f"gcal_{self.label}_sync_token"
        self._creds: dict | None = None

    def _get_creds(self) -> dict:
        if self._creds:
            return self._creds
        raw = get_secret(self.secret_key)
        if not raw:
            raise RuntimeError(f"No credentials in keychain for '{self.secret_key}'")
        self._creds = json.loads(raw)
        return self._creds

    def _events_url(self) -> str:
        return _EVENTS_URL.format(cal_id=urllib.parse.quote(self.calendar_id, safe="@"))

    def fetch_new(self) -> Generator[Chunk, None, None]:
        try:
            creds = self._get_creds()
            access_token = _refresh_access_token(creds)
        except Exception as e:
            log.error("gcal auth failed for %s: %s", self.label, e)
            return

        state        = load_state()
        last_synced  = state.get(self.state_key)  # ISO timestamp of last successful sync
        url          = self._events_url()
        now          = datetime.now(timezone.utc)

        # NOTE: Google Calendar API does not return nextSyncToken when using
        # singleEvents=true with timeMin/timeMax. We use updatedMin instead:
        # first run = full time-window fetch; subsequent = only events modified since last sync.
        time_min = (now - timedelta(days=self.max_age_days)).isoformat()
        time_max = (now + timedelta(days=self.look_ahead_days)).isoformat()

        params: dict = {
            "timeMin":      time_min,
            "timeMax":      time_max,
            "singleEvents": "true",
            "orderBy":      "startTime",
            "maxResults":   "2500",
        }

        if last_synced:
            # Incremental: only events updated since last sync (still filtered by time window)
            params["updatedMin"] = last_synced
            log.info("[gcal/%s] incremental fetch since %s", self.label, last_synced[:19])
        else:
            log.info("[gcal/%s] first full fetch", self.label)

        total      = 0
        page_token = None

        while True:
            if page_token:
                params["pageToken"] = page_token
            elif "pageToken" in params:
                del params["pageToken"]

            try:
                data = _fetch_events_page(url, params, access_token)
            except Exception as e:
                log.error("gcal fetch error for %s: %s", self.label, e)
                break

            for event in data.get("items", []):
                chunk = _event_to_chunk(event)
                if chunk:
                    total += 1
                    yield chunk

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        # Save the fetch timestamp so next run is incremental
        update_state(**{self.state_key: now.isoformat()})
        log.info("[gcal/%s] fetched %d events", self.label, total)
