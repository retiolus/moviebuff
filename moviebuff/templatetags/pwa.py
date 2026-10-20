"""Template tags that turn the site into an installable app."""

from django import template
from django.templatetags.static import static
from django.urls import reverse

from moviebuff.pwa.assets import APPLE_TOUCH_ICON, FAVICON_ICO, FAVICONS, VECTOR_ICON
from moviebuff.pwa.launch_images import launch_images
from moviebuff.pwa.views import APP_NAME, THEME_COLOUR

register = template.Library()


@register.inclusion_tag("moviebuff/pwa/head.html")
def pwa_head(appearance: str = "auto"):
    """Return the manifest link, the icons and the iOS launch images.

    The manifest is the one of the member's scheme when they chose it outright;
    one left to the device is light until the page's script reads it back.
    """
    manifest = reverse("manifest")
    return {
        "app_name": APP_NAME,
        "manifest": f"{manifest}?scheme=dark" if appearance == "dark" else manifest,
        "theme_colour": THEME_COLOUR,
        "vector_icon": static(VECTOR_ICON),
        "favicon_ico": static(FAVICON_ICO),
        "favicons": [{"href": icon.url, "sizes": icon.sizes} for icon in FAVICONS],
        "apple_touch_icon": APPLE_TOUCH_ICON.url,
        "launch_images": [
            {"media": image.media, "href": static(image.path)} for image in launch_images()
        ],
    }


@register.inclusion_tag("moviebuff/pwa/prompts.html")
def pwa_prompts():
    """Return the install offer, the iOS instructions and the update notice."""
    return {"app_name": APP_NAME, "icon": static("img/pwa/icon-192.png")}
