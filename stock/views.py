from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from inventory.models import Product

from . import recon, services
from .models import StockMovement


@login_required
def stock_list(request):
    only = request.GET.get("show") == "order"
    all_rows = services.stock_rows()
    for row in all_rows:
        row["recent"] = services.recent_movements(row["product"])
    rows = [row for row in all_rows if row["needs_order"]] if only else all_rows
    if only:
        for row in rows:
            price = services.preferred_price(row["product"])
            row["vendor"] = price.vendor.name if price else None
    return render(
        request,
        "stock/stock_list.html",
        {
            "rows": rows,
            "show_order": only,
            "needs_order": sum(1 for row in all_rows if row["needs_order"]),
            "not_counted": sum(1 for row in all_rows if row["status"] == services.NOT_COUNTED),
        },
    )


@login_required
@require_POST
def record(request, product_id):
    product = get_object_or_404(Product, pk=product_id, is_active=True)
    action = request.POST.get("action")
    amount = request.POST.get("amount", "")
    unit = request.POST.get("unit", "pack")
    try:
        if action == "count":
            movement = services.record_count(product, amount, unit, user=request.user)
        elif action in ("usage", "waste"):
            movement = services.record_usage(product, amount, unit, user=request.user, waste=action == "waste")
        else:
            raise services.StockError("Choose Use, Waste or Count.")
    except services.StockError as exc:
        messages.error(request, f"{product.display_name}: {exc}")
    else:
        now_text = services.describe_packs(product, movement.balance_after)
        if movement.kind == StockMovement.COUNT:
            before = movement.balance_after - movement.quantity
            if movement.quantity == 0:
                detail = "matches the system."
            else:
                more_less = "more" if movement.quantity > 0 else "less"
                detail = f"system had {services.describe_packs(product, before)}, so {services.describe_packs(product, abs(movement.quantity))} {more_less}."
            messages.success(request, f"{product.display_name}: counted {now_text}; {detail}")
        else:
            messages.success(request, f"{product.display_name}: {movement.get_kind_display().lower()} saved. In stock now: {now_text}.")
    return redirect(request.POST.get("next") or "stock:stock_list")


@login_required
@require_POST
def add_to_cart(request):
    ids = {int(i) for i in request.POST.getlist("product") if i.isdigit()}
    if request.POST.get("selected") and not ids:
        messages.error(request, "Tick at least one product to order.")
        return redirect("/stock/?show=order")
    quantities = {}
    for product_id in ids:
        value = request.POST.get(f"packs_{product_id}", "")
        if value.isdigit() and int(value) > 0:
            quantities[product_id] = int(value)
    added, skipped = services.add_suggestions_to_cart(request.user, ids or None, quantities)
    if added:
        messages.success(request, f"Added {len(added)} product{'s' if len(added) != 1 else ''} to the cart. Review it and create the order.")
    if skipped:
        messages.error(request, "No vendor price for: " + ", ".join(skipped) + ". Add a vendor price first.")
    if not added and not skipped:
        messages.info(request, "Nothing needs ordering right now.")
    return redirect("carting:cart_detail" if added else "stock:stock_list")


@login_required
def recon_page(request):
    items = recon.recon_items()
    for item in items:
        item["units"] = services.unit_choices(item["product"])
    return render(request, "stock/recon.html", {"items": items, "status": recon.recon_status(), "period_start": recon.period_start().date()})


@login_required
@require_POST
def undo(request, movement_id):
    movement = get_object_or_404(StockMovement.objects.select_related("product"), pk=movement_id)
    try:
        reversal = services.undo_movement(movement, user=request.user)
    except services.StockError as exc:
        messages.error(request, f"{movement.product.display_name}: {exc}")
    else:
        messages.success(
            request,
            f"{movement.product.display_name}: undone ({movement.get_kind_display().lower()}). "
            f"In stock now: {services.describe_packs(movement.product, reversal.balance_after)}.",
        )
    return redirect(request.POST.get("next") or "stock:stock_list")


@login_required
def stock_log(request):
    """Every stock change, newest first (filter by product)."""
    movements = StockMovement.objects.select_related("product", "created_by", "purchase_order").order_by("-created_at", "-id")
    product_id = request.GET.get("product", "")
    if product_id.isdigit():
        movements = movements.filter(product_id=int(product_id))
    return render(
        request,
        "stock/log.html",
        {
            "rows": [services.movement_row(m) for m in movements[:200]],
            "products": Product.objects.filter(stock_movements__isnull=False).distinct().order_by("display_name"),
            "selected": int(product_id) if product_id.isdigit() else None,
        },
    )


@login_required
def history(request, product_id):
    product = get_object_or_404(Product, pk=product_id)
    movements = StockMovement.objects.filter(product=product).select_related("created_by", "purchase_order").order_by("-created_at", "-id")[:200]
    level = services.stock_level(product)
    return render(
        request,
        "stock/history.html",
        {
            "product": product,
            "movements": [services.movement_row(m) for m in movements],
            "level_text": services.describe_packs(product, level),
            "status_label": services.STATUS_LABELS[services.stock_status(product, level)],
            "units": services.unit_choices(product),
        },
    )
