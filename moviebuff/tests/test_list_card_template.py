"""The body of a card whose post carries a list."""

from django.template.loader import render_to_string
from django.test import SimpleTestCase


def a_list_card(**changes) -> dict:
    card = {
        "kind": "list",
        "title": "Grim ones",
        "href": "/lists/1/",
        "count": 1,
        "reading": False,
        "posters": ({"url": "/p.jpg", "title": "Dune"},),
        "warning": "",
    }
    return {**card, **changes}


class AListCardBodyTests(SimpleTestCase):
    def test_a_warning_folds_the_name_and_the_posters_behind_it(self):
        body = render_to_string(
            "moviebuff/partials/activity_list.html", {"card": a_list_card(warning="Violence")}
        )

        folded = body[body.index('<details class="activity-spoiler">') : body.index("</details>")]
        self.assertIn("Violence", folded)
        self.assertIn("Grim ones", folded)
        self.assertIn('alt="Dune"', folded)

    def test_without_a_warning_nothing_is_folded(self):
        body = render_to_string("moviebuff/partials/activity_list.html", {"card": a_list_card()})

        self.assertNotIn("<details", body)
        self.assertIn("Grim ones", body)

    def test_the_posters_open_the_list_out_of_the_keyboards_and_screen_readers_way(self):
        body = render_to_string("moviebuff/partials/activity_list.html", {"card": a_list_card()})

        self.assertIn('class="activity-list-posters list-unstyled" aria-hidden="true"', body)
        self.assertIn('<a href="/lists/1/" class="d-block ratio ratio-2x3" tabindex="-1">', body)
