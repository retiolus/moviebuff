"""What the movie page shows about a movie, its ratings and its reviews."""

import datetime

from django.contrib.auth.models import User
from django.template.defaultfilters import floatformat
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity, FediFollowing, FediRemoteActor, FediRemoteReview
from fedi.utils_actor import ensure_activitypub_identity
from moviebuff.pagination import REVIEWS_PER_PAGE
from moviebuff.shelf_rows import CORRECTION_WINDOW
from moviebuff.templatetags.ratings import stars
from movies.models import Watched, Watchlist
from movies.selectors import member_rating, movie_history, movie_reviews
from movies.tests.factories import logged
from movies.tests.test_logging import complete_movie


class MemberRatingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()

    def rate(self, username, rating):
        user = User.objects.create_user(username, password="pass-for-tests")
        logged(user=user, movie=self.movie, watched_date=timezone.now(), rating=rating)

    def test_a_movie_nobody_rated_has_no_average(self):
        average, count = member_rating(self.movie)
        self.assertIsNone(average)
        self.assertEqual(count, 0)

    def test_unrated_logs_are_left_out_of_the_average(self):
        self.rate("a", 4.0)
        self.rate("b", 5.0)
        self.rate("c", None)
        average, count = member_rating(self.movie)
        self.assertEqual(average, 4.5)
        self.assertEqual(count, 2)


class MovieReviewsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.author = User.objects.create_user("author", password="pass-for-tests")
        cls.reader = User.objects.create_user("reader", password="pass-for-tests")

    def test_a_log_without_a_review_is_not_a_review(self):
        logged(user=self.author, movie=self.movie, watched_date=timezone.now(), rating=4.0)
        self.assertEqual(movie_reviews(self.movie, viewer=None).count(), 0)

    def test_reviews_can_exclude_one_member(self):
        logged(
            user=self.author,
            movie=self.movie,
            watched_date=timezone.now(),
            review="Blistering.",
        )
        self.assertEqual(movie_reviews(self.movie, viewer=None).count(), 1)
        self.assertEqual(
            movie_reviews(self.movie, exclude_user=self.author, viewer=None).count(), 0
        )


class MoviePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        cls.url = reverse("movie_details", args=[cls.movie.id])

    def test_a_visitor_is_invited_to_log_in_rather_than_to_log(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Log in to track this movie")
        self.assertNotContains(response, "movie-log-dialog")

    @override_settings(
        ACTIVITYPUB_DOMAIN="https://moviebuff.social",
        ALLOWED_HOSTS=["testserver", "mirror.test"],
    )
    def test_share_metadata_names_the_movie_and_uses_its_poster(self):
        response = self.client.get(self.url, HTTP_HOST="mirror.test")
        body = response.content.decode()

        self.assertContains(
            response,
            f'<link rel="canonical" href="https://moviebuff.social{self.url}">',
        )
        self.assertContains(
            response, f'<meta property="og:url" content="https://moviebuff.social{self.url}">'
        )
        self.assertContains(response, '<meta property="og:title" content="Fight Club">')
        self.assertContains(response, '<meta property="og:type" content="video.movie">')
        self.assertContains(
            response,
            '<meta property="og:image" content="https://image.tmdb.org/t/p/w500/poster.jpg">',
        )
        head = body.split("</head>", 1)[0]
        self.assertNotIn("og:description", head)
        self.assertNotIn('name="description"', head)

    def test_share_metadata_omits_a_missing_poster(self):
        self.movie.tmdb_poster_path = ""
        self.movie.save(update_fields=["tmdb_poster_path"])

        response = self.client.get(self.url)

        self.assertNotContains(response, 'property="og:image"')

    def test_a_member_gets_the_log_dialog_and_a_link_that_works_without_it(self):
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertContains(response, 'id="movie-log-dialog"')
        log_url = reverse("add_to_watched", args=[self.movie.id])
        self.assertContains(response, f'class="btn btn-primary" href="{log_url}"')
        self.assertInHTML(
            f'<a href="{log_url}" data-bs-toggle="modal" data-bs-target="#movie-log-dialog"'
            ' class="own-rating own-rating--none">'
            '<span class="visually-hidden">Your rating</span>Not rated</a>',
            response.content.decode(),
        )

    def test_the_readers_own_review_leads_the_reviews(self):
        other = User.objects.create_user("other", password="pass-for-tests")
        logged(
            user=other,
            movie=self.movie,
            watched_date=timezone.now(),
            review="Theirs.",
        )
        logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            review="Mine.",
        )
        self.client.force_login(self.user)
        body = self.client.get(self.url).content.decode()
        self.assertNotIn("movie-diary-title", body)
        reviews = body[body.index("movie-reviews-title") : body.index('id="movie-log-dialog"')]
        self.assertLess(reviews.index("Mine."), reviews.index("Theirs."))

    def test_a_viewing_the_reader_wrote_nothing_about_is_not_a_review(self):
        # The panel says the film was seen and what it was given: no wordless row in the reviews.
        logged(user=self.user, movie=self.movie, watched_date=timezone.now(), rating=4.0)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.url), "No one has reviewed this movie yet.")

    def test_the_readers_own_review_carries_what_can_be_done_with_it(self):
        entry = logged(
            user=self.user, movie=self.movie, watched_date=timezone.now(), review="Mine."
        )
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertContains(response, reverse("edit_watched", args=[entry.id]))
        self.assertContains(response, reverse("remove_watched", args=[entry.id]))

    def test_a_review_that_carries_no_address_offers_no_way_into_a_conversation(self):
        # A row from before the address was kept, or an import: no post to like, answer or boost.
        entry = logged(
            user=self.user, movie=self.movie, watched_date=timezone.now(), review="Quiet."
        )
        Watched.objects.filter(pk=entry.pk).update(ap_object_id="", activity=None)
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertNotContains(response, "0 replies")

    def test_nobody_elses_review_offers_the_controls_for_it(self):
        other = User.objects.create_user("other", password="pass-for-tests")
        entry = logged(user=other, movie=self.movie, watched_date=timezone.now(), review="Theirs.")
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertNotContains(response, reverse("edit_watched", args=[entry.id]))
        self.assertNotContains(response, reverse("remove_watched", args=[entry.id]))

    def test_another_member_s_review_offers_to_report_it(self):
        other = User.objects.create_user("other", password="pass-for-tests")
        ensure_activitypub_identity(other)
        entry = logged(user=other, movie=self.movie, watched_date=timezone.now(), review="Theirs.")
        entry.refresh_from_db()
        self.client.force_login(self.user)

        response = self.client.get(self.url)

        self.assertTrue(entry.ap_object_id)
        self.assertContains(response, f"{reverse('report_account')}?post=")

    def test_a_peer_s_review_is_kept_apart_from_the_members(self):
        # Two kinds of row read as one here and two on a series' page: a review written elsewhere is
        # answerable elsewhere.
        actor = FediRemoteActor.objects.create(
            id="https://peer.example/users/carol",
            username="carol",
            display_name="Carol",
            host="peer.example",
        )
        FediRemoteReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/1",
            remote_actor=actor,
            movie=self.movie,
            review="Theirs, elsewhere.",
            url="https://peer.example/notes/1",
        )
        logged(user=self.user, movie=self.movie, watched_date=timezone.now(), review="Mine, here.")
        body = self.client.get(self.url).content.decode()
        reviews = body[body.index("movie-reviews-title") : body.index("movie-remote-reviews-title")]
        self.assertIn("Mine, here.", reviews)
        self.assertNotIn("Theirs, elsewhere.", reviews)
        self.assertIn("Theirs, elsewhere.", body[body.index("movie-remote-reviews-title") :])

    def test_a_long_review_folds_behind_read_more_here_and_from_a_peer_spoiler_or_not(self):
        words = " ".join(f"w{number}" for number in range(200))
        actor = FediRemoteActor.objects.create(
            id="https://peer.example/users/erin", username="erin", host="peer.example"
        )
        FediRemoteReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/2",
            remote_actor=actor,
            movie=self.movie,
            review=f"Theirs {words}",
            url="https://peer.example/notes/2",
        )
        other = User.objects.create_user("other", password="pass-for-tests")
        logged(
            user=other, movie=self.movie, watched_date=timezone.now(), review=words, spoiler=True
        )
        body = self.client.get(self.url).content.decode()

        local = body[body.index("movie-reviews-title") : body.index("movie-remote-reviews-title")]
        spoiler = local[local.index('<details class="activity-spoiler') :]
        self.assertIn("long-text-fold", spoiler)
        self.assertIn("w199", spoiler)
        self.assertIn("long-text-fold", body[body.index("movie-remote-reviews-title") :])

    def test_a_film_only_peers_have_reviewed_is_not_called_unreviewed(self):
        actor = FediRemoteActor.objects.create(
            id="https://peer.example/users/dana", username="dana", host="peer.example"
        )
        FediRemoteReview.objects.create(
            audience="public",
            ap_id="https://peer.example/notes/2",
            remote_actor=actor,
            movie=self.movie,
            review="Somebody did.",
        )
        self.assertNotContains(self.client.get(self.url), "No one has reviewed this movie yet.")

    def test_every_viewing_of_the_viewer_is_listed_and_editable(self):
        first = logged(
            user=self.user, movie=self.movie, watched_date=timezone.now(), review="First."
        )
        second = logged(
            user=self.user, movie=self.movie, watched_date=timezone.now(), review="Second."
        )
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        for entry in (first, second):
            self.assertContains(response, reverse("edit_watched", args=[entry.id]))
            self.assertContains(response, reverse("remove_watched", args=[entry.id]))

    def test_a_rewatch_without_a_rating_keeps_the_one_already_given(self):
        logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now() - datetime.timedelta(days=30),
            rating=4.5,
        )
        logged(user=self.user, movie=self.movie, watched_date=timezone.now(), rating=None)
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertContains(response, "4.5")
        self.assertNotContains(response, "Not rated")


class MovieDetailsWatchedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="user", password="pass")
        ensure_activitypub_identity(cls.user, expose=True)
        cls.actor = cls.user.fediactor
        cls.movie = complete_movie(tmdb_id=1, title="Test Movie", runtime="0")

    def setUp(self):
        self.client.force_login(self.user)

    def card(self):
        body = self.client.get(reverse("movie_details", args=[self.movie.id])).content.decode()
        return body.split('id="movie-log-title"', 1)[1].split("</section>", 1)[0]

    def test_the_panel_says_the_movie_is_not_watched_yet_and_offers_today(self):
        card = self.card()
        self.assertIn("Not watched", card)
        self.assertIn(reverse("add_watched", args=[self.movie.id]), card)
        self.assertNotIn("Watched on", card)

    def test_the_panel_states_the_date_once_the_movie_is_watched(self):
        entry = logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        card = self.card()
        self.assertIn("Watched on", card)
        self.assertIn(reverse("remove_watched", args=[entry.id]), card)

    def test_several_viewings_are_counted_and_come_off_from_the_history_only(self):
        entries = [
            logged(user=self.user, movie=self.movie, watched_date=timezone.now()) for _ in range(2)
        ]
        card = self.card()
        self.assertIn("Last watched", card)
        self.assertIn("Viewings", card)
        self.assertNotIn("Remove from watched", card)
        # The history under the card still offers each one.
        for entry in entries:
            self.assertIn(reverse("remove_watched", args=[entry.id]), card)

    def test_a_runtime_tmdb_does_not_know_is_not_printed_as_zero_minutes(self):
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))
        self.assertNotContains(response, "0 mins")

    def test_the_panel_names_the_two_states_in_the_colours_the_whole_site_uses(self):
        # Green for seen and blue for on the list are shared with the activity cards' badges.
        logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        Watchlist.objects.create(user=self.user, movie=self.movie)
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))
        self.assertContains(response, "state-badge state-watched")
        self.assertContains(response, "state-badge state-watchlist")

    def test_a_review_carries_the_band_a_post_carries(self):
        # Logging publishes a note, and the row draws what a card draws under one: glyph and count,
        # with the words for screen readers.
        watched = logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            review="Nice",
        )
        watched.refresh_from_db()
        self.assertTrue(watched.ap_object_id)

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "0 replies")
        self.assertContains(response, 'class="activity-action activity-like')
        self.assertContains(response, 'class="activity-action activity-boost')
        # The day watched is the way into the post, as on a card, and a click on the row follows it;
        # the menu offers the same address.
        self.assertRegex(
            response.content.decode(),
            rf'(?s)class="review-head[^"]*">(?:(?!</p>).)*moment-link[^>]*href="{watched.ap_object_id}"',
        )
        self.assertNotContains(response, "Permalink")

    def test_an_old_published_review_is_taken_back_on_the_page_that_asks(self):
        watched = logged(
            user=self.user, movie=self.movie, watched_date=timezone.now(), review="Said."
        )
        long_ago = timezone.now() - CORRECTION_WINDOW - datetime.timedelta(minutes=1)
        Watched.objects.filter(pk=watched.pk).update(created_at=long_ago)
        FediActivity.objects.filter(pk=watched.activity_id).update(created_at=long_ago)

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, reverse("retract_watched", args=[watched.id]))
        self.assertNotContains(response, reverse("remove_watched", args=[watched.id]))


class MovieHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("keeper", password="pass-for-tests")
        cls.url = reverse("movie_details", args=[cls.movie.id])

    def _watch(self, days_ago, **kwargs):
        return logged(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now() - datetime.timedelta(days=days_ago),
            **kwargs,
        )

    def test_viewings_and_the_watchlist_are_one_history_newest_first(self):
        older = self._watch(30)
        newer = self._watch(1)
        listed = Watchlist.objects.create(user=self.user, movie=self.movie)
        # ``added_date`` is stamped on write, so a middle row is put back where it happened.
        Watchlist.objects.filter(pk=listed.pk).update(
            added_date=timezone.now() - datetime.timedelta(days=10)
        )

        rows = movie_history(self.movie, self.user)

        self.assertEqual(
            [(row["kind"], row["id"]) for row in rows],
            [("watched", newer.id), ("watchlist", listed.id), ("watched", older.id)],
        )

    def test_a_movie_nobody_touched_has_no_history(self):
        self.assertEqual(movie_history(self.movie, self.user), [])

    def test_the_history_is_the_readers_own(self):
        other = User.objects.create_user("other", password="pass-for-tests")
        logged(user=other, movie=self.movie, watched_date=timezone.now())
        self.assertEqual(movie_history(self.movie, self.user), [])

    @staticmethod
    def history(response):
        body = response.content.decode()
        start = body.index('class="log-history')
        return body[start : body.index("</ol>", start)]

    def test_the_card_offers_every_action_a_way_out(self):
        entry = self._watch(2)
        Watchlist.objects.create(user=self.user, movie=self.movie)
        self.client.force_login(self.user)

        response = self.client.get(self.url)

        self.assertContains(response, "History")
        self.assertContains(response, "2 actions")
        self.assertContains(response, reverse("remove_watched", args=[entry.id]))
        self.assertContains(response, reverse("remove_watchlist", args=[self.movie.id]))
        self.assertIn("Remove from watchlist", self.history(response))

    def test_a_long_review_is_folded_whole_not_cut(self):
        self._watch(2, review="A slow burn. " * 20 + "The ending pays it all off.")
        self.client.force_login(self.user)

        history = self.history(self.client.get(self.url))

        self.assertIn("The ending pays it all off.", history)
        self.assertIn("Read more", history)

    def test_an_action_links_to_what_it_published_and_only_then(self):
        published = self._watch(2)
        silent = self._watch(1)
        # A viewing logged before note addresses were kept; written past the model so logging again
        # mints none.
        Watched.objects.filter(pk=silent.pk).update(ap_object_id="")
        self.client.force_login(self.user)

        body = self.client.get(self.url).content.decode()

        published.refresh_from_db()
        self.assertTrue(published.ap_object_id)
        self.assertIn(f'href="{published.ap_object_id}"', body)
        self.assertEqual(body.count("Open the post"), 1)

    def test_a_visitor_gets_no_history(self):
        self._watch(1)
        self.assertNotContains(self.client.get(self.url), "History")


