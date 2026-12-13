"""Alexa notifications through Amazon's Proactive Events API.

Sends an AMAZON.MessageAlert.Activated event to an Alexa account: the Echo shows the yellow
light and says "You have a new message from IBC Kitchen ..." when asked for notifications.
Users must allow notifications for the skill in the Alexa app (Skills > IBC Kitchen > Settings).
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from django.conf import settings

log = logging.getLogger(__name__)

TOKEN_URL = "https://api.amazon.com/auth/o2/token"


class NotifyError(Exception):
    pass


def _access_token():
    if not settings.ALEXA_CLIENT_ID or not settings.ALEXA_CLIENT_SECRET:
        raise NotifyError("ALEXA_CLIENT_ID / ALEXA_CLIENT_SECRET are not set.")
    response = httpx.post(
        TOKEN_URL,
        data={
            "grant_type": "client_credentials",
            "client_id": settings.ALEXA_CLIENT_ID,
            "client_secret": settings.ALEXA_CLIENT_SECRET,
            "scope": "alexa::proactive_events",
        },
        timeout=10,
    )
    if response.status_code != 200:
        raise NotifyError(f"Amazon token request failed: HTTP {response.status_code}")
    return response.json()["access_token"]


def _events_url():
    base = settings.ALEXA_API_ENDPOINT.rstrip("/")
    if settings.ALEXA_EVENTS_STAGE == "live":
        return f"{base}/v1/proactiveEvents"
    return f"{base}/v1/proactiveEvents/stages/development"


def send_message_alert(alexa_user_ids, sender="IBC Kitchen", count=1, token=None):
    """Notify these Alexa accounts. Returns {user_id: "sent" | error text}."""
    token = token or _access_token()
    now = datetime.now(UTC)
    results = {}
    for user_id in alexa_user_ids:
        event = {
            "timestamp": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "referenceId": str(uuid.uuid4()),
            "expiryTime": (now + timedelta(hours=12)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "event": {
                "name": "AMAZON.MessageAlert.Activated",
                "payload": {
                    "state": {"status": "UNREAD", "freshness": "NEW"},
                    "messageGroup": {"creator": {"name": sender}, "count": count, "urgency": "URGENT"},
                },
            },
            "relevantAudience": {"type": "Unicast", "payload": {"user": user_id}},
        }
        try:
            response = httpx.post(_events_url(), json=event, headers={"Authorization": f"Bearer {token}"}, timeout=10)
        except httpx.HTTPError as exc:
            results[user_id] = f"error: {exc.__class__.__name__}"
            continue
        results[user_id] = "sent" if response.status_code in (200, 202) else f"HTTP {response.status_code}: {response.text[:200]}"
    return results
