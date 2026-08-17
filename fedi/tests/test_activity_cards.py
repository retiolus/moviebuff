"""A card is built from what the note carries as fields, not from its sentence."""

from datetime import date
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.cards import (
    NOTE,
    build_card,
    card_state,
    local_author,
    note_action,
    note_movie,
    note_watched_date,
    remote_author,
)
from fedi.services.movies import ACTION_FIELD, WATCHED, WATCHLIST
from movies.models import Movie, Watched, Watchlist


class NoteActionTests(TestCase):
    def test_the_declared_action_is_taken_at_its_word(self):
        obj = {ACTION_FIELD: "watchlist", "content": "Watched something"}
        self.assertEqual(note_action(obj), WATCHLIST)

    def test_an_action_we_do_not_know_is_ignored(self):
        obj = {ACTION_FIELD: "borrowed", "content": "Watched something"}
        self.assertEqual(note_action(obj), WATCHED)

    def test_an_older_note_is_read_from_its_sentence(self):
        self.assertEqual(
            note_action({"content": "Watched <a>X</a> on 2020-01-01."}), WATCHED
        )
        self.assertEqual(
            note_action({"content": "Added <a>X</a> to watchlist"}), WATCHLIST
        )

    def test_a_review_does_not_get_to_reclassify_the_note(self):
        # The words below are the reader's, not ours; only the line we wrote counts.
        obj = {
            "content": "Watched <a>X</a> on 2020-01-01.<br>"
            "<p>Straight off my watchlist, at last.</p>"
        }
        self.assertEqual(note_action(obj), WATCHED)

    def test_a_note_about_nothing_we_understand_stays_a_note(self):
        self.assertEqual(note_action({"content": "hello from bob"}), NOTE)


class WatchedDateTests(TestCase):
    def test_start_time_is_the_day_of_the_viewing(self):
        obj = {
            "startTime": "2019-05-04T00:00:00+00:00",
            "content": "Watched X on 2001-01-01.",
        }
        self.assertEqual(note_watched_date(obj), date(2019, 5, 4))

    def test_an_older_note_still_yields_its_day(self):
        # Nothing federated before the field above carries it, and a note is only
        # rewritten when its grade or its text changes.
        obj = {"content": 'Watched <a href="/x">X (2020)</a> on 2019-05-04.'}
        self.assertEqual(note_watched_date(obj), date(2019, 5, 4))

    def test_a_date_inside_a_review_is_not_the_viewing(self):
        obj = {"content": "Watched <a>X</a>.<br><p>Better than on 1999-12-31.</p>"}
        self.assertIsNone(note_watched_date(obj))


class CardStateTests(TestCase):
    def test_a_viewing_is_a_viewing_whether_or_not_it_carries_a_grade(self):
        # The stars beside the badge say the grade; a second label saying it
        # would be the duplication the card was rebuilt to be rid of.
        self.assertEqual(card_state(WATCHED), WATCHED)

    def test_a_watchlist_entry_says_so(self):
        self.assertEqual(card_state(WATCHLIST), WATCHLIST)

    def test_a_note_claims_nothing_about_the_movie(self):
        self.assertEqual(card_state(NOTE), "")


