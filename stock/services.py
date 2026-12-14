"""Stock tracking: live stock, usage / waste / counts, deliveries from closed POs, and what to order.

Everything uses the product as it was set up: stock and limits are in packs of that product, and
an amount can also be given in the product's own unit (e.g. kg for a "bag 10 kg" product), which
is converted with Product.quantity_per_pack. No product detail is copied anywhere else.
"""

import math
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Sum

from carting.models import Cart, CartItem
from inventory.models import Product, VendorProductPrice

from .models import StockMovement

ZERO = Decimal("0")
TWO_PLACES = Decimal("0.01")

NOT_COUNTED = "not_counted"
OUT = "out"
BELOW_MIN = "below_min"
REORDER = "reorder"
OK = "ok"
OVER_MAX = "over_max"
NO_LIMITS = "no_limits"
STATUS_LABELS = {
    NOT_COUNTED: "Not counted yet",
    OUT: "Out of stock",
    BELOW_MIN: "Below minimum",
    REORDER: "Order now",
    OK: "OK",
    OVER_MAX: "Above maximum",
    NO_LIMITS: "No limits set",
}
NEEDS_ORDER = {OUT, BELOW_MIN, REORDER}


class StockError(Exception):
    pass


def _q(value):
    return Decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# units (from the product itself)


def pack_word(product, count=2):
    word = (product.get_pack_type_display() or product.pack_type or "pack").lower()
    return word if count == 1 else (word + "es" if word.endswith(("x", "s", "ch", "sh")) else word + "s")


def unit_choices(product):
    """The units an amount can be given in: the pack, and the product's own unit if it has a pack size."""
    choices = [("pack", pack_word(product))]
    if product.quantity_unit and product.quantity_per_pack and Decimal(product.quantity_per_pack) > 0:
        choices.append((product.quantity_unit.lower(), product.quantity_unit))
    return choices


def to_packs(product, amount, unit="pack"):
    """Convert an amount in packs or in the product's unit to packs."""
    try:
        amount = Decimal(str(amount))
    except Exception as exc:  # noqa: BLE001
        raise StockError("Give the amount as a number.") from exc
    if amount < 0:
        raise StockError("The amount cannot be negative.")
    unit = (unit or "pack").strip().lower()
    pack_names = {"pack", "packs", (product.pack_type or "").lower(), pack_word(product, 1), pack_word(product)}
    if unit in pack_names:
        return _q(amount)
    if product.quantity_unit and unit in {product.quantity_unit.lower(), product.quantity_unit.lower() + "s"}:
        return _q(amount / Decimal(product.quantity_per_pack))
    allowed = " or ".join(label for _, label in unit_choices(product))
    raise StockError(f"{product.display_name} is counted in {allowed}.")


def describe_packs(product, packs):
    """'7 bags (70 kg)' in the product's own words."""
    if packs is None:
        return "not counted"
    packs = _q(packs)
    text = f"{packs.normalize():f} {pack_word(product, 1 if packs == 1 else 2)}"
    if product.quantity_unit and product.quantity_per_pack:
        amount = _q(packs * Decimal(product.quantity_per_pack)).normalize()
        text += f" ({amount:f} {product.quantity_unit})"
    return text


# ---------------------------------------------------------------------------
# live stock


def stock_levels(products=None):
    """{product_id: packs} for products that have any movement (others are not counted yet)."""
    movements = StockMovement.objects.all()
    if products is not None:
        movements = movements.filter(product__in=products)
    return {row["product_id"]: _q(row["total"]) for row in movements.values("product_id").annotate(total=Sum("quantity"))}


def stock_level(product):
    total = StockMovement.objects.filter(product=product).aggregate(total=Sum("quantity"))["total"]
    return None if total is None else _q(total)


def stock_status(product, level):
    if level is None:
        return NOT_COUNTED
    if level <= 0:
        return OUT
    if product.stock_min is not None and level < product.stock_min:
        return BELOW_MIN
    if product.stock_reorder_point is not None and level <= product.stock_reorder_point:
        return REORDER
    if product.stock_max is not None and level > product.stock_max:
        return OVER_MAX
    if product.stock_min is None and product.stock_reorder_point is None and product.stock_max is None:
        return NO_LIMITS
    return OK


