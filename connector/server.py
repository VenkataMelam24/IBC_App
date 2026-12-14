"""MCP server for custom connectors (Claude and other AI apps): Inventera tools at /mcp.

Every tool runs as the Inventera user who signed in through the connector's OAuth login
(connector/oauth.py). Tools that change data (cart, purchase orders) tell Claude to
confirm with the user first.
"""

import contextvars
import functools
import re
from datetime import date
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections
from django.db.models import Q
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl

from analytics.selectors.procurement import (
    get_top_products,
    get_total_po_count,
    get_total_spend_metrics,
    get_vendor_wise_spend,
)
from carting.models import Cart, CartItem
from inventory.models import PriceHistory, Product, Vendor, VendorProductPrice
from purchases.cart_orders import CartOrderError, create_po_from_cart
from purchases.models import PurchaseOrder
from stock import services as stock

from .oauth import REGISTRATION_OPTIONS, REVOCATION_OPTIONS, SCOPE, InventeraOAuthProvider, public_base_url, resource_url, user_for_access_token

INSTRUCTIONS = (
    "Tools for Inventera, a voice-first inventory app: products, vendors, vendor prices, "
    "live stock, the cart, purchase orders, invoice check results, price history and spend. "
    "Stock is in packs of each product; amounts can also be given in the product's own unit (e.g. kg). "
    "You act as the signed-in Inventera user. Products and vendors can be given by name or id; "
    "if a name matches several, ask the user which one. "
    "Before add_to_cart, set_cart_quantity, create_purchase_order, record_stock_used, "
    "record_stock_count or order_low_stock, tell the user exactly what will change and get a yes. "
    "Creating a purchase order emails it to the vendor at once. "
    "Recon means counting stock, every Monday and Friday: use get_recon_items and record_stock_count. "
    "A wrong stock entry is cancelled with undo_last_stock_change. "
    "Invoices are uploaded and checked in the Inventera app, not through these tools."
)


def _allowed_hosts():
    hosts = {"localhost", "127.0.0.1"}
    from urllib.parse import urlparse

    base = urlparse(public_base_url())
    if base.hostname:
        hosts.add(base.hostname)
    hosts.update(getattr(settings, "MCP_EXTRA_ALLOWED_HOSTS", []))
    return sorted({h for host in hosts for h in (host, f"{host}:*")})


mcp = FastMCP(
    name="Inventera",
    instructions=INSTRUCTIONS,
    auth_server_provider=InventeraOAuthProvider(),
    auth=AuthSettings(
        issuer_url=AnyHttpUrl(public_base_url()),
        resource_server_url=AnyHttpUrl(resource_url()),
        client_registration_options=REGISTRATION_OPTIONS,
        revocation_options=REVOCATION_OPTIONS,
        required_scopes=[SCOPE],
    ),
    # No per-process session state, so several workers can serve /mcp.
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=_allowed_hosts()),
)


# ---------------------------------------------------------------------------
# helpers


def tool(fn):
    """Register a sync Django-ORM function as an async MCP tool."""

    @functools.wraps(fn)
    async def wrapper(**kwargs):
        def run():
            close_old_connections()
            try:
                return fn(**kwargs)
            finally:
                close_old_connections()

        return await sync_to_async(run)()

    return mcp.tool()(wrapper)


# Set by the voice brain (voice/brain.py) so the same tools run as the Alexa user.
voice_user = contextvars.ContextVar("voice_user", default=None)


def _current_user():
    override = voice_user.get()
    if override is not None:
        return override
    access = get_access_token()
    user = user_for_access_token(access.token) if access else None
    if user is None:
        raise ToolError("Not signed in to Inventera. Reconnect the Inventera connector in your AI app.")
    return user


def _money(value):
    return str(Decimal(value or 0).quantize(Decimal("0.01")))


def _pack(product):
    quantity = Decimal(product.quantity_per_pack).normalize()
    return f"{product.pack_type} {quantity:f} {product.quantity_unit}".strip()