class NoteMovieTests(TestCase):
    def test_the_tag_names_the_movie(self):
        obj = {
            "tag": [
                {"type": "Mention", "name": "@bob", "href": "https://remote/bob"},
                {
                    "type": "Movie",
                    "name": "Ponyo (2008)",
                    "href": "https://remote/movies/details/3/",
                },
            ]
        }
        self.assertEqual(
            note_movie(obj), ("Ponyo (2008)", "https://remote/movies/details/3/")
        )

    def test_a_note_without_a_tag_names_nothing(self):
        self.assertEqual(note_movie({"content": "hi"}), ("", ""))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class BuildCardTests(TestCase):
    def setUp(self):
        self.movie = Movie.objects.create(
            tmdb_id=1,
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )

    def test_a_viewing_is_read_from_its_fields_and_not_from_its_sentence(self):
        obj = {
            "id": "https://remote/note/1",
            ACTION_FIELD: WATCHED,
            "content": "Watched <a>The Movie (2020)</a> on 2019-05-04.<br>"
            "Rated 4.0/5 ⭐️⭐️⭐️⭐️<br><p>Great!</p><br>#Movie #Watched #Rated",
            "rating": 4.0,
            "review": "Great!",
            "startTime": "2019-05-04",
        }
        card = build_card(obj, movie=self.movie, created=timezone.now())
        self.assertEqual(card["action"], WATCHED)
        self.assertEqual(card["headline"], "The Movie (2020)")
        self.assertEqual(card["href"], f"/movies/details/{self.movie.id}/")
        self.assertEqual(card["rating"], 4.0)
        self.assertEqual(card["review"], "Great!")
        self.assertEqual(card["watched_date"], date(2019, 5, 4))
        self.assertEqual(card["state"], WATCHED)
        # The sentence is for servers that cannot read the fields above.
        self.assertEqual(card["content_html"], "")

    def test_a_note_we_cannot_classify_keeps_its_sentence(self):
        card = build_card({"id": "https://remote/note/2", "content": "hello from bob"})
        self.assertEqual(card["action"], NOTE)
        self.assertIn("hello from bob", card["content_html"])

    def test_a_classified_note_with_empty_fields_falls_back_to_its_sentence(self):
        # Otherwise the card would be blank: better the sentence than nothing.
        card = build_card({"id": "https://remote/note/3", "content": "I watched this"})
        self.assertEqual(card["action"], WATCHED)
        self.assertIn("I watched this", card["content_html"])

    def test_a_movie_we_do_not_hold_is_still_named_and_pointed_at(self):
        obj = {
            "id": "https://remote/note/4",
            ACTION_FIELD: WATCHLIST,
            "content": "Added <a>Ponyo</a> to watchlist",
            "tag": [
                {
                    "type": "Movie",
                    "name": "Ponyo (2008)",
                    "href": "https://remote/movies/details/3/",
                }
            ],
        }
        card = build_card(obj)
        self.assertEqual(card["headline"], "Ponyo (2008)")
        self.assertEqual(card["href"], "https://remote/movies/details/3/")
        self.assertEqual(card["content_html"], "")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AuthorTests(TestCase):
    def test_one_of_ours_is_named_without_a_host(self):
        author = local_author("alice", avatar="https://img.example/a.png")
        self.assertEqual(author["handle"], "@alice")
        self.assertEqual(author["name"], "alice")
        self.assertEqual(author["url"], "/users/alice")
        self.assertEqual(author["avatar"], "https://img.example/a.png")
        self.assertTrue(author["is_local"])

    def test_a_peer_carries_the_host_that_tells_two_of_them_apart(self):
        author = remote_author(
            "https://peer.example/users/bob", "bob", display_name="Bob"
        )
        self.assertEqual(author["handle"], "@bob@peer.example")
        self.assertEqual(author["name"], "Bob")
        self.assertEqual(author["url"], "/remote/peer.example/bob")
        self.assertFalse(author["is_local"])

    def test_an_account_that_names_itself_nothing_falls_back_to_its_handle(self):
        self.assertEqual(
            remote_author("https://peer.example/users/bob", "bob")["name"], "bob"
        )

    def test_nobody_is_nobody(self):
        self.assertEqual(remote_author("https://peer.example/users/bob", ""), {})
        self.assertEqual(local_author(""), {})


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RenderedCardTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.movie = Movie.objects.create(
            tmdb_id=1,
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )

    def test_the_timeline_says_each_thing_once(self):
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        watched.rating = 4.0
        watched.review = "Great!"
        watched.save()
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        body = response.content.decode()
        self.assertEqual(body.count("Great!"), 1)
        self.assertNotIn("Rated 4.0/5", body)
        self.assertNotIn("#Movie", body)
        self.assertNotIn("⭐️", body)
        # A `{# … #}` comment ends at the newline; spanning one prints it.
        self.assertNotIn("{#", body)
        self.assertNotIn("{%", body)

    def test_a_viewing_wears_the_colour_the_whole_site_gives_that_state(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        self.assertContains(response, "state-badge state-watched")
        # The grade has its own colour already, on the stars.
        self.assertNotContains(response, "state-rated")

    def test_a_watchlist_entry_wears_the_other_one(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        self.assertContains(response, "state-badge state-watchlist")

    def test_a_card_names_who_posted_it(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        self.assertContains(response, 'class="activity-name"')
        self.assertContains(response, "@alice")
        # Nothing to show for an account with no picture, so a shape stands in
        # rather than a broken image.
        self.assertContains(response, "activity-avatar-blank")

    def test_the_menu_offers_a_post_of_ours_no_second_place_to_read_it(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        self.assertContains(response, "activity-menu")
        self.assertContains(response, "Copy link")
        # We are the source; the entry above already opens it.
        self.assertNotContains(response, "Open the original post")

    def test_only_the_account_that_posted_it_is_offered_the_delete(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        page = f"/users/{self.user.username}?tab=activity"
        self.assertNotContains(self.client.get(page), "Delete")
        self.client.login(username="alice", password="pwd")
        self.assertContains(self.client.get(page), "Delete")

    def test_a_card_says_what_was_done_and_not_only_where_it_landed(self):
        # The badge says "watched"; only the sentence says watched what, and a
        # feed of series read the same on every card without it.
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        self.assertContains(response, "watched a movie")

    def test_a_card_states_the_facts_the_title_alone_does_not(self):
        self.movie.runtime = "166"
        self.movie.genres = ["Science Fiction"]
        self.movie.save()
        Watchlist.objects.create(user=self.user, movie=self.movie)
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        self.assertContains(response, "activity-chip")
        self.assertContains(response, "2h 46m")
        self.assertContains(response, "Science Fiction")

    def test_the_year_is_set_beside_the_name_and_not_inside_it(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        self.assertContains(response, 'class="activity-year">2020<')

    def test_the_menu_sits_with_everything_else_that_may_be_done(self):
        # It used to be pinned at the top, which put the least used control on
        # the card where the eye lands first.
        Watchlist.objects.create(user=self.user, movie=self.movie)
        body = self.client.get(
            f"/users/{self.user.username}?tab=activity"
        ).content.decode()
        self.assertLess(body.index('class="activity-bar"'), body.index("activity-menu"))

    def test_a_card_says_when_in_the_room_the_line_has(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        response = self.client.get(f"/users/{self.user.username}?tab=activity")
        body = response.content.decode()
        # Written out in full it was as wide as the sentence it ends, and on a
        # phone that sentence broke into five lines to make room for it.
        self.assertIn('class="activity-when"', body)
        self.assertIn(">now<", body)
        # Nothing is lost by shortening it: the whole moment is a hover away.
        self.assertIn("title=", body)
        # The instant is carried in a form the browser can move into whatever
        # timezone the reader is actually in, and redraw as the page sits open.
        self.assertIn("data-local-time", body)

    def test_the_post_s_own_page_prints_the_moment_in_full(self):
        # The page somebody opens when the moment is what they came for.
        Watchlist.objects.create(user=self.user, movie=self.movie)
        note_id = self.user.fediactor.activities.first().payload["object"]["id"]
        response = self.client.get(urlparse(note_id).path)
        self.assertContains(response, "activity-posted")
        self.assertContains(response, 'data-local-time="full"')
