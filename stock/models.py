"""The stock ledger: every change to how much of a product is in the kitchen.

Live stock is the sum of a product's movements, so it is never a stale copy. Quantities are
in packs of the product as it was set up (Product.pack_type / quantity_per_pack / quantity_unit).
"""

from django.conf import settings
from django.db import models


class StockMovement(models.Model):
    OPENING = "opening"
    DELIVERY = "delivery"
    USAGE = "usage"
    WASTE = "waste"
    COUNT = "count"
    REVERSAL = "reversal"
    KIND_CHOICES = [
        (OPENING, "Opening stock"),
        (DELIVERY, "Delivery"),
        (USAGE, "Used"),
        (WASTE, "Waste"),
        (COUNT, "Count correction"),
        (REVERSAL, "Undo"),
    ]

    product = models.ForeignKey("inventory.Product", on_delete=models.CASCADE, related_name="stock_movements")
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    quantity = models.DecimalField(max_digits=12, decimal_places=2, help_text="Packs; negative takes stock out.")
    balance_after = models.DecimalField(max_digits=12, decimal_places=2)
    note = models.CharField(max_length=255, blank=True)
    purchase_order = models.ForeignKey("purchases.PurchaseOrder", on_delete=models.SET_NULL, blank=True, null=True, related_name="stock_movements")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True)
    # An undo is a new movement that cancels an earlier one; nothing is ever deleted.
    reverses = models.OneToOneField("self", on_delete=models.PROTECT, blank=True, null=True, related_name="reversed_by")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["product", "created_at"])]

    def __str__(self):
        return f"{self.get_kind_display()} {self.quantity} x {self.product}"