def suggested_packs(product, level):
    """Whole packs to order now (0 if none): fill up to the maximum, or past the reorder point."""
    status = stock_status(product, level)
    if status not in NEEDS_ORDER:
        return 0
    level = level or ZERO
    target = product.stock_max
    if target is None:
        floor = max(product.stock_reorder_point or ZERO, product.stock_min or ZERO)
        target = floor + 1 if floor else Decimal("1")
    return max(1, math.ceil(target - level))


def stock_rows(only_needing_order=False):
    """One row per active product with its live stock, status and suggestion."""
    products = list(Product.objects.filter(is_active=True).order_by("display_name"))
    levels = stock_levels(products)
    rows = []
    for product in products:
        level = levels.get(product.pk)
        status = stock_status(product, level)
        if only_needing_order and status not in NEEDS_ORDER:
            continue
        rows.append(
            {
                "product": product,
                "level": level,
                "level_text": describe_packs(product, level),
                "status": status,
                "status_label": STATUS_LABELS[status],
                "needs_order": status in NEEDS_ORDER,
                "suggested": suggested_packs(product, level),
                "units": unit_choices(product),
            }
        )
    return rows


def needs_order_count():
    return sum(1 for row in stock_rows() if row["needs_order"])


# ---------------------------------------------------------------------------
# recording


def _add(product, kind, quantity, user=None, note="", purchase_order=None):
    with transaction.atomic():
        Product.objects.select_for_update().filter(pk=product.pk).first()  # one change at a time per product
        level = stock_level(product) or ZERO
        return StockMovement.objects.create(
            product=product,
            kind=kind,
            quantity=_q(quantity),
            balance_after=_q(level + _q(quantity)),
            note=(note or "")[:255],
            purchase_order=purchase_order,
            created_by=user,
        )


def record_usage(product, amount, unit="pack", user=None, waste=False, note=""):
    """Stock taken out (used in the kitchen, or thrown away). Never more than is in stock:
    stock cannot go below zero, so if more really went out, the stock was wrong and needs a count."""
    packs = to_packs(product, amount, unit)
    if packs <= 0:
        raise StockError("The amount must be more than zero.")
    with transaction.atomic():
        Product.objects.select_for_update().filter(pk=product.pk).first()
        level = stock_level(product)
        if level is None:
            raise StockError("not counted yet. Count it first, then record what is used.")
        if packs > level:
            raise StockError(
                f"only {describe_packs(product, max(level, ZERO))} in stock, so {describe_packs(product, packs)} cannot be taken out. "
                "If that much was really used, count it so the stock is right."
            )
        return _add(product, StockMovement.WASTE if waste else StockMovement.USAGE, -packs, user, note)


def record_count(product, amount, unit="pack", user=None, note=""):
    """A physical count: stock becomes exactly this. The first count is the opening stock."""
    counted = to_packs(product, amount, unit)
    with transaction.atomic():
        Product.objects.select_for_update().filter(pk=product.pk).first()
        level = stock_level(product)
        if level is None:
            return _add(product, StockMovement.OPENING, counted, user, note or "Opening stock")
        return _add(product, StockMovement.COUNT, counted - level, user, note or f"Counted {describe_packs(product, counted)}")


def record_po_delivery(purchase_order):
    """Add what was accepted on a closed PO to stock, once. Uses the quantities the invoice check
    accepted (analytics facts), else the ordered quantity."""
    if StockMovement.objects.filter(purchase_order=purchase_order, kind=StockMovement.DELIVERY).exists():
        return []
    from analytics.models import FactPurchaseOrderItem

    accepted = {
        row["product_id"]: row["accepted_quantity"]
        for row in FactPurchaseOrderItem.objects.filter(po=purchase_order).values("product_id", "accepted_quantity")
    }
    movements = []
    for item in purchase_order.items.select_related("product"):
        quantity = accepted.get(item.product_id)
        if quantity is None:
            quantity = item.quantity
        if Decimal(quantity) <= 0:
            continue
        movements.append(
            _add(item.product, StockMovement.DELIVERY, quantity, purchase_order.created_by, f"Delivered on {purchase_order.po_number}", purchase_order)
        )
    return movements


# ---------------------------------------------------------------------------
# undo

UNDOABLE = {StockMovement.OPENING, StockMovement.USAGE, StockMovement.WASTE, StockMovement.COUNT}


