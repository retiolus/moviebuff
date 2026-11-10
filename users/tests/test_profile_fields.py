"""What a member writes about themselves, and where it is shown."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ProfileFieldsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def setUp(self):
        self.client.force_login(self.user)

    def save_account(self, **fields):
        data = {
            "tab": "account",
            "display_name": "",
            "summary": "",
            "website": "",
            "gravatar_slug": "",
        }
        data.update(fields)
        return self.client.post(reverse("settings"), data)

    def test_a_member_without_a_chosen_name_goes_by_their_handle(self):
        self.assertEqual(self.user.userprofile.name, "alice")

    def test_a_chosen_name_is_what_they_are_called(self):
        profile = self.user.userprofile
        profile.display_name = "Alice B."
        profile.save(update_fields=["display_name"])

        self.assertEqual(profile.name, "Alice B.")

    def test_the_account_panel_saves_a_name_a_bio_and_a_link(self):
        response = self.save_account(
            display_name="Alice B.",
            summary="Watches too much noir.",
            website="https://alice.example",
        )

        self.assertEqual(response.status_code, 302)
        profile = self.user.userprofile
        profile.refresh_from_db()
        self.assertEqual(profile.display_name, "Alice B.")
        self.assertEqual(profile.summary, "Watches too much noir.")
        self.assertEqual(profile.website, "https://alice.example")

    def test_a_name_padded_with_spaces_is_stored_without_them(self):
        self.save_account(display_name="  Alice B.  ")

        self.user.userprofile.refresh_from_db()
        self.assertEqual(self.user.userprofile.display_name, "Alice B.")

    def test_an_address_that_is_not_one_is_refused_next_to_its_field(self):
        response = self.save_account(display_name="Alice B.", website="not a url")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a valid URL")
        self.user.userprofile.refresh_from_db()
        # Nothing on the panel is saved when one field on it is refused.
        self.assertEqual(self.user.userprofile.display_name, "")

    def test_the_profile_page_shows_the_name_the_bio_and_the_link(self):
        profile = self.user.userprofile
        profile.display_name = "Alice B."
        profile.summary = "Watches too much noir."
        profile.website = "https://alice.example"
        profile.save()

        response = self.client.get(reverse("actor", args=["alice"]))

        self.assertContains(response, "Alice B.")
        self.assertContains(response, "Watches too much noir.")
        self.assertContains(response, 'rel="me nofollow noopener"')
        # The handle is what anybody has to type to reach them, so it stays.
        self.assertContains(response, "@alice")

    def test_a_page_without_a_chosen_name_shows_the_handle_once(self):
        response = self.client.get(reverse("actor", args=["alice"]))

        self.assertContains(response, "alice")
        self.assertNotContains(response, "text-body-secondary small mb-1")

    def test_a_gravatar_name_that_could_aim_the_fetch_elsewhere_is_refused(self):
        # The value is pasted into the path of the address the picture comes
        # from, so a slash or a pair of dots in it points that fetch at another
        # part of their host.
        response = self.save_account(gravatar_slug="../../evil")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "letters, digits, dots, dashes and underscores")
        self.user.userprofile.refresh_from_db()
        self.assertEqual(self.user.userprofile.gravatar_slug, "")

    def test_clearing_the_gravatar_name_leaves_no_second_spelling_of_empty(self):
        profile = self.user.userprofile
        profile.gravatar_slug = "alice"
        profile.save(update_fields=["gravatar_slug"])

        self.save_account(gravatar_slug="")

        profile.refresh_from_db()
        self.assertEqual(profile.gravatar_slug, "")
