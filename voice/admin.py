from django.contrib import admin

from .models import AlexaDevice


@admin.register(AlexaDevice)
class AlexaDeviceAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "linked_at", "last_used_at")
    readonly_fields = ("device_id", "pairing_code", "pairing_expires_at", "created_at", "last_used_at")
