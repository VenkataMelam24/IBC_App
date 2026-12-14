"""OAuth 2.1 sign-in for the Claude custom connector (claude.ai, Claude Desktop).

The MCP SDK serves the OAuth endpoints (/authorize, /token, /register, /revoke and the
/.well-known metadata); this module is the storage behind them plus the consent step.

1. Claude registers itself at /register (that grants nothing).
2. /authorize stores the request and sends the browser to /connector/consent/?request=<id>,
   where the user logs in to Inventera if needed and presses Allow.
3. Allow creates a one-time code and sends the browser back to Claude with it.
4. Claude trades the code (with its PKCE verifier) at /token for an access token and a
   refresh token. /mcp then runs every tool as that user.
"""

import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlparse

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import close_old_connections, transaction
from django.utils import timezone
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .models import ConnectorToken, OAuthAuthorization, OAuthClient

SCOPE = "inventera"
ACCESS_PREFIX = "inventera_at_"
REFRESH_PREFIX = "inventera_rt_"
AUTHORIZATION_TTL = timedelta(minutes=10)  # log in and press Allow within this time
CODE_TTL = timedelta(minutes=5)  # Claude trades the code right away

REGISTRATION_OPTIONS = ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE])
REVOCATION_OPTIONS = RevocationOptions(enabled=True)


class ConsentError(Exception):
    """The consent request is unknown, expired or already decided."""


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def public_base_url():
    return settings.MCP_PUBLIC_BASE_URL.rstrip("/")


def resource_url():
    return f"{public_base_url()}/mcp"


def consent_url(authorization_id):
    return f"{public_base_url()}/connector/consent/?request={authorization_id}"


def _active_user(user_id):
    user = get_user_model().objects.filter(pk=user_id).first() if user_id else None
    return user if user is not None and user.is_active else None


# ---------------------------------------------------------------------------
# storage (sync; the provider runs these in Django's sync thread)


def _get_client(client_id):
    row = OAuthClient.objects.filter(pk=client_id).first()
    return OAuthClientInformationFull.model_validate(row.client_info) if row else None


def _register_client(client_info):
    if not client_info.client_id:
        raise RegistrationError("invalid_client_metadata", "client_id missing")
    for uri in client_info.redirect_uris or []:
        if uri.scheme != "https" and not (uri.scheme == "http" and uri.host in ("localhost", "127.0.0.1")):
            raise RegistrationError("invalid_redirect_uri", "Redirect URIs must use https (or http on localhost).")
    OAuthClient.objects.create(
        client_id=client_info.client_id,
        client_name=(client_info.client_name or "")[:200],
        client_info=client_info.model_dump(mode="json", exclude_none=True),
    )


def _start_authorization(client, params):
    # Housekeeping: sign-in attempts older than a day are of no use to anyone.
    OAuthAuthorization.objects.filter(created_at__lt=timezone.now() - timedelta(days=1)).delete()
    row = OAuthAuthorization.objects.create(
        client_id=client.client_id,
        redirect_uri=str(params.redirect_uri),
        redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
        code_challenge=params.code_challenge,
        scopes=params.scopes or [SCOPE],
        state=params.state,
        resource=params.resource,
        expires_at=timezone.now() + AUTHORIZATION_TTL,
    )
    return consent_url(row.id)


def _load_code(client, code):
    row = OAuthAuthorization.objects.filter(
        code_hash=_hash(code), client_id=client.client_id, used_at__isnull=True, user__isnull=False
    ).first()
    if row is None or row.decided_at is None:
        return None
    return AuthorizationCode(
        code=code,
        scopes=list(row.scopes or [SCOPE]),
        expires_at=(row.decided_at + CODE_TTL).timestamp(),
        client_id=row.client_id,
        code_challenge=row.code_challenge,
        redirect_uri=row.redirect_uri,
        redirect_uri_provided_explicitly=row.redirect_uri_provided_explicitly,
        resource=row.resource,
    )


def _issue_tokens(user, client_id, scopes, resource):
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    now = timezone.now()
    access_ttl = timedelta(hours=settings.MCP_ACCESS_TOKEN_HOURS)
    ConnectorToken.objects.create(
        user=user,
        client_id=client_id,
        token_hash=_hash(access),
        refresh_token_hash=_hash(refresh),
        scopes=" ".join(scopes),
        resource=resource,
        expires_at=now + access_ttl,
        refresh_expires_at=now + timedelta(days=settings.MCP_REFRESH_TOKEN_DAYS),
    )
    return OAuthToken(
        access_token=access,
        token_type="Bearer",
        expires_in=int(access_ttl.total_seconds()),
        refresh_token=refresh,
        scope=" ".join(scopes),
    )


def _exchange_code(client, code):
    with transaction.atomic():
        row = OAuthAuthorization.objects.select_for_update().filter(code_hash=_hash(code.code), used_at__isnull=True).first()
        if row is None or row.client_id != client.client_id:
            raise TokenError("invalid_grant", "authorization code is invalid or was already used")
        row.used_at = timezone.now()
        row.save(update_fields=["used_at"])
        user = _active_user(row.user_id)
        if user is None:
            raise TokenError("invalid_grant", "this Inventera account is not active")
        return _issue_tokens(user, client.client_id, code.scopes, code.resource)


