"""Making a recap of a year, and reading it by its link."""

import datetime
import io
import zipfile
from unittest import mock
from urllib.parse import quote, unquote, urlparse

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.audience import Visibility
from fedi.models import FediActivity
from fedi.utils import absolute_url
from moviebuff.year_facts import revive
from moviebuff.year_page import draw
from movies.models import Movie, Watched
from notifications.tests.harness import a_member
from recap import stories as recap_stories
from recap.card import Posters, card_svg
from recap.models import Moment, Recap, RecapPicture
from recap.services import make_recap, publish_recap, revoke_recap
from recap.stories import story_svgs
from recap.tasks import draw_card
from recap.views import DRAWN_WITHIN
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from users.invitations import username_in, via_token
from users.models import HIDDEN_RESTRICTIONS, get_or_create_profile

YEAR = 2025
IN_JANUARY = datetime.date(2026, 1, 10)


def at(month, day=1):
    return timezone.make_aware(datetime.datetime(YEAR, month, day, 20))


def drawn(recap, stories=("summary", "best")):
    """``recap`` as if its task had drawn it, without spending a render on it."""
    Recap.objects.filter(pk=recap.pk).update(card=b"card", card_drawn_at=at(12))
    RecapPicture.objects.bulk_create(
        RecapPicture(recap=recap, moment=moment, png=moment.encode()) for moment in stories
    )
    recap.refresh_from_db()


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

    def test_a_recap_is_made_from_1_december_and_again_until_31_january(self):
        for today, made in (
            (datetime.date(YEAR, 11, 30), False),
            (datetime.date(YEAR, 12, 1), True),
            (datetime.date(YEAR + 1, 1, 31), True),
            (datetime.date(YEAR + 1, 2, 1), False),
        ):
            with self.subTest(today=today):
                if made:
                    self.make(today=today)
                else:
                    self.assertRaises(ValidationError, self.make, today=today)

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

    def test_a_year_with_too_little_in_it_makes_no_recap(self):
        # A sensitive title is left out of a recap, so it does not count towards one.
        Movie.objects.filter(title="Film 0").update(sensitive_categories=["erotica"])
        with self.assertRaises(ValidationError):
            self.make()

    def test_taking_it_back_stops_the_link(self):
        recap = self.make()
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(revoke_recap(user=self.user, year=YEAR))
        # Locked before its posts are read: a post being written is withdrawn with them.
        first = next(q["sql"] for q in queries.captured_queries if q["sql"].startswith("SELECT"))
        self.assertIn("FOR UPDATE", first)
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
        # Told they can bring their own history along, the services named by their logos.
        self.assertContains(response, "Bring your history from Letterboxd")
        self.assertContains(response, "img/services/letterboxd.svg")

    def test_a_recap_of_public_entries_leads_to_the_shelf_and_one_of_more_does_not(self):
        shelf = reverse("actor", args=["omar"]) + "?tab=watched&amp;year=2025"
        self.assertContains(self.client.get(self.recap.get_absolute_url()), shelf)
        everything = make_recap(
            user=self.user, year=YEAR, audience=Recap.Audience.EVERYTHING, today=IN_JANUARY
        )
        self.assertNotContains(self.client.get(everything.get_absolute_url()), "?tab=watched")

    def test_a_recap_made_before_its_year_is_over_says_how_far_it_goes(self):
        made = timezone.make_aware(datetime.datetime(YEAR, 12, 3, 20))
        with mock.patch("django.utils.timezone.now", return_value=made):
            recap = make_recap(
                user=self.user, year=YEAR, audience=Recap.Audience.PUBLIC, today=made.date()
            )
        drawn(recap)
        shared = self.client.get(recap.get_absolute_url())
        self.assertContains(shared, "As of 3 December</p>")
        self.assertContains(
            shared, "The year 2025 of @omar on MovieBuff, as of 3 December: 5 movies"
        )
        page = draw(revive(recap.facts), recap.stops_on())
        card = card_svg(self.user, page, [], "en")
        self.assertIn(">As of 3 December<", card)
        with mock.patch("recap.card.poster", return_value=None):
            summary = dict(story_svgs(self.user, page, Posters(), "en"))["summary"]
        self.assertIn(">@omar · 2025 · As of 3 December<", summary)
        # Shared on its own, a picture still says where the server is.
        host = urlparse(absolute_url("/")).hostname
        self.assertIn(f">{host}<", card)
        self.assertIn(f">{host}<", summary)
        self.client.force_login(self.user)
        manage = self.client.get(reverse("recap_manage", args=[YEAR]))
        self.assertContains(manage, "My 2025 in movies and series, as of 3 December")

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
        cls.other = get_user_model().objects.create_user(username="rhea", password="pwd")
        for n in range(5):
            movie = Movie.objects.create(
                title=f"Shown {n}", tmdb_poster_path=f"/p{n}.jpg", genres=["Drama"]
            )
            Watched.objects.create(user=cls.user, movie=movie, watched_date=at(n + 1), rating=4)
        show = TvShow.objects.create(tmdb_id=1, title="", tmdb_poster_path="/s.jpg")
        season = TvSeason.objects.create(show=show, season_number=1)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        TvWatch.objects.create(user=cls.user, episode=episode, watched_date=at(8))
        hidden = Movie.objects.create(
            title="Hidden", tmdb_poster_path="/hidden.jpg", sensitive_categories=["erotica"]
        )
        Watched.objects.create(user=cls.user, movie=hidden, watched_date=at(7), rating=5)

    def make(self):
        with self.captureOnCommitCallbacks(execute=False):
            return make_recap(
                user=self.user, year=YEAR, audience=Recap.Audience.PUBLIC, today=IN_JANUARY
            )

    def drawn(self, recap, stories=("summary", "best")):
        drawn(recap, stories)

    def test_the_pictures_are_drawn_with_the_posters_and_the_card_served_with_the_link(self):
        recap = self.make()
        self.assertEqual(self.client.get(recap.get_card_url()).status_code, 404)
        with mock.patch("recap.card.poster", return_value=(PIXEL, "image/jpeg")) as read:
            self.assertTrue(draw_card(recap.pk, recap.made_at.isoformat()))
        asked = [call.args for call in read.call_args_list]
        self.assertEqual(len(asked), len(set(asked)))
        self.assertNotIn("/hidden.jpg", {path for path, _size in asked})
        stories = list(recap.pictures.values_list("moment", "png"))
        self.assertEqual(
            [moment for moment, _png in stories], ["summary", "movies", "best", "genres", "series"]
        )
        self.assertTrue(all(bytes(png).startswith(b"\x89PNG") for _moment, png in stories))
        response = self.client.get(recap.get_card_url())
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertTrue(response.content.startswith(b"\x89PNG"))
        shared = self.client.get(recap.get_absolute_url())
        self.assertContains(shared, "og:image")
        self.assertContains(shared, "The year 2025 of @quinn on MovieBuff: 5 movies, 1 episode.")

    def test_a_picture_is_drawn_even_when_no_poster_can_be_read(self):
        recap = self.make()
        with (
            mock.patch("recap.card.poster", return_value=None),
            mock.patch("recap.tasks.render", return_value=b"png"),
        ):
            self.assertTrue(draw_card(recap.pk, recap.made_at.isoformat()))
        # A wall with no poster on it is left out.
        self.assertEqual(
            list(recap.pictures.values_list("moment", flat=True)),
            ["summary", "best", "genres", "series"],
        )

    def test_a_story_that_cannot_be_drawn_leaves_the_others_and_the_card(self):
        recap = self.make()
        broken = {Moment.BEST: mock.Mock(side_effect=ValueError)}
        with (
            mock.patch("recap.card.poster", return_value=None),
            mock.patch("recap.tasks.render", return_value=b"png"),
            mock.patch.dict(recap_stories.DRAWN, broken),
            self.assertLogs("recap.stories", "ERROR"),
        ):
            self.assertTrue(draw_card(recap.pk, recap.made_at.isoformat()))
        recap.refresh_from_db()
        self.assertIsNotNone(recap.card_drawn_at)
        self.assertNotIn("best", recap.pictures.values_list("moment", flat=True))

    def test_making_it_again_drops_the_pictures_of_the_facts_it_replaced(self):
        recap = self.make()
        self.drawn(recap)
        with self.captureOnCommitCallbacks(execute=False):
            recap = make_recap(
                user=self.user, year=YEAR, audience=Recap.Audience.EVERYTHING, today=IN_JANUARY
            )
        self.assertEqual(self.client.get(recap.get_card_url()).status_code, 404)
        self.assertNotContains(self.client.get(recap.get_absolute_url()), "og:image")
        self.assertFalse(recap.pictures.exists())

    def test_the_picture_speaks_the_language_it_is_drawn_in(self):
        recap = self.make()
        page = draw(revive(recap.facts))
        svg = card_svg(self.user, page, [], "fr")
        self.assertIn("L’année de @quinn", svg)
        self.assertIn(">de visionnage<", svg)
        with mock.patch("recap.card.poster", return_value=None):
            stories = dict(story_svgs(self.user, page, Posters(), "fr"))
        self.assertIn(">MON ANNÉE EN FILMS ET EN SÉRIES<", stories["summary"])
        self.assertIn(">Mon top 5<", stories["best"])

    def test_the_member_downloads_the_pictures_they_tick(self):
        recap = self.make()
        self.drawn(recap)
        self.client.force_login(self.user)
        url = reverse("recap_pictures", args=[YEAR])
        one = self.client.get(url, {"moment": "best"})
        self.assertEqual(one["Content-Type"], "image/png")
        self.assertIn('filename="moviebuff-2025-2-best.png"', one["Content-Disposition"])
        self.assertEqual(one.content, b"best")
        several = self.client.get(url, {"moment": ["summary", "post"]})
        archive = zipfile.ZipFile(io.BytesIO(several.content))
        self.assertEqual(archive.namelist(), ["moviebuff-2025-1-summary.png", "moviebuff-2025.png"])
        self.assertEqual(archive.read("moviebuff-2025.png"), b"card")
        self.assertRedirects(self.client.get(url), reverse("recap_manage", args=[YEAR]))

    def test_only_the_member_sees_and_keeps_their_stories(self):
        self.drawn(self.make())
        story = reverse("recap_picture", args=[YEAR, "summary"])
        every = reverse("recap_pictures", args=[YEAR]) + "?moment=summary"
        self.assertEqual(self.client.get(story).status_code, 302)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(story).status_code, 404)
        self.assertEqual(self.client.get(every).status_code, 404)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(story).content, b"summary")

    def test_a_story_is_served_to_whoever_holds_the_link_unless_its_member_is_hidden(self):
        recap = self.make()
        self.drawn(recap)
        story = reverse("recap_story", args=[recap.key, "best"])
        response = self.client.get(story)
        self.assertEqual((response.content, response["Content-Type"]), (b"best", "image/png"))
        self.assertEqual(response["X-Robots-Tag"], "noindex, noarchive")
        # Kept by a browser, asked again each time: drawn again or taken back, it shows.
        self.assertEqual(response["Cache-Control"], "public, no-cache")
        seen = {"HTTP_IF_MODIFIED_SINCE": response["Last-Modified"]}
        self.assertEqual(self.client.get(story, **seen).status_code, 304)
        self.assertEqual(self.client.get(story.replace(recap.key, "nobodys")).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("recap_story", args=[recap.key, "movies"])).status_code, 404
        )
        profile = get_or_create_profile(self.user)
        profile.restriction = next(iter(HIDDEN_RESTRICTIONS))
        profile.save(update_fields=["restriction"])
        self.assertEqual(self.client.get(story).status_code, 404)

    def test_the_owner_ticks_each_story_to_share_or_keep(self):
        self.drawn(self.make(), stories=[moment.value for moment in Moment])
        self.client.force_login(self.user)
        page = self.client.get(reverse("recap_manage", args=[YEAR]))
        self.assertContains(page, 'name="moment" value="summary" checked', count=1)
        self.assertContains(page, 'name="moment" value="best" checked', count=1)
        self.assertContains(page, 'id="recap-share-labels"')
        # A post carries four pictures at most, the stories but the wall unless the member says.
        for moment, ticked in [
            ("summary", True),
            ("movies", False),
            ("best", True),
            ("genres", True),
            ("series", True),
            ("post", False),
        ]:
            with self.subTest(moment=moment):
                tick = f'name="pictures" value="{moment}"' + (" checked" if ticked else ">")
                self.assertContains(page, tick, count=1)

    def test_the_page_asks_for_the_pictures_again_until_drawn_or_for_a_few_minutes(self):
        recap = self.make()
        self.client.force_login(self.user)
        url = reverse("recap_manage", args=[YEAR])
        waiting = self.client.get(url)
        self.assertContains(waiting, 'hx-trigger="every 3s"')
        # The post's picker arrives with the pictures, in its place in the form.
        self.assertContains(waiting, 'hx-select-oob="#recap-post-pictures"')
        self.assertContains(waiting, '<div id="recap-post-pictures">')
        self.assertContains(waiting, 'id="recap-share-labels"')
        Recap.objects.filter(pk=recap.pk).update(made_at=timezone.now() - DRAWN_WITHIN)
        given_up = self.client.get(url)
        self.assertNotContains(given_up, "every 3s")
        self.assertContains(given_up, "Its pictures could not be drawn.")
        self.drawn(recap)
        self.assertNotContains(self.client.get(url), "every 3s")

    def test_a_task_for_facts_since_replaced_draws_nothing(self):
        recap = self.make()
        self.assertFalse(draw_card(recap.pk, "2001-01-01T00:00:00+00:00"))
        recap.refresh_from_db()
        self.assertIsNone(recap.card_drawn_at)

    def test_making_the_recap_queues_its_picture_in_the_language_the_member_reads(self):
        self.client.force_login(self.user)
        make = reverse("recap_make", args=[YEAR])
        with (
            mock.patch("recap.tasks.draw_card.delay") as queued,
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
            movie = Movie.objects.create(title=f"Posted {n}", genres=["Drama"])
            Watched.objects.create(user=cls.user, movie=movie, watched_date=at(n + 1))
        kept = Movie.objects.create(title="Kept back")
        for day, visibility in (
            (at(9), Visibility.FOLLOWERS),
            (at(10), Visibility.DIRECT),
            (at(9).replace(year=YEAR - 1), Visibility.DIRECT),
        ):
            Watched.objects.create(
                user=cls.user, movie=kept, watched_date=day, visibility=visibility
            )
        # Left out of the recap, so out of the count too.
        hidden = Movie.objects.create(title="Hidden", sensitive_categories=["erotica"])
        Watched.objects.create(
            user=cls.user, movie=hidden, watched_date=at(9), visibility=Visibility.FOLLOWERS
        )
        show = TvShow.objects.create(title="Graded alone")
        season = TvSeason.objects.create(show=show, season_number=1)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        TvWatch.objects.create(
            user=cls.user, episode=episode, watched_date=at(3), visibility=Visibility.FOLLOWERS
        )
        TvWatch.objects.create(
            user=cls.user, show=show, rating=4, watched_date=at(3), visibility=Visibility.DIRECT
        )

    def setUp(self):
        self.client.force_login(self.user)

    def post(self, data=None, **extra):
        return self.client.post(
            reverse("recap_publish", args=[YEAR]),
            {"text": "My year", "visibility": Visibility.PUBLIC, **(data or {})},
            **extra,
        )

    def test_a_year_nothing_could_be_watched_in_opens_nothing(self):
        self.assertEqual(self.client.get(reverse("recap_manage", args=[9999])).status_code, 404)
        made = self.client.post(reverse("recap_make", args=[1]), {"audience": "public"})
        self.assertEqual(made.status_code, 404)

    def test_any_recap_is_posted_to_whom_its_member_picks_told_what_it_shows(self):
        expected = {
            Recap.Audience.PUBLIC: (Visibility.PUBLIC, None),
            Recap.Audience.FOLLOWERS: (Visibility.FOLLOWERS, "will see 2 entries that aren"),
            Recap.Audience.EVERYTHING: (Visibility.FOLLOWERS, "will see 4 entries that aren"),
        }
        for audience, (preset, warning) in expected.items():
            with self.subTest(audience=audience):
                make_recap(user=self.user, year=YEAR, audience=audience, today=IN_JANUARY)
                page = self.client.get(reverse("recap_manage", args=[YEAR]))
                form = page.context["publish"]
                choices = [value for value, _label in form.fields["visibility"].choices]
                self.assertEqual(
                    choices, [Visibility.PUBLIC, Visibility.UNLISTED, Visibility.FOLLOWERS]
                )
                self.assertEqual(form.initial["visibility"], preset)
                if warning:
                    self.assertContains(page, warning)
                else:
                    self.assertNotContains(page, "Whoever reads the post")
        self.assertEqual(self.post().status_code, 302)
        self.assertEqual(
            FediActivity.objects.get(actor=self.user.fediactor).payload["object"]["to"],
            ["https://www.w3.org/ns/activitystreams#Public"],
        )
        refused = self.post({"visibility": Visibility.DIRECT}, follow=True)
        self.assertContains(refused, "Choose who sees the post again.")
        with self.assertRaises(ValidationError):
            publish_recap(
                user=self.user, year=YEAR, text="Mine", visibility=Visibility.DIRECT, link="/"
            )
        self.assertEqual(FediActivity.objects.filter(actor=self.user.fediactor).count(), 1)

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
        self.assertNotIn("attachment", posted.get().payload["object"])
        profile = self.client.get(reverse("actor", args=["sami"]))
        self.assertContains(profile, recap.key)
        self.assertContains(profile, "shared their 2025 recap")
        self.assertContains(profile, 'class="activity-recap"')

    def test_the_post_carries_the_ticked_pictures_in_reading_order_each_described(self):
        recap = make_recap(
            user=self.user, year=YEAR, audience=Recap.Audience.PUBLIC, today=IN_JANUARY
        )
        drawn(recap, ["summary", "best", "genres"])
        # Described in the language the member reads, which posts it.
        profile = get_or_create_profile(self.user)
        profile.language = "fr"
        profile.save(update_fields=["language"])
        self.assertEqual(
            self.post(data={"pictures": ["post", "genres", "summary"]}).status_code, 302
        )
        note = FediActivity.objects.get(actor=self.user.fediactor).payload["object"]
        here = absolute_url(f"/recap/{recap.key}/")
        self.assertEqual(note["recap"], {"year": YEAR, "href": here})
        pictures = note["attachment"]
        drawn_at = f"?v={int(recap.card_drawn_at.timestamp())}"
        self.assertEqual(
            [(each["type"], each["url"], each["width"]) for each in pictures],
            [
                ("Image", f"{here}stories/summary.png{drawn_at}", 1080),
                ("Image", f"{here}stories/genres.png{drawn_at}", 1080),
                ("Image", f"{here}card.png{drawn_at}", 1200),
            ],
        )
        self.assertEqual(
            [each["name"] for each in pictures],
            [
                "L’année 2025 de @sami sur MovieBuff : 5 films.",
                "Genres de 2025 : Drame 100 %.",
                "L’année 2025 de @sami sur MovieBuff : 5 films.",
            ],
        )
        for each in pictures:
            self.assertEqual(self.client.get(urlparse(each["url"]).path).status_code, 200)

    def test_a_post_standing_is_updated_and_taken_down_with_the_link(self):
        make_recap(user=self.user, year=YEAR, audience=Recap.Audience.PUBLIC, today=IN_JANUARY)
        manage = reverse("recap_manage", args=[YEAR])
        self.assertNotContains(self.client.get(manage), "Update the post")
        self.post({"visibility": Visibility.UNLISTED})
        page = self.client.get(manage)
        self.assertContains(page, "Update the post")
        self.assertContains(page, "and your post is deleted.")
        self.assertEqual(page.context["publish"].initial["visibility"], Visibility.UNLISTED)
        updated = self.post({"visibility": Visibility.UNLISTED, "text": "Again"}, follow=True)
        self.assertContains(updated, "Your post was updated.")
        posted = FediActivity.objects.get(actor=self.user.fediactor)
        self.assertEqual(posted.type, "Update")
        self.client.post(reverse("recap_revoke", args=[YEAR]))
        posted.refresh_from_db()
        self.assertEqual(posted.type, "Delete")
        self.assertIsNotNone(posted.deleted_at)

    def test_more_than_four_pictures_or_ones_not_drawn_are_refused(self):
        recap = make_recap(
            user=self.user, year=YEAR, audience=Recap.Audience.PUBLIC, today=IN_JANUARY
        )
        drawn(recap, [moment.value for moment in Moment])
        for ticked, said in [
            (["summary", "movies", "best", "genres", "series"], "Tick 4 pictures at most."),
            (["summary", "trailer"], "Select a valid choice."),
        ]:
            with self.subTest(ticked=ticked):
                self.assertContains(self.post(data={"pictures": ticked}, follow=True), said)
        RecapPicture.objects.filter(recap=recap, moment="best").delete()
        drawn_again = self.post(data={"pictures": ["best"]}, follow=True)
        self.assertContains(drawn_again, "The pictures were drawn again: tick them again.")
        self.assertFalse(FediActivity.objects.filter(actor=self.user.fediactor).exists())