def _find_one(queryset, value, what, name_fields, extra_filter=None):
    text = str(value or "").strip()
    if not text:
        raise ToolError(f"Say which {what}.")
    if text.isdigit():
        match = queryset.filter(pk=int(text)).first()
        if match:
            return match
    exact = Q()
    contains = Q()
    for field in name_fields:
        exact |= Q(**{f"{field}__iexact": text})
        contains |= Q(**{f"{field}__icontains": text})
    for query in (exact, contains | (extra_filter(text) if extra_filter else Q(pk__in=[]))):
        matches = list(queryset.filter(query).distinct()[:11])
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(f"{m} (id {m.pk})" for m in matches[:10])
            raise ToolError(f"Several {what}s match '{text}': {names}. Ask the user which one.")
    raise ToolError(f"No {what} matches '{text}'.")


_FILLER_WORDS = {"of", "the", "an", "from", "for", "and", "some", "to", "with", "please"}


def _word_query(text, fields):
    """Every word must match one of the fields, ignoring plurals: "rice bags" finds "Rice bag 10kg"."""
    query = Q()
    words = [w for w in re.split(r"[^\w%]+", text.lower()) if len(w) >= 2 and w not in _FILLER_WORDS]
    if not words:
        return None
    for word in words:
        stem = word[:-2] if word.endswith("es") and len(word) > 4 else word[:-1] if word.endswith("s") and len(word) > 3 else word
        any_field = Q()
        for field in fields:
            any_field |= Q(**{f"{field}__icontains": stem})
        query &= any_field
    return query


PRODUCT_FIELDS = ["display_name", "product_name", "aliases__alias_name"]


def _find_product(value):
    return _find_one(
        Product.objects.filter(is_active=True),
        value,
        "product",
        ["display_name", "product_name"],
        extra_filter=lambda text: Q(aliases__alias_name__icontains=text) | (_word_query(text, PRODUCT_FIELDS) or Q(pk__in=[])),
    )


def _find_vendor(value):
    return _find_one(Vendor.objects.filter(is_active=True), value, "vendor", ["name"])


def _parse_date(value, field):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ToolError(f"{field} must be a date like 2026-12-01.") from exc


def _po_key(text):
    """PO numbers compared without case, spaces or dashes ("po 20261213 kittu 01" = PO-20261213-KITTU-01)."""
    return re.sub(r"[^A-Z0-9]", "", str(text or "").upper())


def _find_po(po_number):
    text = str(po_number or "").strip()
    orders = PurchaseOrder.objects.select_related("vendor", "created_by")
    po = orders.filter(po_number__iexact=text).first()
    if po:
        return po
    key = _po_key(text)
    if not key:
        raise ToolError("Say which purchase order.")
    if not key.startswith("PO"):
        key = "PO" + key
    for candidate in orders.order_by("-created_at")[:2000]:
        if _po_key(candidate.po_number) == key:
            return candidate
    raise ToolError(f"No purchase order {text}. Use list_purchase_orders.")


def _cart_summary(user):
    cart = Cart.objects.filter(user=user, status=Cart.STATUS_OPEN).first()
    items = list(cart.items.select_related("product", "vendor").order_by("vendor__name", "product__display_name")) if cart else []
    vendors = {}
    for item in items:
        entry = vendors.setdefault(item.vendor_id, {"vendor": item.vendor.name, "vendor_id": item.vendor_id, "lines": [], "total": Decimal("0")})
        line_total = item.unit_price * item.quantity
        entry["lines"].append(
            {
                "product": item.product.display_name,
                "product_id": item.product_id,
                "pack": _pack(item.product),
                "packs": item.quantity,
                "unit_price": _money(item.unit_price),
                "line_total": _money(line_total),
            }
        )
        entry["total"] += line_total
    return {
        "vendors": [{**entry, "total": _money(entry["total"])} for entry in vendors.values()],
        "empty": not items,
    }


