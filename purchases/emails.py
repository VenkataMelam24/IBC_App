"""Email a purchase order to its vendor, with a copy to the business (settings.PO_EMAIL_CC).

Vendors see the business name (settings.BUSINESS_NAME); Inventera only signs off at the bottom.

The email and the attached PDF list products and quantities only: no prices, no totals.
Sending never blocks creating the PO; the result is stored on the PO so it can be resent.
"""

import logging

from django.conf import settings
from django.core.mail import EmailMessage
from django.utils import timezone

from .pdf import build_purchase_order_pdf

log = logging.getLogger(__name__)


def _business():
    return settings.BUSINESS_NAME or settings.PRODUCT_NAME


def _pack_text(item):
    product = item.product
    word = (product.get_pack_type_display() or "pack").lower()
    word = word if item.quantity == 1 else word + "s"
    size = f"{product.quantity_per_pack.normalize():f} {product.quantity_unit}".strip() if product.quantity_per_pack else ""
    return f"{item.quantity} {word}" + (f" of {size}" if size else "")


def _body(purchase_order):
    lines = [
        f"Hello {purchase_order.vendor.name},",
        "",
        f"Please deliver the following order for {_business()} (order {purchase_order.po_number}):",
        "",
    ]
    for number, item in enumerate(purchase_order.items.select_related("product").order_by("product__display_name"), start=1):
        lines.append(f"{number}. {item.product.display_name}: {_pack_text(item)}")
    lines += [
        "",
        "The order is also attached as a PDF. Please quote the order number on the delivery note and invoice.",
        "",
        "Thank you,",
        _business(),
    ]
    if settings.BUSINESS_NAME:
        lines += ["", f"-- Sent with {settings.PRODUCT_NAME}"]
    return "\n".join(lines)


def send_po_email(purchase_order):
    """Send the PO to the vendor (CC the business). Returns (sent, message for the user)."""
    to = (purchase_order.vendor.email or "").strip()
    if not to:
        error = f"{purchase_order.vendor.name} has no email address."
        purchase_order.vendor_email_error = error
        purchase_order.save(update_fields=["vendor_email_error", "updated_at"])
        return False, error
    subject = f"Purchase order {purchase_order.po_number} from {_business()}"
    if settings.PO_EMAIL_REDIRECT_TO:  # local / test: never email a real vendor
        subject = f"[TEST, for {to}] {subject}"
        to = settings.PO_EMAIL_REDIRECT_TO
    cc = [address for address in settings.PO_EMAIL_CC if address.lower() != to.lower()]
    message = EmailMessage(
        subject=subject,
        body=_body(purchase_order),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[to],
        cc=cc,
        reply_to=cc[:1] or None,
    )
    message.attach(f"{purchase_order.po_number}.pdf", build_purchase_order_pdf(purchase_order), "application/pdf")
    try:
        message.send(fail_silently=False)
    except Exception as exc:  # noqa: BLE001 - SMTP problems must not lose the PO
        log.warning("Emailing %s to %s failed: %s", purchase_order.po_number, to, exc)
        purchase_order.vendor_email_error = f"Email failed: {exc.__class__.__name__}"[:255]
        purchase_order.save(update_fields=["vendor_email_error", "updated_at"])
        return False, f"The order could not be emailed to {to}. Use Resend email."
    purchase_order.vendor_emailed_at = timezone.now()
    purchase_order.vendor_emailed_to = ", ".join([to, *cc])[:255]
    purchase_order.vendor_email_error = ""
    purchase_order.save(update_fields=["vendor_emailed_at", "vendor_emailed_to", "vendor_email_error", "updated_at"])
    return True, f"Emailed to {purchase_order.vendor.name} ({to})" + (f", copy to {', '.join(cc)}" if cc else "") + "."
