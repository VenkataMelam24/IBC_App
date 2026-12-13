from django.contrib import admin

from .models import StockMovement


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ("created_at", "product", "kind", "quantity", "balance_after", "created_by")
    list_filter = ("kind",)
    readonly_fields = [f.name for f in StockMovement._meta.fields]