def _po_summary(po):
    return {
        "po_number": po.po_number,
        "vendor": po.vendor.name,
        "status": po.get_status_display(),
        "created": po.created_at.date().isoformat(),
        "created_by": po.created_by.email or po.created_by.username,
        "total": _money(po.total_amount),
        "invoice_uploaded": bool(po.invoice_file),
        "note": po.validation_note or None,
    }


# ---------------------------------------------------------------------------
# products, vendors, prices


@tool
def search_products(query: str = "", limit: int = 25) -> dict:
    """Find active products by name or alias (empty query lists all), with each vendor's
    current price. Use this before adding to the cart."""
    products = Product.objects.filter(is_active=True).prefetch_related("aliases", "vendor_prices__vendor")
    if query.strip():
        text = query.strip()
        matches = products.filter(
            Q(display_name__icontains=text) | Q(product_name__icontains=text) | Q(aliases__alias_name__icontains=text)
        ).distinct()
        words = _word_query(text, PRODUCT_FIELDS)
        products = matches if matches.exists() or words is None else products.filter(words).distinct()
    limit = max(1, min(int(limit or 25), 100))
    rows = []
    for product in products[:limit]:
        rows.append(
            {
                "product_id": product.pk,
                "name": product.display_name,
                "pack": _pack(product),
                "aliases": [alias.alias_name for alias in product.aliases.all()],
                "prices": [
                    {"vendor": price.vendor.name, "vendor_id": price.vendor_id, "price": _money(price.price), "currency": price.currency}
                    for price in product.vendor_prices.all()
                    if price.is_active and price.vendor.is_active
                ],
            }
        )
    return {"products": rows, "count": len(rows)}


@tool
def list_vendors() -> dict:
    """Active vendors with contact details and how many products they price."""
    vendors = Vendor.objects.filter(is_active=True).order_by("name")
    return {
        "vendors": [
            {
                "vendor_id": vendor.pk,
                "name": vendor.name,
                "email": vendor.email,
                "whatsapp": vendor.whatsapp_number,
                "priced_products": vendor.product_prices.filter(is_active=True).count(),
            }
            for vendor in vendors
        ]
    }


@tool
def get_price_history(product: str, vendor: str = "", limit: int = 20) -> dict:
    """Price changes for a product (optionally one vendor), newest first."""
    found = _find_product(product)
    history = PriceHistory.objects.filter(product=found).select_related("vendor")
    if vendor:
        history = history.filter(vendor=_find_vendor(vendor))
    limit = max(1, min(int(limit or 20), 100))
    return {
        "product": found.display_name,
        "changes": [
            {
                "date": row.date.isoformat(),
                "vendor": row.vendor.name,
                "previous_price": _money(row.previous_price) if row.previous_price is not None else None,
                "new_price": _money(row.effective_new_price),
                "source": row.get_change_source_display(),
            }
            for row in history[:limit]
        ],
    }


# ---------------------------------------------------------------------------
# cart and purchase orders


@tool
def get_cart() -> dict:
    """The signed-in user's open cart, grouped by vendor (one purchase order per vendor)."""
    return _cart_summary(_current_user())


@tool
def add_to_cart(product: str, vendor: str, packs: int = 1) -> dict:
    """Add packs of a product from a vendor to the user's cart at the vendor's current price.
    Confirm product, vendor, packs and price with the user first."""
    user = _current_user()
    if int(packs) < 1:
        raise ToolError("packs must be at least 1.")
    found_product = _find_product(product)
    found_vendor = _find_vendor(vendor)
    price = VendorProductPrice.objects.filter(product=found_product, vendor=found_vendor, is_active=True).first()
    if price is None:
        raise ToolError(f"{found_vendor.name} has no active price for {found_product.display_name}.")
    cart, _ = Cart.objects.get_or_create(user=user, status=Cart.STATUS_OPEN)
    item, created = CartItem.objects.get_or_create(
        cart=cart, product=found_product, vendor=found_vendor, defaults={"quantity": int(packs), "unit_price": price.price}
    )
    if not created:
        item.quantity += int(packs)
        item.save(update_fields=["quantity", "updated_at"])
    return {
        "added": f"{packs} x {found_product.display_name} ({_pack(found_product)}) from {found_vendor.name}",
        "packs_in_cart": item.quantity,
        "unit_price": _money(item.unit_price),
        "cart": _cart_summary(user),
    }


