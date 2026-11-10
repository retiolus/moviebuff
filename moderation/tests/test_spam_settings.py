"""The mention filter's settings: who may change them, what is checked, what the log keeps."""

from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediSpamSettings
from fedi.services.spam import spam_settings
from moderation.models import Capability, ModerationAction
from users.models import SignUpSettings

from .harness import a_member, a_role, staff

Kind = ModerationAction.Kind
SECRET = "casino bonus"


def valid(**changes) -> dict:
    form = {
        "form": "mentions",
        "enabled": "on",
        "min_mentions": "3",
        "new_account_hours": "24",
        "keywords": "",
        "kept_days": "14",
    }
    return {**form, **changes}


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class SpamSettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = staff("admin", a_role("Admins", 10, Capability.MANAGE_SETTINGS))

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse("moderation_settings")

    def save(self, **changes):
        return self.client.post(self.url, valid(**changes))

    def test_the_page_shows_the_filter_with_the_defaults_until_it_is_saved(self):
        page = self.client.get(self.url)

        form = page.context["mentions_form"]
        self.assertEqual(form["min_mentions"].value(), 3)
        self.assertEqual(form["kept_days"].value(), 14)
        self.assertTrue(form["enabled"].value())
        self.assertContains(page, "Mention filter")
        self.assertFalse(FediSpamSettings.objects.exists())

    def test_only_who_manages_settings_may_change_them(self):
        self.client.force_login(a_member("stranger"))
        self.assertEqual(self.save().status_code, 404)
        self.client.force_login(staff("mod", a_role("Mods", 5, Capability.MANAGE_REPORTS)))
        self.assertEqual(self.save().status_code, 403)

        self.assertFalse(FediSpamSettings.objects.exists())

    def test_saving_writes_the_one_row_and_logs_which_settings_changed(self):
        response = self.save(min_mentions="5", kept_days="30", new_account_hours="48")

        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        saved = spam_settings()
        self.assertEqual(
            (saved.min_mentions, saved.kept_days, saved.new_account_hours), (5, 30, 48)
        )
        line = ModerationAction.objects.get(kind=Kind.SPAM_SETTINGS_CHANGED)
        self.assertEqual(line.by, self.admin)
        self.assertEqual(line.data["fields"], ["min_mentions", "new_account_hours", "kept_days"])
        self.assertNotIn("keyword_lines", line.data)
        self.assertEqual(FediSpamSettings.objects.count(), 1)

    def test_saving_what_is_already_so_changes_and_logs_nothing(self):
        response = self.save()

        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)], ["Nothing changed."]
        )
        self.assertFalse(ModerationAction.objects.exists())

    def test_the_filter_can_be_turned_off(self):
        self.save(enabled="")

        self.assertFalse(spam_settings().enabled)
        self.assertEqual(
            ModerationAction.objects.get(kind=Kind.SPAM_SETTINGS_CHANGED).data["fields"],
            ["enabled"],
        )

    def test_the_log_says_that_the_words_changed_and_how_many_never_which(self):
        self.save(keywords=f"{SECRET}\n\n  Free   Money \nCASINO BONUS\n")

        self.assertEqual(spam_settings().keywords, f"{SECRET}\nFree Money")
        line = ModerationAction.objects.get(kind=Kind.SPAM_SETTINGS_CHANGED)
        self.assertEqual(line.data, {"fields": ["keywords"], "keyword_lines": 2})
        reader = staff("reader", a_role("Readers", 60, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(reader)
        page = self.client.get(reverse("moderation_log"))
        self.assertContains(page, "changed the <strong>mention filter</strong>")
        self.assertContains(page, "2 listed words or phrases")
        self.assertNotContains(page, SECRET)
        self.assertNotIn(SECRET, str(line.data))

    def test_values_out_of_range_are_refused_next_to_their_field(self):
        for field, value in [
            ("min_mentions", "0"),
            ("min_mentions", "51"),
            ("new_account_hours", "0"),
            ("new_account_hours", "721"),
            ("kept_days", "0"),
            ("kept_days", "91"),
            ("kept_days", "many"),
        ]:
            with self.subTest(field=field, value=value):
                response = self.save(**{field: value})

                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.context["mentions_form"].errors[field])
        self.assertFalse(FediSpamSettings.objects.exists())

    def test_too_many_or_too_long_a_list_is_refused(self):
        many = self.save(keywords="\n".join(f"word{n}" for n in range(201)))
        long = self.save(keywords="x" * 101)
        huge = self.save(keywords="y" * 5001)

        for response in (many, long, huge):
            self.assertEqual(response.status_code, 400)
            self.assertTrue(response.context["mentions_form"].errors["keywords"])
        self.assertFalse(FediSpamSettings.objects.exists())

    def test_the_two_forms_of_the_page_do_not_overwrite_each_other(self):
        SignUpSettings.objects.create(pk=1, mode="closed", closed_message="Come back later")

        self.save(min_mentions="7")
        sign_ups = self.client.post(
            self.url, {"mode": "open", "reason_required": "", "closed_message": "Welcome"}
        )

        self.assertRedirects(sign_ups, self.url, fetch_redirect_response=False)
        self.assertEqual(spam_settings().min_mentions, 7)
        self.assertEqual(SignUpSettings.objects.get().mode, "open")

    def test_a_mistake_in_one_form_leaves_the_other_as_it_was(self):
        response = self.save(min_mentions="0")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.context["form"].errors)
