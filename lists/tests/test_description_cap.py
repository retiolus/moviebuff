"""What a list is for is said in at most DESCRIPTION_MAX_LENGTH characters."""

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.utils_actor import ensure_activitypub_identity
from lists.models import (
    DESCRIPTION_MAX_LENGTH,
    NOTE_MAX_LENGTH,
    List,
    ListMember,
    Role,
    Visibility,
)
from lists.selectors import list_header
from lists.services import list_create, list_update
from movies.models import Movie

TOO_LONG = "é" * (DESCRIPTION_MAX_LENGTH + 1)
JUST_RIGHT = "é" * DESCRIPTION_MAX_LENGTH


def member(username):
    user = User.objects.create_user(username, password="pass-for-tests")
    ensure_activitypub_identity(user, expose=True)
    return user


class DescriptionCapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = member("owner")
        cls.editor = member("editor")
        cls.film = Movie.objects.create(tmdb_id=129, title="Spirited Away")
        cls.lst = List.objects.create(owner=cls.owner, title="Ghibli", visibility="public")
        ListMember.objects.create(list=cls.lst, user=cls.editor, role=Role.EDITOR)

    def assert_refused_next_to_description(self, response):
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertEqual(list(form.errors), ["description"])
        self.assertEqual([e.code for e in form.errors.as_data()["description"]], ["max_length"])
        self.assertContains(
            response, f'<div class="invalid-feedback d-block">{form.errors["description"][0]}'
        )

    def test_a_description_over_the_cap_is_refused_next_to_its_field(self):
        self.client.force_login(self.owner)
        url = reverse("list_edit", args=[self.lst.pk])
        fields = {"title": "Ghibli", "visibility": Visibility.PUBLIC}

        response = self.client.post(url, {**fields, "description": TOO_LONG})

        self.assert_refused_next_to_description(response)
        self.lst.refresh_from_db()
        self.assertEqual(self.lst.description, "")
        with self.assertRaises(ValidationError) as refused:
            list_update(lst=self.lst, title="Ghibli", description=TOO_LONG)
        self.assertIn("description", refused.exception.error_dict)
        with self.assertRaises(ValidationError):
            list_create(owner=self.owner, title="Too", description=TOO_LONG, visibility="public")
        self.assertFalse(List.objects.filter(title="Too").exists())

        response = self.client.post(url, {**fields, "description": JUST_RIGHT})

        self.assertRedirects(response, self.lst.get_absolute_url(), fetch_redirect_response=False)
        self.lst.refresh_from_db()
        self.assertEqual(self.lst.description, JUST_RIGHT)

    def test_the_new_list_form_holds_the_same_cap(self):
        self.client.force_login(self.editor)
        url = reverse("list_add", args=["movie", self.film.pk])
        fields = {"list": "new", "title": "Comfort", "visibility": Visibility.FOLLOWERS}

        response = self.client.post(url, {**fields, "description": TOO_LONG})

        self.assert_refused_next_to_description(response)
        self.assertFalse(List.objects.filter(title="Comfort").exists())

        response = self.client.post(url, {**fields, "description": JUST_RIGHT})

        self.assertRedirects(response, self.film.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(List.objects.get(title="Comfort").description, JUST_RIGHT)

    def test_a_line_break_counts_once_as_the_browser_counted_it(self):
        typed = "a\r\n" + "é" * (DESCRIPTION_MAX_LENGTH - 2)
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("list_edit", args=[self.lst.pk]),
            {"title": "Ghibli", "visibility": Visibility.PUBLIC, "description": typed},
        )

        self.assertRedirects(response, self.lst.get_absolute_url(), fetch_redirect_response=False)
        self.lst.refresh_from_db()
        self.assertEqual(self.lst.description, typed.replace("\r\n", "\n"))
        response = self.client.post(
            reverse("list_add", args=["movie", self.film.pk]),
            {"list": "new", "title": "Comfort", "visibility": "public", "description": typed},
        )
        self.assertRedirects(response, self.film.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(List.objects.get(title="Comfort").description, typed.replace("\r\n", "\n"))
        entry = List.objects.get(title="Comfort").entries.get()
        note = "a\r\n" + "é" * (NOTE_MAX_LENGTH - 2)
        self.client.post(reverse("list_entry_note", args=[entry.list_id, entry.pk]), {"note": note})
        entry.refresh_from_db()
        self.assertEqual(entry.note, note.replace("\r\n", "\n"))

    def test_an_editor_saving_an_old_description_over_the_cap_is_asked_to_shorten_it(self):
        # As a row written before the cap: the database itself sets no limit.
        old = "x" * (DESCRIPTION_MAX_LENGTH + 500)
        List.objects.filter(pk=self.lst.pk).update(description=old)
        self.client.force_login(self.editor)
        url = reverse("list_edit", args=[self.lst.pk])

        response = self.client.post(url, {"title": "Studio Ghibli", "description": old})

        self.assert_refused_next_to_description(response)
        self.lst.refresh_from_db()
        self.assertEqual((self.lst.title, self.lst.description), ("Ghibli", old))

        response = self.client.post(
            url, {"title": "Studio Ghibli", "description": old[:DESCRIPTION_MAX_LENGTH]}
        )

        self.assertRedirects(response, self.lst.get_absolute_url(), fetch_redirect_response=False)
        self.lst.refresh_from_db()
        self.assertEqual(
            (self.lst.title, self.lst.description), ("Studio Ghibli", old[:DESCRIPTION_MAX_LENGTH])
        )

    @override_settings(
        ACTIVITYPUB_ENABLED=True,
        ACTIVITYPUB_DOMAIN="https://example.com",
        ROOT_URLCONF="moviebuff.urls",
    )
    def test_an_old_description_over_the_cap_is_cut_on_the_wire(self):
        # As a row written before the cap, typed in a browser that sends CRLF.
        old = "  " + "line\r\n" * DESCRIPTION_MAX_LENGTH
        List.objects.filter(pk=self.lst.pk).update(description=old)
        self.lst.refresh_from_db()
        sent = ("line\n" * DESCRIPTION_MAX_LENGTH).strip()[:DESCRIPTION_MAX_LENGTH]

        shelf = self.client.get(
            reverse("list_detail", args=[self.lst.pk]), HTTP_ACCEPT="application/activity+json"
        ).json()

        self.assertEqual(list_header(self.lst).description, sent)
        self.assertEqual(shelf["content"], sent)
        self.assertEqual(len(shelf["content"]), DESCRIPTION_MAX_LENGTH)
