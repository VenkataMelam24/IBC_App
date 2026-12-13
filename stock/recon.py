"""Recon: counting stock when staff are free, at least every Monday and Friday.

The recon list is in this order (the user's rule):
  1. never counted
  2. not counted for a long time (RECON_STALE_DAYS)
  3. used a lot since the last count (most packs first)
  4. near the minimum (at or below the reorder point)
Products counted since the current recon period started are left out: they are done.

Recon happens on Mondays and Fridays at RECON_TIME (18:30, Berlin); counts made earlier that day
still count. A recon period starts at 00:00 on the latest Monday or Friday. Recon is due until
RECON_ITEMS_PER_SESSION products were counted in the period, or nothing is left to count.
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Max, Sum
from django.utils import timezone

from inventory.models import Product

from .models import StockMovement
from .services import describe_packs, stock_levels

COUNT_KINDS = (StockMovement.OPENING, StockMovement.COUNT)
OUT_KINDS = (StockMovement.USAGE, StockMovement.WASTE)
RECON_WEEKDAYS = (0, 4)  # Monday, Friday

NEVER_COUNTED = 1
LONG_AGO = 2
USED_A_LOT = 3
NEAR_MINIMUM = 4


def _tz():
    return ZoneInfo(getattr(settings, "RECON_TIME_ZONE", "Europe/Berlin"))


def period_start(now=None):
    """00:00 local time on the latest Monday or Friday (today if today is one)."""
    local = timezone.localtime(now or timezone.now(), _tz())
    days_back = min((local.weekday() - day) % 7 for day in RECON_WEEKDAYS)
    start_date = local.date() - timedelta(days=days_back)
    return datetime.combine(start_date, time.min, tzinfo=_tz())


def recon_time():
    hour, minute = (int(part) for part in settings.RECON_TIME.split(":"))
    return time(hour, minute)


def recon_time_text():
    """'6:30 pm' for speech and screens."""
    t = recon_time()
    hour = t.hour % 12 or 12
    return f"{hour}:{t.minute:02d} {'am' if t.hour < 12 else 'pm'}" if t.minute else f"{hour} {'am' if t.hour < 12 else 'pm'}"


def is_recon_time(now=None):
    """On a recon day, from the recon time onwards."""
    local = timezone.localtime(now or timezone.now(), _tz())
    return local.weekday() in RECON_WEEKDAYS and local.time() >= recon_time()


def is_recon_day(now=None):
    return timezone.localtime(now or timezone.now(), _tz()).weekday() in RECON_WEEKDAYS


def recon_items(limit=None, now=None):
    """Products to count, best first, each with the reason it is on the list."""
    now = now or timezone.now()
    start = period_start(now)
    stale_days = settings.RECON_STALE_DAYS
    products = list(Product.objects.filter(is_active=True))
    levels = stock_levels(products)
    last_count = dict(
        StockMovement.objects.filter(kind__in=COUNT_KINDS).values("product_id").annotate(at=Max("created_at")).values_list("product_id", "at")
    )
    items = []
    for product in products:
        counted_at = last_count.get(product.pk)
        if counted_at and counted_at >= start:
            continue  # already counted in this recon period
        level = levels.get(product.pk)
        if counted_at is None:
            tier, reason, sort_key = NEVER_COUNTED, "Never counted", (0,)
        else:
            days = (now - counted_at).days
            used = -(
                StockMovement.objects.filter(product=product, kind__in=OUT_KINDS, created_at__gt=counted_at).aggregate(total=Sum("quantity"))["total"] or 0
            )
            near_min = level is not None and (
                (product.stock_reorder_point is not None and level <= product.stock_reorder_point)
                or (product.stock_min is not None and level <= product.stock_min)
            )
            if days >= stale_days:
                tier, reason, sort_key = LONG_AGO, f"Not counted for {days} days", (-days,)
            elif used > 0:
                tier, reason, sort_key = USED_A_LOT, f"{describe_packs(product, used)} used since the last count", (-used,)
            elif near_min:
                tier, reason, sort_key = NEAR_MINIMUM, "Near the minimum", (level,)
            else:
                continue
        items.append(
            {
                "product": product,
                "tier": tier,
                "reason": reason,
                "sort": (tier, *sort_key, product.display_name.lower()),
                "last_counted": counted_at,
                "units": None,
            }
        )
    items.sort(key=lambda item: item["sort"])
    return items[:limit] if limit else items


def counted_this_period(now=None):
    return (
        StockMovement.objects.filter(kind__in=COUNT_KINDS, created_at__gte=period_start(now))
        .values("product_id")
        .distinct()
        .count()
    )


def recon_status(now=None):
    """Where this recon period stands: {"due", "counted", "target", "left", "recon_day"}."""
    counted = counted_this_period(now)
    target = settings.RECON_ITEMS_PER_SESSION
    left = len(recon_items(now=now))
    still_to_count = min(left, max(target - counted, 0))
    return {
        "recon_day": is_recon_day(now),
        "recon_time": is_recon_time(now),
        "time_text": recon_time_text(),
        "counted": counted,
        "target": target,
        "left": still_to_count,
        "due": still_to_count > 0,
    }
