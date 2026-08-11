"""The follow button must survive being rendered more than once on a page."""

import re

from django.test import SimpleTestCase

from fedi.selectors import panel_id_for


class PanelIdTests(SimpleTestCase):
    def test_two_accounts_get_two_ids(self):
        first = panel_id_for("https://remote.example/users/bob")
        second = panel_id_for("https://remote.example/users/carol")
        self.assertNotEqual(first, second)

    def test_the_same_account_always_gets_the_same_id(self):
        actor_id = "https://remote.example/users/bob"
        self.assertEqual(panel_id_for(actor_id), panel_id_for(actor_id))

    def test_the_id_can_be_used_as_a_css_selector(self):
        # HTMX targets the panel with "#<id>", so anything a selector would
        # have to escape — a dot, an at sign — must never reach the markup.
        actor_id = "https://remote.example/users/bob.the+builder@host"
        self.assertRegex(panel_id_for(actor_id), re.compile(r"^follow-[0-9a-f]+$"))
