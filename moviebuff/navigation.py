from django.utils.translation import gettext_lazy as _

# Read once at import, rendered on every request: the labels have to stay lazy
# so each reader gets them in their own language.
PRIMARY_NAV_ITEMS = [
    {
        "label": _("Dashboard"),
        "url_name": "dashboard",
    },
    {
        "label": _("Search"),
        "url_name": "search_movies",
    },
    {
        "label": _("Local"),
        "url_name": "local_timeline",
    },
]