class StarsTests(SimpleTestCase):
    def test_no_rating_draws_no_star(self):
        self.assertEqual(stars(None)["icons"], [])

    def test_a_half_rating_draws_a_half_star(self):
        self.assertEqual(
            stars(4.5)["icons"],
            ["star-fill"] * 4 + ["star-half"],
        )

    def test_a_ten_point_scale_is_brought_back_to_five_stars(self):
        self.assertEqual(stars(8.0, out_of=10)["icons"], ["star-fill"] * 4 + ["star"])

    def test_stars_never_claim_more_than_the_rating_gives(self):
        self.assertEqual(stars(4.75)["icons"], ["star-fill"] * 4 + ["star-half"])

    def test_a_full_rating_draws_five_full_stars(self):
        self.assertEqual(stars(5.0)["icons"], ["star-fill"] * 5)

    def test_the_spoken_value_is_the_one_printed_beside_it(self):
        # The page prints the average through `floatformat` and passes the same number here: `round`
        # went to the even neighbour on a half.
        for average in (3.25, 4.25, 2.15, 3.75):
            with self.subTest(average=average):
                self.assertEqual(str(stars(average)["rating"]), floatformat(average, 1))


class TheBlockOfAccountsYouFollowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.url = reverse("movie_details", args=[cls.movie.id])

    def setUp(self):
        self.reader = self._member("alice")
        self.client.force_login(self.reader)

    def _member(self, username):
        user = User.objects.create_user(username, password="pass-for-tests")
        ensure_activitypub_identity(user, expose=True)
        return user

    def _followed(self, username):
        user = self._member(username)
        FediFollowing.objects.create(
            actor=self.reader.fediactor,
            remote_actor_id=user.fediactor.actor_id,
            state=FediFollowing.ACCEPTED,
        )
        return user

    def _body(self):
        return self.client.get(self.url).content.decode()

    def test_the_block_names_somebody_the_reader_follows(self):
        bob = self._followed("bob")
        logged(user=bob, movie=self.movie, watched_date=timezone.now(), rating=4.0)

        block = self._body().split('id="circle-title"')[1]

        self.assertIn("bob", block)

    def test_there_is_no_block_when_nobody_the_reader_follows_has_touched_it(self):
        stranger = self._member("stranger")
        logged(user=stranger, movie=self.movie, watched_date=timezone.now())

        self.assertNotIn('id="circle-title"', self._body())

    def test_a_visitor_who_is_not_signed_in_gets_no_block(self):
        bob = self._followed("bob")
        logged(user=bob, movie=self.movie, watched_date=timezone.now())
        self.client.logout()

        self.assertNotIn('id="circle-title"', self._body())

    def test_a_followed_members_review_leads_the_others(self):
        stranger = self._member("stranger")
        logged(
            user=stranger, movie=self.movie, watched_date=timezone.now(), review="By a stranger."
        )
        bob = self._followed("bob")
        logged(
            user=bob, movie=self.movie, watched_date=timezone.now(), review="By somebody I follow."
        )

        body = self._body()

        self.assertLess(body.index("By somebody I follow."), body.index("By a stranger."))

    def test_a_followed_peers_review_leads_the_other_servers(self):
        def peer(username, review):
            actor = FediRemoteActor.objects.create(
                id=f"https://peer.example/users/{username}",
                username=username,
                host="peer.example",
            )
            FediRemoteReview.objects.create(
                audience="public",
                ap_id=f"https://peer.example/notes/{username}",
                remote_actor=actor,
                movie=self.movie,
                review=review,
                url=f"https://peer.example/notes/{username}",
            )
            return actor

        peer("carol", "By a stranger elsewhere.")
        followed = peer("dana", "By somebody I follow elsewhere.")
        FediFollowing.objects.create(
            actor=self.reader.fediactor,
            remote_actor_id=followed.id,
            state=FediFollowing.ACCEPTED,
        )

        body = self._body()

        self.assertLess(
            body.index("By somebody I follow elsewhere."),
            body.index("By a stranger elsewhere."),
        )

    def test_the_reader_is_told_why_a_review_leads(self):
        bob = self._followed("bob")
        logged(user=bob, movie=self.movie, watched_date=timezone.now(), review="Mine, followed.")

        self.assertIn("You follow them", self._body())

    def test_one_grader_among_them_is_not_an_average(self):
        bob = self._followed("bob")
        logged(user=bob, movie=self.movie, watched_date=timezone.now(), rating=4.0)

        block = self._body().split('id="circle-title"')[1]

        self.assertNotIn("circle-average", block)

    def test_two_graders_among_them_are(self):
        for name, rating in (("bob", 4.0), ("dana", 3.0)):
            member = self._followed(name)
            logged(user=member, movie=self.movie, watched_date=timezone.now(), rating=rating)

        block = self._body().split('id="circle-title"')[1]

        self.assertIn("circle-average", block)
        self.assertIn("3.5", block)

    def test_past_three_the_rest_wait_behind_and_n_more(self):
        for name in ("bob", "dana", "erin", "finn", "gale"):
            member = self._followed(name)
            logged(user=member, movie=self.movie, watched_date=timezone.now())

        body = self._body()
        card = body.split('id="circle-title"')[1]
        shown, waiting = card.split('class="circle-more"')

        self.assertEqual(shown.count('class="circle-row"'), 3)
        self.assertEqual(waiting.split("</details>")[0].count('class="circle-row"'), 2)
        self.assertIn("and 2 more", waiting)
        self.assertIn("5 accounts you follow", body)


class ReviewsArriveAScreenfulAtATimeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.url = reverse("movie_details", args=[cls.movie.id])
        cls.rest = reverse("movie_reviews", args=[cls.movie.id])

    def _reviews(self, count):
        for n in range(count):
            user = User.objects.create_user(f"member{n}", password="pass-for-tests")
            logged(
                user=user,
                movie=self.movie,
                watched_date=timezone.now() - datetime.timedelta(days=n),
                review=f"Review number {n}.",
            )

    def test_the_film_page_shows_one_screenful_and_the_way_to_the_rest(self):
        self._reviews(REVIEWS_PER_PAGE + 5)

        body = self.client.get(self.url).content.decode()

        self.assertEqual(body.count("Review number "), REVIEWS_PER_PAGE)
        self.assertIn(f"{self.rest}?page=2", body)

    def test_a_short_list_offers_nothing_to_continue(self):
        self._reviews(3)

        self.assertNotIn(self.rest, self.client.get(self.url).content.decode())

    def test_the_rest_is_a_page_somebody_without_script_can_open(self):
        self._reviews(REVIEWS_PER_PAGE + 5)

        response = self.client.get(self.rest, {"page": 2})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<html")
        self.assertContains(response, "Reviews of Fight Club")
        self.assertContains(response, "Review number 12.")

    def test_the_same_address_answers_a_scroll_with_the_rows_alone(self):
        self._reviews(REVIEWS_PER_PAGE + 5)

        body = self.client.get(
            self.rest, {"page": 2}, headers={"hx-request": "true"}
        ).content.decode()

        self.assertNotIn("<html", body)
        self.assertIn("Review number 12.", body)

    def test_what_other_servers_said_is_continued_at_its_own_address(self):
        actor = FediRemoteActor.objects.create(
            id="https://peer.example/users/carol", username="carol", host="peer.example"
        )
        for n in range(REVIEWS_PER_PAGE + 2):
            FediRemoteReview.objects.create(
                audience="public",
                ap_id=f"https://peer.example/notes/{n}",
                remote_actor=actor,
                movie=self.movie,
                review=f"Elsewhere number {n}.",
                url=f"https://peer.example/notes/{n}",
            )

        body = self.client.get(self.url).content.decode()

        self.assertEqual(body.count("Elsewhere number "), REVIEWS_PER_PAGE)
        self.assertIn(
            f"{reverse('movie_remote_reviews', args=[self.movie.id])}?page=2",
            body,
        )