@tool
def set_cart_quantity(product: str, vendor: str, packs: int) -> dict:
    """Set how many packs of a cart line to order; 0 removes the line. Confirm with the user first."""
    user = _current_user()
    found_product = _find_product(product)
    found_vendor = _find_vendor(vendor)
    item = CartItem.objects.filter(
        cart__user=user, cart__status=Cart.STATUS_OPEN, product=found_product, vendor=found_vendor
    ).first()
    if item is None:
        raise ToolError(f"{found_product.display_name} from {found_vendor.name} is not in the cart.")
    if int(packs) <= 0:
        item.delete()
    else:
        item.quantity = int(packs)
        item.save(update_fields=["quantity", "updated_at"])
    return {"cart": _cart_summary(user)}


@tool
def create_purchase_order(vendor: str) -> dict:
    """Create a purchase order from the cart lines for one vendor (those lines leave the cart).
    Only lines already in the cart become the order: call get_cart first, and if the cart has
    nothing from that vendor, say so instead of asking to confirm. Show the user the lines and
    total and get a yes first. The PO is then in Inventera's PO
    list, where it can be downloaded as PDF and its invoice uploaded."""
    user = _current_user()
    found_vendor = _find_vendor(vendor)
    try:
        po = create_po_from_cart(user, found_vendor.pk)
    except CartOrderError as exc:
        raise ToolError(f"{exc} (vendor {found_vendor.name})") from exc
    return {"created": _po_summary(po), "items": _po_items(po)}


def _po_items(po):
    return [
        {
            "product": item.product.display_name,
            "pack": _pack(item.product),
            "packs": item.quantity,
            "unit_price": _money(item.unit_price),
            "line_total": _money(item.line_total),
        }
        for item in po.items.select_related("product")
    ]


@tool
def list_purchase_orders(status: str = "active", vendor: str = "", limit: int = 20) -> dict:
    """Purchase orders, newest first. status: "active" (not closed yet), "closed" or "all"."""
    orders = PurchaseOrder.objects.select_related("vendor", "created_by").order_by("-created_at")
    if status == "active":
        orders = orders.exclude(status=PurchaseOrder.STATUS_CLOSED)
    elif status == "closed":
        orders = orders.filter(status=PurchaseOrder.STATUS_CLOSED)
    elif status != "all":
        raise ToolError('status must be "active", "closed" or "all".')
    if vendor:
        orders = orders.filter(vendor=_find_vendor(vendor))
    limit = max(1, min(int(limit or 20), 100))
    return {"purchase_orders": [_po_summary(po) for po in orders[:limit]]}


@tool
def get_purchase_order(po_number: str) -> dict:
    """One purchase order: items, status and, once the invoice was checked, what the invoice
    showed and which differences were found."""
    po = _find_po(po_number)
    data = po.validation_data or {}
    invoice = None
    if po.invoice_file or data:
        invoice = {
            "read_by": data.get("ocr_source"),
            "net_total": data.get("invoice_net_total"),
            "tax_total": data.get("invoice_tax_total"),
            "grand_total": data.get("invoice_grand_total"),
            "lines": [
                {key: line.get(key) for key in ("name", "quantity", "unit_price", "amount")}
                for line in data.get("invoice_items") or []
            ],
            "differences": {
                key: data.get(key)
                for key in ("missing_products", "extra_products", "quantity_mismatches", "price_mismatches")
                if data.get(key)
            },
        }
    return {**_po_summary(po), "items": _po_items(po), "invoice": invoice}


