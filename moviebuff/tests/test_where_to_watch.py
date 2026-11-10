"""Where a reader can watch a title, read back from what a refresh stored."""

from django.test import SimpleTestCase

from moviebuff.where_to_watch import watch_offers

PROVIDERS = {
    "FR": [
        {"name": "Netflix", "logo": "/netflix.png", "free": False},
        {"name": "arte.tv", "logo": "/arte.png", "free": True},
    ],
    "US": [{"name": "Hulu", "logo": "/hulu.png", "free": False}],
}


class WatchOffersTests(SimpleTestCase):
    def test_a_row_stored_before_logos_were_kept_still_names_its_services(self):
        self.assertEqual(
            watch_offers({"FR": ["Netflix"]}, "fr"),
            [{"name": "Netflix", "logo": "", "free": False}],
        )

    def test_a_country_nothing_was_stored_for_offers_nothing(self):
        self.assertEqual(watch_offers(PROVIDERS, "JP"), [])
        self.assertEqual(watch_offers({}, "FR"), [])