def undo_problem(movement):
    """Why this movement cannot be undone, or None if it can."""
    if movement.kind not in UNDOABLE:
        return "Deliveries come from closed orders and are not undone here." if movement.kind == StockMovement.DELIVERY else "An undo cannot be undone; record the change again instead."
    if hasattr(movement, "reversed_by"):
        return "Already undone."
    later_count = StockMovement.objects.filter(
        product=movement.product, kind__in=(StockMovement.OPENING, StockMovement.COUNT), pk__gt=movement.pk
    ).exclude(reversed_by__isnull=False).exists()
    if later_count:
        return "There is a later count, which already set the stock. Undo that count first, or count again."
    level = stock_level(movement.product) or ZERO
    if level - movement.quantity < 0:
        return f"Undoing this would make the stock negative (only {describe_packs(movement.product, level)} now)."
    return None


def undo_movement(movement, user=None):
    """Cancel a movement with an opposite one, keeping both in the history."""
    with transaction.atomic():
        Product.objects.select_for_update().filter(pk=movement.product_id).first()
        movement = StockMovement.objects.select_related("product").get(pk=movement.pk)
        problem = undo_problem(movement)
        if problem:
            raise StockError(problem)
        undo = _add(
            movement.product, StockMovement.REVERSAL, -movement.quantity, user,
            f"Undo: {movement.get_kind_display().lower()} of {describe_packs(movement.product, abs(movement.quantity))}",
        )
        undo.reverses = movement
        undo.save(update_fields=["reverses"])
        return undo


def last_undoable(user, product=None, within_minutes=30):
    """The user's latest stock change that can still be undone (for "undo that" by voice)."""
    from datetime import timedelta

    from django.utils import timezone

    movements = StockMovement.objects.filter(
        created_by=user, kind__in=UNDOABLE, reversed_by__isnull=True, created_at__gte=timezone.now() - timedelta(minutes=within_minutes)
    ).select_related("product")
    if product is not None:
        movements = movements.filter(product=product)
    return movements.order_by("-created_at", "-id").first()


def recent_movements(product, limit=3):
    rows = []
    for movement in StockMovement.objects.filter(product=product).select_related("created_by", "purchase_order").order_by("-created_at", "-id")[:limit]:
        rows.append(movement_row(movement))
    return rows


def movement_row(movement):
    product = movement.product
    sign = "+" if movement.quantity >= 0 else "\u2212"
    return {
        "m": movement,
        "change_text": f"{sign}{describe_packs(product, abs(movement.quantity))}",
        "balance_text": describe_packs(product, movement.balance_after),
        "by": (movement.created_by.get_full_name() or movement.created_by.email or movement.created_by.username) if movement.created_by else "",
        "undo_problem": undo_problem(movement),
        "undone": hasattr(movement, "reversed_by"),
    }


# ---------------------------------------------------------------------------
# ordering


def preferred_price(product):
    """The vendor price to order from: the vendor last ordered from (if still priced), else the cheapest."""
    prices = VendorProductPrice.objects.filter(product=product, is_active=True, vendor__is_active=True).select_related("vendor")
    from purchases.models import PurchaseOrderItem

    last_item = PurchaseOrderItem.objects.filter(product=product).select_related("purchase_order").order_by("-purchase_order__created_at").first()
    if last_item is not None:
        same_vendor = prices.filter(vendor_id=last_item.purchase_order.vendor_id).first()
        if same_vendor:
            return same_vendor
    return prices.order_by("price").first()


def add_suggestions_to_cart(user, product_ids=None, quantities=None):
    """Put the suggested packs of every product that needs ordering into the user's cart
    (or the packs given in `quantities` {product_id: packs}). A line already in the cart is
    raised to that amount, never lowered."""
    added, skipped = [], []
    cart, _ = Cart.objects.get_or_create(user=user, status=Cart.STATUS_OPEN)
    for row in stock_rows(only_needing_order=True):
        product = row["product"]
        if product_ids is not None and product.pk not in product_ids:
            continue
        price = preferred_price(product)
        if price is None:
            skipped.append(product.display_name)
            continue
        packs = (quantities or {}).get(product.pk) or row["suggested"]
        item, created = CartItem.objects.get_or_create(
            cart=cart, product=product, vendor=price.vendor, defaults={"quantity": packs, "unit_price": price.price}
        )
        if not created and item.quantity < packs:
            item.quantity = packs
            item.save(update_fields=["quantity", "updated_at"])
        added.append({"product": product.display_name, "vendor": price.vendor.name, "packs": item.quantity})
    return added, skipped
