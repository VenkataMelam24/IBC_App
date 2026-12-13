from django.contrib import admin
from django.utils import timezone

from .models import ConnectorToken, OAuthClient


@admin.action(description="Disconnect (revoke) selected tokens")
def revoke_tokens(modeladmin, request, queryset):
    queryset.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())


@admin.register(ConnectorToken)
class ConnectorTokenAdmin(admin.ModelAdmin):
    list_display = ("user", "client", "created_at", "last_used_at", "expires_at", "revoked_at")
    list_filter = ("revoked_at",)
    readonly_fields = [field.name for field in ConnectorToken._meta.fields]
    actions = [revoke_tokens]


@admin.register(OAuthClient)
class OAuthClientAdmin(admin.ModelAdmin):
    list_display = ("client_name", "client_id", "created_at")
    readonly_fields = ("client_id", "client_name", "client_info", "created_at")
