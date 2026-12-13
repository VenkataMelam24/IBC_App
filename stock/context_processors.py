def stock_needs_order(request):
    """Sidebar badge (products to order) and the recon reminder banner, on every page."""
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    from .recon import recon_status
    from .services import needs_order_count

    return {"stock_needs_order_count": needs_order_count(), "recon": recon_status()}
