from django.conf import settings


def branding(request):
    """Product and business names for every template."""
    return {
        "product_name": settings.PRODUCT_NAME,
        "product_tagline": settings.PRODUCT_TAGLINE,
        "business_name": settings.BUSINESS_NAME,
    }
