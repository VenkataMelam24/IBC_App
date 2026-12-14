"""Storage for the Claude custom connector's OAuth sign-in (see connector/oauth.py).

Tokens and codes are stored only as SHA-256 hashes.
"""

import uuid

from django.conf import settings
from django.db import models


class OAuthClient(models.Model):
    """An app (claude.ai, Claude Desktop) that registered itself at /register."""

    client_id = models.CharField(max_length=255, primary_key=True)
    client_name = models.CharField(max_length=200, blank=True)
    client_info = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.client_name or self.client_id


class OAuthAuthorization(models.Model):
    """One sign-in attempt: created at /authorize, decided on the consent page, then traded for
    tokens at /token with the one-time code."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name="authorizations")
    redirect_uri = models.TextField()
    redirect_uri_provided_explicitly = models.BooleanField(default=True)
    code_challenge = models.CharField(max_length=255)
    scopes = models.JSONField(default=list)
    state = models.TextField(blank=True, null=True)
    resource = models.TextField(blank=True, null=True)
    expires_at = models.DateTimeField()
    decided_at = models.DateTimeField(blank=True, null=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, blank=True, null=True)
    code_hash = models.CharField(max_length=64, blank=True, null=True, unique=True)
    used_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)


class ConnectorToken(models.Model):
    """An access token (and its refresh token) that lets a Claude client act as a user."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="connector_tokens")
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name="tokens")
    token_hash = models.CharField(max_length=64, unique=True)
    refresh_token_hash = models.CharField(max_length=64, unique=True)
    scopes = models.CharField(max_length=255, default="inventera")
    resource = models.TextField(blank=True, null=True)
    expires_at = models.DateTimeField()
    refresh_expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(blank=True, null=True)
    revoked_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user} via {self.client}"