def _token_by_refresh(client_id, refresh):
    if not refresh.startswith(REFRESH_PREFIX):
        return None
    return ConnectorToken.objects.filter(
        refresh_token_hash=_hash(refresh), client_id=client_id, revoked_at__isnull=True
    ).first()


def _load_refresh(client, refresh):
    row = _token_by_refresh(client.client_id, refresh)
    if row is None or row.refresh_expires_at <= timezone.now():
        return None
    return RefreshToken(
        token=refresh,
        client_id=client.client_id,
        scopes=row.scopes.split(),
        expires_at=int(row.refresh_expires_at.timestamp()),
    )


def _exchange_refresh(client, refresh, scopes):
    with transaction.atomic():
        row = _token_by_refresh(client.client_id, refresh.token)
        if row is None:
            raise TokenError("invalid_grant", "refresh token is invalid")
        row.revoked_at = timezone.now()  # rotate: the old access and refresh token stop working
        row.save(update_fields=["revoked_at"])
        user = _active_user(row.user_id)
        if user is None:
            raise TokenError("invalid_grant", "this Inventera account is not active")
        return _issue_tokens(user, client.client_id, scopes or refresh.scopes, row.resource)


def user_for_access_token(token):
    """The active user an access token belongs to, or None. Also records when it was last used."""
    if not token or not token.startswith(ACCESS_PREFIX):
        return None
    row = ConnectorToken.objects.select_related("user").filter(
        token_hash=_hash(token), revoked_at__isnull=True, expires_at__gt=timezone.now()
    ).first()
    if row is None or not row.user.is_active:
        return None
    now = timezone.now()
    if row.last_used_at is None or now - row.last_used_at > timedelta(minutes=5):
        ConnectorToken.objects.filter(pk=row.pk).update(last_used_at=now)
    return row.user


def _load_access(token):
    if user_for_access_token(token) is None:
        return None
    row = ConnectorToken.objects.get(token_hash=_hash(token))
    return AccessToken(
        token=token,
        client_id=row.client_id,
        scopes=row.scopes.split(),
        expires_at=int(row.expires_at.timestamp()),
        resource=row.resource,
    )


def _revoke(token):
    field = "refresh_token_hash" if isinstance(token, RefreshToken) else "token_hash"
    ConnectorToken.objects.filter(**{field: _hash(token.token)}, revoked_at__isnull=True).update(revoked_at=timezone.now())


def _db(fn):
    """Run a storage function from the async OAuth endpoints."""

    def work(*args):
        close_old_connections()
        try:
            return fn(*args)
        finally:
            close_old_connections()

    return sync_to_async(work)


class InventeraOAuthProvider:
    """OAuthAuthorizationServerProvider for the MCP SDK's auth routes, backed by Django models."""

    async def get_client(self, client_id):
        return await _db(_get_client)(client_id)

    async def register_client(self, client_info):
        await _db(_register_client)(client_info)

    async def authorize(self, client, params: AuthorizationParams):
        if params.resource and params.resource.rstrip("/") != resource_url():
            raise AuthorizeError("invalid_request", "This server only issues tokens for its /mcp endpoint.")
        return await _db(_start_authorization)(client, params)

    async def load_authorization_code(self, client, authorization_code):
        return await _db(_load_code)(client, authorization_code)

    async def exchange_authorization_code(self, client, authorization_code):
        return await _db(_exchange_code)(client, authorization_code)

    async def load_refresh_token(self, client, refresh_token):
        return await _db(_load_refresh)(client, refresh_token)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        return await _db(_exchange_refresh)(client, refresh_token, scopes)

    async def load_access_token(self, token):
        return await _db(_load_access)(token)

    async def revoke_token(self, token):
        await _db(_revoke)(token)


# ---------------------------------------------------------------------------
# consent page (Django view, user is logged in)


def pending_authorization(authorization_id):
    try:
        row = OAuthAuthorization.objects.select_related("client").filter(pk=authorization_id).first()
    except (ValueError, ValidationError):
        raise ConsentError("This sign-in link is not valid. Start again from Claude.") from None
    if row is None or row.decided_at is not None or row.expires_at <= timezone.now():
        raise ConsentError("This sign-in link has expired. Start again from Claude.")
    return row


def describe_authorization(row):
    return {
        "client_name": row.client.client_name or "An app",
        "redirect_host": urlparse(row.redirect_uri).netloc,
    }


def decide_authorization(authorization_id, user, approve):
    """Record the answer and return the URL to send the browser to: Claude's redirect URI with
    a one-time code, or with error=access_denied."""
    with transaction.atomic():
        row = pending_authorization(authorization_id)
        row.decided_at = timezone.now()
        if not approve or not user.is_active:
            row.save(update_fields=["decided_at"])
            return construct_redirect_uri(
                row.redirect_uri, error="access_denied", error_description="The user denied access.", state=row.state
            )
        code = secrets.token_urlsafe(32)
        row.user = user
        row.code_hash = _hash(code)
        row.save(update_fields=["decided_at", "user", "code_hash"])
        return construct_redirect_uri(row.redirect_uri, code=code, state=row.state)
