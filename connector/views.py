from django.contrib.auth.decorators import login_required
from urllib.parse import urlparse

from django.contrib import messages
from django.http import HttpResponseRedirect
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .models import ConnectorToken

from .oauth import ConsentError, decide_authorization, describe_authorization, pending_authorization, resource_url


@login_required
@require_http_methods(["GET", "POST"])
def consent(request):
    """Step 2 of the connector sign-in: the logged-in user allows (or denies) the AI app access."""
    authorization_id = request.POST.get("request") or request.GET.get("request") or ""
    try:
        if request.method == "POST":
            approve = request.POST.get("decision") == "allow"
            return HttpResponseRedirect(decide_authorization(authorization_id, request.user, approve))
        row = pending_authorization(authorization_id)
    except ConsentError as exc:
        return render(request, "connector/consent.html", {"error": str(exc), "page_title": "Connect an app"}, status=400)
    return render(
        request,
        "connector/consent.html",
        {
            **describe_authorization(row),
            "request_id": row.id,
            "page_title": "Connect an app",
            "page_subtitle": "Allow an AI app to use Inventera as you.",
        },
    )


def _connections(user):
    """Apps this user connected that can still act as them, one row per app."""
    rows = ConnectorToken.objects.select_related("client").filter(
        user=user, revoked_at__isnull=True, refresh_expires_at__gt=timezone.now()
    )
    apps = {}
    for row in rows:
        entry = apps.setdefault(
            row.client_id,
            {"client_id": row.client_id, "name": row.client.client_name or "AI app", "connected_at": row.created_at, "last_used_at": None},
        )
        entry["connected_at"] = min(entry["connected_at"], row.created_at)
        if row.last_used_at and (entry["last_used_at"] is None or row.last_used_at > entry["last_used_at"]):
            entry["last_used_at"] = row.last_used_at
    return sorted(apps.values(), key=lambda entry: entry["connected_at"], reverse=True)


@login_required
def connector_page(request):
    """Sidebar page (MCP Server): the URL to add in an AI app, how to connect, and connected apps."""
    url = resource_url()
    host = urlparse(url).hostname or ""
    return render(
        request,
        "connector/connector_page.html",
        {
            "connector_url": url,
            "is_local_address": host in {"localhost", "127.0.0.1"} or host.endswith(".local"),
            "connections": _connections(request.user),
        },
    )


@login_required
@require_POST
def disconnect(request, client_id):
    count = ConnectorToken.objects.filter(user=request.user, client_id=client_id, revoked_at__isnull=True).update(
        revoked_at=timezone.now()
    )
    if count:
        messages.success(request, "Disconnected. That app can no longer use Inventera as you.")
    return redirect("connector:connector_page")