@tool
def get_spend_summary(date_from: str = "", date_to: str = "") -> dict:
    """Spend from closed purchase orders: totals, spend per vendor and the top products by
    value. Dates are YYYY-MM-DD; leave empty for all time."""
    start = _parse_date(date_from, "date_from")
    end = _parse_date(date_to, "date_to")
    totals = get_total_spend_metrics(date_from=start, date_to=end)
    return {
        "period": {"from": start.isoformat() if start else None, "to": end.isoformat() if end else None},
        "gross_spend": _money(totals["gross_spend"]),
        "net_spend": _money(totals["net_spend"]),
        "tax": _money(totals["tax_spend"]),
        "purchase_orders": get_total_po_count(date_from=start, date_to=end)["po_count"],
        "by_vendor": [{"vendor": row["vendor_name"], "spend": _money(row["total_spend"])} for row in get_vendor_wise_spend(date_from=start, date_to=end)],
        "top_products": [
            {"product": row["product_name"], "value": _money(row["metric_value"])}
            for row in get_top_products(by="value", date_from=start, date_to=end)[:10]
        ],
    }


def build_mcp_app():
    """Starlette app with /mcp and the OAuth endpoints (mounted by config/asgi.py)."""
    return mcp.streamable_http_app()


# ---------------------------------------------------------------------------
# stock


def _stock_row(row):
    product = row["product"]
    return {
        "product": product.display_name,
        "product_id": product.pk,
        "pack": _pack(product),
        "in_stock": row["level_text"],
        "in_stock_packs": str(row["level"]) if row["level"] is not None else None,
        "status": row["status_label"],
        "min": str(product.stock_min) if product.stock_min is not None else None,
        "reorder_at": str(product.stock_reorder_point) if product.stock_reorder_point is not None else None,
        "max": str(product.stock_max) if product.stock_max is not None else None,
        "suggested_order_packs": row["suggested"] or None,
        "units": [label for _, label in row["units"]],
    }


@tool
def get_stock(product: str = "", only_to_order: bool = False) -> dict:
    """Live stock: how much is in the kitchen, its status against min / reorder point / max, and
    how many packs to order. Give a product for one, or only_to_order for what needs ordering."""
    if product:
        found = _find_product(product)
        rows = [row for row in stock.stock_rows() if row["product"].pk == found.pk]
    else:
        rows = stock.stock_rows(only_needing_order=only_to_order)
    return {"stock": [_stock_row(row) for row in rows]}


@tool
def record_stock_used(product: str, amount: float, unit: str = "pack", waste: bool = False) -> dict:
    """Record stock taken out of the kitchen (used), or thrown away (waste=true). unit is "pack"
    or the product's own unit such as kg. Repeat product and amount to the user and get a yes first."""
    _current_user()
    found = _find_product(product)
    try:
        movement = stock.record_usage(found, amount, unit, user=_current_user(), waste=waste)
    except stock.StockError as exc:
        # e.g. more than is in stock: tell the user and offer to count it instead.
        raise ToolError(f"{found.display_name}: {exc}") from exc
    taken = stock.describe_packs(found, -movement.quantity)
    left = stock.describe_packs(found, movement.balance_after)
    status = stock.STATUS_LABELS[stock.stock_status(found, movement.balance_after)]
    return {
        "recorded": f"{'Waste' if waste else 'Used'}: {taken} of {found.display_name}",
        "in_stock_now": left,
        "status": status,
        "say": f"Done. {taken} of {found.display_name} {'thrown away' if waste else 'used'}; {left} left" + (f", {status.lower()}." if status not in ("OK", "No limits set") else "."),
    }


