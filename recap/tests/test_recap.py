"""Making a recap of a year, and reading it by its link."""

import datetime
from unittest import mock
from urllib.parse import quote, unquote

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.audience import Visibility
from fedi.models import FediActivity
from moviebuff.year_facts import revive
from moviebuff.year_page import draw
from movies.models import Movie, Watched
from notifications.tests.harness import a_member
from recap.card import card_svg
from recap.models import Recap
from recap.services import make_recap, publish_recap, revoke_recap
from recap.tasks import draw_card
from users.invitations import username_in, via_token
from users.models import HIDDEN_RESTRICTIONS, get_or_create_profile

YEAR = 2025
IN_JANUARY = datetime.date(2026, 1, 10)
IN_MARCH = datetime.date(2026, 3, 1)


def at(month, day=1):
    return timezone.make_aware(datetime.datetime(YEAR, month, day, 20))


class MakingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="nina", password="pwd")
        for n in range(5):
            movie = Movie.objects.create(title=f"Film {n}", genres=["Drama"])
            Watched.objects.create(user=cls.user, movie=movie, watched_date=at(n + 1))
        cls.secret = Movie.objects.create(title="Kept to myself")
        Watched.objects.create(
            user=cls.user, movie=cls.secret, watched_date=at(9), visibility=Visibility.DIRECT
        )

    def make(self, audience=Recap.Audience.PUBLIC, today=IN_JANUARY):
        return make_recap(user=self.user, year=YEAR, audience=audience, today=today)

    def test_a_recap_cannot_be_made_before_the_year_is_over(self):
        with self.assertRaises(ValidationError):
            self.make(today=datetime.date(YEAR, 12, 30))

    def test_a_public_recap_leaves_private_entries_out_and_everything_keeps_them(self):
        self.assertEqual(len(self.make().facts["films"]), 5)
        self.assertEqual(len(self.make(Recap.Audience.EVERYTHING).facts["films"]), 6)

    def test_making_it_again_keeps_the_link_unless_it_now_counts_more(self):
        key = self.make().key
        self.assertEqual(self.make().key, key)
        wider = self.make(Recap.Audience.EVERYTHING).key
        self.assertNotEqual(wider, key)
        self.assertEqual(self.make().key, wider)
        self.assertEqual(Recap.objects.count(), 1)

    def test_after_january_a_recap_made_is_final(self):
        self.make()
        with self.assertRaises(ValidationError):
            self.make(today=IN_MARCH)

    def test_a_year_with_too_little_in_it_makes_no_recap(self):
        # A sensitive title is left out of a recap, so it does not count towards one.
        Movie.objects.filter(title="Film 0").update(sensitive_categories=["erotica"])
        with self.assertRaises(ValidationError):
            self.make()

    def test_taking_it_back_stops_the_link(self):
        recap = self.make()
        self.assertTrue(revoke_recap(user=self.user, year=YEAR))
        self.assertEqual(self.client.get(recap.get_absolute_url()).status_code, 404)


class ReadingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="omar", password="pwd")
        cls.other = get_user_model().objects.create_user(username="pia", password="pwd")
        for n in range(5):
            movie = Movie.objects.create(title=f"Seen {n}", genres=["Comedy"], runtime="90")
            Watched.objects.create(user=cls.user, movie=movie, watched_date=at(n + 2, 3))
        Watched.objects.create(
            user=cls.user,
            movie=Movie.objects.create(title="Secret film"),
            watched_date=at(8),
            visibility=Visibility.DIRECT,
        )
        cls.recap = make_recap(
            user=cls.user, year=YEAR, audience=Recap.Audience.PUBLIC, today=IN_JANUARY
        )

    def test_anybody_with_the_link_reads_it_and_no_search_engine_keeps_it(self):
        response = self.client.get(self.recap.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Robots-Tag"], "noindex, noarchive")
        self.assertContains(response, "Seen 0")
        self.assertNotContains(response, "Secret film")

    def test_a_visitor_is_asked_to_join_in_the_name_of_the_member_whose_recap_it_is(self):
        response = self.client.get(self.recap.get_absolute_url())

        via = quote(via_token(self.user), safe="")
        self.assertContains(response, f'href="{reverse("register")}?via={via}"')
        self.assertEqual(username_in(unquote(via)), "omar")

    def test_a_recap_of_public_entries_leads_to_the_shelf_and_one_of_more_does_not(self):
        shelf = reverse("actor", args=["omar"]) + "?tab=watched&amp;year=2025"
        self.assertContains(self.client.get(self.recap.get_absolute_url()), shelf)
        everything = make_recap(
            user=self.user, year=YEAR, audience=Recap.Audience.EVERYTHING, today=IN_JANUARY
        )
        self.assertNotContains(self.client.get(everything.get_absolute_url()), "?tab=watched")

    def test_a_key_nobody_was_given_opens_nothing(self):
        self.assertEqual(self.client.get(reverse("recap", args=["nope-nope"])).status_code, 404)

    def test_the_link_of_a_member_kept_from_sight_opens_nothing(self):
        profile = get_or_create_profile(self.user)
        Recap.objects.filter(pk=self.recap.pk).update(card=b"png", card_drawn_at=at(12))
        for restriction in HIDDEN_RESTRICTIONS:
            with self.subTest(restriction=restriction):
                profile.restriction = restriction
                profile.save(update_fields=["restriction"])
                for url in (self.recap.get_absolute_url(), self.recap.get_card_url()):
                    self.assertEqual(self.client.get(url).status_code, 404)

    def test_only_the_member_manages_their_recap(self):
        self.client.force_login(self.other)
        page = self.client.get(reverse("recap_manage", args=[YEAR]))
        self.assertIsNone(page.context["recap"])
        self.client.post(reverse("recap_revoke", args=[YEAR]))
        self.assertTrue(Recap.objects.filter(pk=self.recap.pk).exists())

    def test_making_it_takes_a_post(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("recap_make", args=[YEAR])).status_code, 405)

    def test_the_owner_sees_the_link_to_hand_out(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("recap_manage", args=[YEAR]))
        self.assertContains(response, self.recap.key)
        self.assertContains(response, 'data-copy-link="http')
        self.assertContains(response, "data-confirm=")


# The smallest JPEG worth decoding: one white pixel.
PIXEL = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c"
    "140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27"
    "393d38323c2e333432ffc0000b080001000101011100ffc4001f0000010501010101010100000000"
    "000000000102030405060708090a0bffc400b5100002010303020403050504040000017d01020300"
    "041105122131410613516107227114328191a1082342b1c11552d1f02433627282090a161718191a"
    "25262728292a3435363738393a434445464748494a535455565758595a636465666768696a737475"
    "767778797a838485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9ba"
    "c2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9faffda"
    "0008010100003f00fbd3ffd9"
)


class CardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="quinn", password="pwd")
        for n in range(5):
            movie = Movie.objects.create(title=f"Shown {n}", tmdb_poster_path=f"/p{n}.jpg")
            Watched.objects.create(user=cls.user, movie=movie, watched_date=at(n + 1), rating=4)

    def make(self):
        with self.captureOnCommitCallbacks(execute=False):
            return make_recap(
                user=self.user, year=YEAR, audience=Recap.Audience.PUBLIC, today=IN_JANUARY
            )

    def test_the_picture_is_drawn_with_the_posters_and_served_with_the_link(self):
        recap = self.make()
        self.assertEqual(self.client.get(recap.get_card_url()).status_code, 404)
        with mock.patch("recap.card.poster", return_value=(PIXEL, "image/jpeg")) as read:
            self.assertTrue(draw_card(recap.pk, recap.made_at.isoformat()))
        self.assertEqual(read.call_count, 5)
        response = self.client.get(recap.get_card_url())
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertTrue(response.content.startswith(b"\x89PNG"))
        self.assertContains(self.client.get(recap.get_absolute_url()), "og:image")

    def test_a_picture_is_drawn_even_when_no_poster_can_be_read(self):
        recap = self.make()
        with mock.patch("recap.card.poster", return_value=None):
            self.assertTrue(draw_card(recap.pk, recap.made_at.isoformat()))

    def test_making_it_again_drops_the_picture_of_the_facts_it_replaced(self):
        recap = self.make()
        with mock.patch("recap.card.poster", return_value=(PIXEL, "image/jpeg")):
            draw_card(recap.pk, recap.made_at.isoformat())
        with self.captureOnCommitCallbacks(execute=False):
            recap = make_recap(
                user=self.user, year=YEAR, audience=Recap.Audience.EVERYTHING, today=IN_JANUARY
            )
        self.assertEqual(self.client.get(recap.get_card_url()).status_code, 404)
        self.assertNotContains(self.client.get(recap.get_absolute_url()), "og:image")

    def test_the_picture_speaks_the_language_it_is_drawn_in(self):
        recap = self.make()
        page = draw(revive(recap.facts))
        svg = card_svg(self.user, page, [], "fr")
        self.assertIn("L’année de @quinn", svg)
        self.assertIn(">de visionnage<", svg)

    def test_a_task_for_facts_since_replaced_draws_nothing(self):
        recap = self.make()
        self.assertFalse(draw_card(recap.pk, "2001-01-01T00:00:00+00:00"))
        recap.refresh_from_db()
        self.assertIsNone(recap.card_drawn_at)

    def test_making_the_recap_queues_its_picture_in_the_language_the_member_reads(self):
        self.client.force_login(self.user)
        make = reverse("recap_make", args=[YEAR])
        with (
            mock.patch("recap.services.draw_card.delay") as queued,
            mock.patch("django.utils.timezone.localdate", return_value=IN_JANUARY),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(make, {"audience": "public"}, HTTP_ACCEPT_LANGUAGE="fr")
            recap = Recap.objects.get(user=self.user)
            queued.assert_called_once_with(recap.pk, recap.made_at.isoformat(), "fr")
            wider = self.client.post(make, {"audience": "everything"}, follow=True)
        self.assertContains(wider, "Your recap is ready, at a new link.")


class PublishingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = a_member("sami")
        for n in range(5):
            movie = Movie.objects.create(title=f"Posted {n}")
            Watched.objects.create(user=cls.user, movie=movie, watched_date=at(n + 1))

    def setUp(self):
        self.client.force_login(self.user)

    def post(self, **extra):
        return self.client.post(
            reverse("recap_publish", args=[YEAR]),
            {"text": "My year", "visibility": Visibility.PUBLIC},
            **extra,
        )

    def test_a_year_nothing_could_be_watched_in_opens_nothing(self):
        self.assertEqual(self.client.get(reverse("recap_manage", args=[9999])).status_code, 404)
        made = self.client.post(reverse("recap_make", args=[1]), {"audience": "public"})
        self.assertEqual(made.status_code, 404)

    def test_a_post_reaches_no_reader_the_entries_it_counts_were_kept_from(self):
        offered = {
            Recap.Audience.PUBLIC: [Visibility.PUBLIC, Visibility.UNLISTED, Visibility.FOLLOWERS],
            Recap.Audience.FOLLOWERS: [Visibility.FOLLOWERS],
            Recap.Audience.EVERYTHING: [],
        }
        for audience, visibilities in offered.items():
            with self.subTest(audience=audience):
                recap = make_recap(user=self.user, year=YEAR, audience=audience, today=IN_JANUARY)
                self.assertEqual(recap.post_visibilities, visibilities)
                form = self.client.get(reverse("recap_manage", args=[YEAR])).context["publish"]
                if visibilities:
                    choices = [value for value, _label in form.fields["visibility"].choices]
                    self.assertEqual(choices, visibilities)
                else:
                    self.assertIsNone(form)
        self.assertContains(self.post(follow=True), "Choose who sees the post again.")
        with self.assertRaises(ValidationError):
            publish_recap(
                user=self.user, year=YEAR, text="Mine", visibility=Visibility.FOLLOWERS, link="/"
            )
        self.assertFalse(FediActivity.objects.filter(actor=self.user.fediactor).exists())

    def test_a_recap_not_made_yet_cannot_be_posted(self):
        self.assertEqual(self.post().status_code, 404)

    def test_posting_writes_a_note_that_links_the_recap_and_shows_on_the_profile(self):
        recap = make_recap(
            user=self.user, year=YEAR, audience=Recap.Audience.PUBLIC, today=IN_JANUARY
        )
        self.assertEqual(self.post().status_code, 302)
        posted = FediActivity.objects.filter(
            actor=self.user.fediactor, payload__object__content__icontains=recap.key
        )
        self.assertEqual(posted.count(), 1)
        profile = self.client.get(reverse("actor", args=["sami"]))
        self.assertContains(profile, recap.key)
