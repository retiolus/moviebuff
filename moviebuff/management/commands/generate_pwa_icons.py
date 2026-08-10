"""Redraw every home screen icon and launch image from the mark."""

from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from moviebuff.pwa import artwork
from moviebuff.pwa.launch_images import launch_images

ICON_SIZES = (192, 256, 384, 512)
MASKABLE_SIZES = (192, 512)
FAVICON_SIZES = (16, 32)
FAVICON_ICO_SIZES = (16, 32, 48)
APPLE_TOUCH_SIZE = 180


class Command(BaseCommand):
    """Write the icon set to ``moviebuff/static/img/pwa``."""

    help = "Redraw the installable app icons and iOS launch images."

    def add_arguments(self, parser):
        parser.add_argument(
            "--skip-launch-images",
            action="store_true",
            help="Redraw the icons only, leaving the iOS launch images alone.",
        )

    def handle(self, *args, **options):
        try:
            from PIL import Image  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on the environment
            raise CommandError(
                "Pillow is required to draw the icons: pip install -r requirements-dev.txt"
            ) from exc

        target = Path(settings.BASE_DIR) / "moviebuff" / "static" / "img" / "pwa"
        target.mkdir(parents=True, exist_ok=True)
        written = 0

        (target / "icon.svg").write_text(artwork.render_svg(), encoding="utf-8")
        written += 1

        for size in ICON_SIZES:
            artwork.render_tile(size).save(target / f"icon-{size}.png", optimize=True)
            written += 1

        for size in MASKABLE_SIZES:
            image = artwork.render_tile(size, mark_scale=artwork.MARK_SCALE_MASKABLE, radius=0)
            image.save(target / f"icon-maskable-{size}.png", optimize=True)
            written += 1

        apple = artwork.render_tile(APPLE_TOUCH_SIZE, mark_scale=artwork.MARK_SCALE_APPLE, radius=0)
        apple.save(target / "apple-touch-icon.png", optimize=True)
        written += 1

        for size in FAVICON_SIZES:
            image = artwork.render_tile(size, mark_scale=artwork.MARK_SCALE_FAVICON)
            image.save(target / f"favicon-{size}.png", optimize=True)
            written += 1

        largest = max(FAVICON_ICO_SIZES)
        artwork.render_tile(largest, mark_scale=artwork.MARK_SCALE_FAVICON).save(
            target / "favicon.ico",
            sizes=[(size, size) for size in FAVICON_ICO_SIZES],
        )
        written += 1

        if not options["skip_launch_images"]:
            splash = target / "splash"
            splash.mkdir(exist_ok=True)
            for image in launch_images():
                artwork.render_splash(image.width, image.height).save(
                    splash / image.name, optimize=True
                )
                written += 1

        self.stdout.write(self.style.SUCCESS(f"Wrote {written} files to {target}"))
