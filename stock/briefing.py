"""The important topics a user should hear (Alexa says them when opened) or see.

Voice-first: people should not have to open the app to learn what needs them. Short,
most important first: recon due, products to order, orders that did not reach the vendor,
invoices with differences to sort out.
"""

from purchases.models import PurchaseOrder

from .recon import recon_status
from .services import stock_rows


def _number(n):
    words = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
    return words[n] if 0 <= n < len(words) else str(n)


def briefing_topics():
    """[{"topic", "text"}] in order of importance; empty when all is well."""
    topics = []
    status = recon_status()
    if status["due"]:
        products = f"{_number(status['left'])} product{'s' if status['left'] != 1 else ''}"
        if status["recon_time"]:
            text = f"It's recon time: {products} to count."
        elif status["recon_day"]:
            text = f"Recon is today at {status['time_text']}: {products} to count."
        else:
            text = f"Recon is still open this week: {products} to count."
        topics.append({"topic": "recon", "text": text})
    to_order = [row for row in stock_rows() if row["needs_order"]]
    if to_order:
        names = " and ".join(row["product"].display_name for row in to_order[:2])
        more = f" and {_number(len(to_order) - 2)} more" if len(to_order) > 2 else ""
        topics.append({"topic": "order", "text": f"{names}{more} {'needs' if len(to_order) == 1 else 'need'} ordering."})
    not_emailed = PurchaseOrder.objects.exclude(status=PurchaseOrder.STATUS_CLOSED).exclude(vendor_email_error="").filter(vendor_emailed_at__isnull=True).count()
    if not_emailed:
        topics.append({"topic": "email", "text": f"{_number(not_emailed).capitalize()} order{'s' if not_emailed != 1 else ''} could not be emailed to the vendor. Please resend in the app."})
    mismatches = PurchaseOrder.objects.filter(
        status__in=[PurchaseOrder.STATUS_PRODUCT_MISMATCH, PurchaseOrder.STATUS_QUANTITY_MISMATCH, PurchaseOrder.STATUS_PRICE_MISMATCH]
    ).count()
    if mismatches:
        topics.append({"topic": "invoice", "text": f"{_number(mismatches).capitalize()} invoice{'s have' if mismatches != 1 else ' has'} differences to sort out in the app."})
    return topics


def spoken_briefing(limit=3):
    topics = briefing_topics()[:limit]
    return " ".join(topic["text"] for topic in topics)
