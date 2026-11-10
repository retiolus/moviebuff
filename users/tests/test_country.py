"""The country a member reads release dates for."""

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from moviebuff.countries import (
    default_country,
    forget_served_countries,
    reference_country,
    served_countries,
)
from users.models import UserProfile, get_or_create_profile


class ReferenceCountryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cls.profile = get_or_create_profile(cls.user)
        forget_served_countries()

    def test_the_language_decides_while_nobody_has_chosen(self):
        self.assertEqual(reference_country(self.profile, "fr"), "FR")
        self.assertEqual(reference_country(self.profile, "en"), "US")

    def test_a_stored_country_outranks_the_language(self):
        self.profile.country = "BE"
        self.assertEqual(reference_country(self.profile, "en"), "BE")

    def test_a_country_nobody_offers_falls_back_rather_than_being_served(self):
        # Rows carrying a country dropped from the list must not make the page
        # print a flag for a place nothing was ever fetched for.
        self.profile.country = "ZZ"
        self.assertEqual(reference_country(self.profile, "fr"), "FR")

    @override_settings(CALENDAR_COUNTRY="BE")
    def test_a_language_nobody_mapped_falls_back_to_the_server(self):
        self.assertEqual(reference_country(self.profile, "de"), "BE")
        self.assertEqual(default_country(), "BE")

    def test_the_countries_served_hold_every_language_this_server_reads_in(self):
        # The common case is a member who never opens Settings, so the country
        # their language implies has to be fetched for whether or not anybody
        # has stored it.
        self.assertLessEqual({"FR", "US"}, served_countries())

    def test_a_stored_country_joins_the_ones_served(self):
        self.profile.country = "JP"
        self.profile.save(update_fields=["country"])
        forget_served_countries()
        self.assertIn("JP", served_countries())


class CountrySettingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")

    def setUp(self):
        self.client.force_login(self.user)
        cache.clear()

    def _account_post(self, **extra):
        return self.client.post(
            reverse("settings"),
            {"tab": "account", "display_name": "", "summary": "", "website": "", **extra},
        )

    def test_choosing_a_country_stores_it(self):
        self._account_post(country="BE")
        self.assertEqual(UserProfile.objects.get(user=self.user).country, "BE")

    def test_clearing_the_choice_stores_the_empty_string(self):
        UserProfile.objects.filter(user=self.user).update(country="BE")
        self._account_post(country="")
        self.assertEqual(UserProfile.objects.get(user=self.user).country, "")

    def test_a_country_nobody_offers_is_refused(self):
        UserProfile.objects.filter(user=self.user).update(country="BE")
        self._account_post(country="ZZ")
        self.assertEqual(UserProfile.objects.get(user=self.user).country, "BE")

    def test_a_post_that_does_not_carry_the_field_leaves_it_alone(self):
        # Not the same thing as clearing it: a panel that never drew the select
        # is not a member saying they have no country.
        UserProfile.objects.filter(user=self.user).update(country="BE")
        self._account_post()
        self.assertEqual(UserProfile.objects.get(user=self.user).country, "BE")

    def test_the_choice_reaches_no_other_server(self):
        from fedi.services.profiles import FEDERATED_FIELDS

        self.assertNotIn("country", FEDERATED_FIELDS)

    def test_the_panel_offers_the_countries_with_their_flags(self):
        response = self.client.get(reverse("settings"))
        self.assertContains(response, 'name="country"')
        self.assertContains(response, "🇫🇷")

    def test_a_refused_form_comes_back_with_every_country_still_offered(self):
        response = self._account_post(gravatar_slug="not a slug!", country="BE")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<option value="BE"')
        self.assertContains(response, 'value="dark"')
