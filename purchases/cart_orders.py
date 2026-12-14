"""Turn a user's open cart lines for one vendor into a purchase order.

Used by the PO page and by the Claude connector, so both create orders the same way.
"""

from django.db import transaction

from carting.models import Cart

from .models import PurchaseOrder, PurchaseOrderItem


class CartOrderError(Exception):
    pass


def create_po_from_cart(user, vendor_id):
    cart = Cart.objects.filter(user=user, status=Cart.STATUS_OPEN).first()
    if cart is None:
        raise CartOrderError("Cart is empty.")

    vendor_items = list(
        cart.items.select_related("product", "vendor")
        .filter(vendor_id=vendor_id)
        .order_by("product__display_name")
    )
    if not vendor_items:
        raise CartOrderError("No cart items found for that vendor.")

    with transaction.atomic():
        purchase_order = PurchaseOrder.objects.create(
            vendor=vendor_items[0].vendor,
            created_by=user,
        )
        PurchaseOrderItem.objects.bulk_create(
            [
                PurchaseOrderItem(
                    purchase_order=purchase_order,
                    product=item.product,
                    quantity=item.quantity,
                    unit_price=item.unit_price,
                    line_total=item.unit_price * item.quantity,
                )
                for item in vendor_items
            ]
        )
        cart.items.filter(pk__in=[item.pk for item in vendor_items]).delete()

    # Email the vendor (copy to the business) right away; a failed email keeps the PO and can be resent.
    from .emails import send_po_email

    send_po_email(purchase_order)
    return purchase_order
