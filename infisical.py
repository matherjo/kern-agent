"""
Infisical credential client for kern-agent.

Authenticates with a machine identity (clientId + clientSecret),
pulls secrets from specified paths, and maps them into local_agent
source configs + keychain entries.

Why: credentials are managed once in Infisical. New tenants get
a machine identity provisioned; kern-agent bootstraps itself from
there — no manual credential entry for each source.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from typing import Any

log = logging.getLogger("kern.infisical")

# Maps Infisical secret paths → source configs.
# Each entry: (imap_host, email_key, password_key, label, folders)
_IMAP_SOURCES = [
    ("imappro.zoho.com",    "/Email", "ZOHO_JONATHAN_EMAIL", "ZOHO_JONATHAN_APP_PASSWORD", "zoho_jonathan", ["INBOX"]),
    ("imappro.zoho.com",    "/Email", "ZOHO_ORDERS_EMAIL",   "ZOHO_ORDERS_APP_PASSWORD",   "zoho_orders",   ["INBOX"]),
    ("imap.mail.me.com",    "/Email", "ICLOUD_EMAIL",        "ICLOUD_APP_PASSWORD",         "icloud",        ["INBOX"]),
]


class InfisicalClient:
    def __init__(self, url: str, client_id: str, client_secret: str, project_id: str):
        self.url        = url.rstrip("/")
        self.client_id  = client_id
        self.client_secret = client_secret
        self.project_id = project_id
        self._token: str | None = None

    def _request(self, method: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
        url = f"{self.url}{path}"
        data = json.dumps(body).encode() if body else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Infisical {method} {path} → {e.code}: {e.read().decode()[:200]}")

    def login(self) -> str:
        d = self._request("POST", "/api/v1/auth/universal-auth/login", {
            "clientId": self.client_id,
            "clientSecret": self.client_secret,
        })
        self._token = d["accessToken"]
        return self._token

    def get_secret(self, path: str, key: str, environment: str = "dev") -> str | None:
        if not self._token:
            self.login()
        params = urllib.parse.urlencode({
            "workspaceId": self.project_id,
            "environment": environment,
            "secretPath": path,
        })
        try:
            d = self._request("GET", f"/api/v3/secrets/raw/{key}?{params}", token=self._token)
            return d.get("secret", {}).get("secretValue")
        except Exception as e:
            log.debug("Secret not found %s/%s: %s", path, key, e)
            return None

    def list_secrets(self, path: str, environment: str = "dev") -> dict[str, str]:
        """Return {key: value} for all secrets at path."""
        if not self._token:
            self.login()
        params = urllib.parse.urlencode({
            "workspaceId": self.project_id,
            "environment": environment,
            "secretPath": path,
        })
        try:
            d = self._request("GET", f"/api/v3/secrets/raw?{params}", token=self._token)
            return {s["secretKey"]: s["secretValue"] for s in d.get("secrets", [])}
        except Exception as e:
            log.warning("Failed to list secrets at %s: %s", path, e)
            return {}

    def test(self) -> bool:
        try:
            self.login()
            return True
        except Exception as e:
            log.error("Infisical connection failed: %s", e)
            return False


def bootstrap_sources(client: InfisicalClient) -> tuple[list[dict], int]:
    """
    Pull credentials from Infisical, store passwords in keychain,
    return (source_configs, count_found).
    """
    from .config import set_secret

    sources = []
    found = 0

    # IMAP sources
    for host, path, email_key, pass_key, label, folders in _IMAP_SOURCES:
        email_val = client.get_secret(path, email_key)
        pass_val  = client.get_secret(path, pass_key)
        if not email_val or not pass_val:
            log.debug("Skipping %s — credentials not found in Infisical", label)
            continue

        secret_key = f"imap_{label}"
        set_secret(secret_key, pass_val)
        sources.append({
            "type":       "imap_email",
            "label":      label,
            "host":       host,
            "port":       993,
            "username":   email_val,
            "secret_key": secret_key,
            "folders":    folders,
            "max_age_days": 90,
        })
        found += 1
        log.info("Configured IMAP source: %s (%s)", label, email_val)

    # Google Calendar — OAuth2 via refresh token stored in Infisical /Google
    google = client.list_secrets("/Google")
    gcal_client_id     = google.get("CLIENT_ID")
    gcal_client_secret = google.get("CLIENT_SECRET")
    gcal_refresh_token = google.get("REFRESH_TOKEN")
    gcal_token_uri     = google.get("TOKEN_URI", "https://oauth2.googleapis.com/token")

    if gcal_client_id and gcal_client_secret and gcal_refresh_token:
        creds_json = json.dumps({
            "client_id":     gcal_client_id,
            "client_secret": gcal_client_secret,
            "refresh_token": gcal_refresh_token,
            "token_uri":     gcal_token_uri,
        })
        secret_key = "gcal_oauth_primary"
        set_secret(secret_key, creds_json)
        sources.append({
            "type":            "gcal",
            "label":           "google_calendar",
            "secret_key":      secret_key,
            "calendar_id":     "primary",
            "max_age_days":    90,
            "look_ahead_days": 30,
        })
        found += 1
        log.info("Configured gcal source from Infisical /Google OAuth credentials")
    else:
        log.debug("gcal skipped — CLIENT_ID/CLIENT_SECRET/REFRESH_TOKEN not all present in /Google")

    return sources, found


def make_client_from_keychain() -> InfisicalClient | None:
    """Reconstruct client from keychain-stored credentials. Returns None if not configured."""
    from .config import get_secret
    raw = get_secret("infisical_identity")
    if not raw:
        return None
    try:
        d = json.loads(raw)
        return InfisicalClient(
            url=d["url"],
            client_id=d["client_id"],
            client_secret=d["client_secret"],
            project_id=d["project_id"],
        )
    except Exception as e:
        log.error("Failed to parse Infisical identity from keychain: %s", e)
        return None
