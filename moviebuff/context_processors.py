from .navigation import PRIMARY_NAV_ITEMS


def navigation(request):
    """Expose primary navigation items to all templates."""
    return {"PRIMARY_NAV_ITEMS": PRIMARY_NAV_ITEMS}