@tool
def record_stock_count(product: str, amount: float, unit: str = "pack") -> dict:
    """Record a physical count: stock becomes exactly this amount (the first count is the opening
    stock). unit is "pack" or the product's own unit. Confirm with the user first."""
    found = _find_product(product)
    try:
        movement = stock.record_count(found, amount, unit, user=_current_user())
    except stock.StockError as exc:
        raise ToolError(str(exc)) from exc
    counted = stock.describe_packs(found, movement.balance_after)
    if movement.kind == movement.OPENING:
        say = f"Saved. {found.display_name}: {counted}, the first count."
    elif movement.quantity == 0:
        say = f"Saved. {found.display_name}: {counted}, same as the system."
    else:
        before = stock.describe_packs(found, movement.balance_after - movement.quantity)
        diff = stock.describe_packs(found, abs(movement.quantity))
        say = f"Saved. {found.display_name}: {counted}. The system had {before}, so {diff} {'more' if movement.quantity > 0 else 'less'}."
    return {
        "in_stock_now": counted,
        "change": stock.describe_packs(found, movement.quantity) if movement.quantity >= 0 else "-" + stock.describe_packs(found, -movement.quantity),
        "status": stock.STATUS_LABELS[stock.stock_status(found, movement.balance_after)],
        "say": say,
    }


@tool
def order_low_stock() -> dict:
    """Put the suggested packs of everything that needs ordering into the user's cart (from the
    vendor last ordered from, else the cheapest). Read the list from get_stock(only_to_order=true)
    to the user and get a yes first. Then create_purchase_order per vendor sends the orders."""
    added, skipped = stock.add_suggestions_to_cart(_current_user())
    return {"added_to_cart": added, "no_vendor_price": skipped, "cart": _cart_summary(_current_user())}


# ---------------------------------------------------------------------------
# recon and briefing


@tool
def get_briefing() -> dict:
    """What needs the user's attention now, most important first: recon due, products to order,
    orders that could not be emailed, invoices with differences. Use for "anything new?"."""
    from stock.briefing import briefing_topics

    topics = briefing_topics()
    return {"topics": [topic["text"] for topic in topics], "all_good": not topics}


@tool
def get_recon_items(count: int = 5) -> dict:
    """Recon (stock count) list, best first: never counted, not counted for long, used a lot
    since the last count, near the minimum. It does not show the expected stock (count blind).
    For "start recon": ask the count of one product at a time, repeat it back, record it with
    record_stock_count after a yes, say the difference, then go on to the next."""
    from stock.recon import recon_items, recon_status

    status = recon_status()
    count = max(1, min(int(count or 5), 20))
    items = recon_items(limit=count)
    first = items[0]["product"] if items else None
    return {
        "ask_first": f"How many {stock.pack_word(first)} of {first.display_name} are there?" if first else "Nothing to count right now.",
        "recon_due": status["due"],
        "still_to_count": status["left"],
        "counted_this_period": status["counted"],
        "items": [
            {"product": item["product"].display_name, "pack": _pack(item["product"]), "reason": item["reason"],
             "count_in": [label for _, label in stock.unit_choices(item["product"])]}
            for item in items
        ],
    }


@tool
def undo_last_stock_change(product: str = "") -> dict:
    """Cancel the user's own latest stock change (used, waste or count) from the last 30 minutes,
    optionally for one product. The undo is recorded too; nothing is deleted. Say what will be
    undone and get a yes first."""
    user = _current_user()
    found = _find_product(product) if product else None
    movement = stock.last_undoable(user, found)
    if movement is None:
        raise ToolError("There is no recent stock change of yours to undo.")
    try:
        undo = stock.undo_movement(movement, user=user)
    except stock.StockError as exc:
        raise ToolError(f"{movement.product.display_name}: {exc}") from exc
    what = f"{movement.get_kind_display().lower()} of {stock.describe_packs(movement.product, abs(movement.quantity))}"
    left = stock.describe_packs(movement.product, undo.balance_after)
    return {"undone": what, "product": movement.product.display_name, "in_stock_now": left,
            "say": f"Undone: {what} of {movement.product.display_name}. {left} in stock now."}
