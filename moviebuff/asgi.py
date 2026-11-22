"""ASGI entry point: exposes ``application``."""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "moviebuff.settings")

application = get_asgi_application()
