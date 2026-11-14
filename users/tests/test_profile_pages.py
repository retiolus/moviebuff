import uuid
from datetime import date
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.http import Http404
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediFollower,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
)
from fedi.services.webfinger import ServerUnreachable
from fedi.tests.fakes import actor_response, resolving_publicly
from moviebuff.throttle import log_in_first
from movies.models import Movie, Watched, Watchlist


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DefaultFediSettingsTests(TestCase):
    def test_profile_defaults_enabled(self):
        User = get_user_model()
        user = User.objects.create_user(username="default", password="pwd", email="d@example.com")
        profile = user.userprofile
        self.assertTrue(profile.fedi_enabled)
        self.assertTrue(profile.fedi_discoverable)
        self.assertTrue(profile.fedi_watchlist)
        self.assertTrue(profile.fedi_watched)
        self.assertTrue(profile.fedi_rating_review)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ProfileToggleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd", email="a@example.com")

    def test_update_fediverse_settings(self):
        self.client.force_login(self.user)
        url = reverse("settings")
        response = self.client.post(
            url,
            {
                "fedi_enabled": "on",
                "fedi_discoverable": "on",
                "fedi_watchlist": "on",
                "fedi_watched": "on",
                "fedi_rating_review": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        profile = self.user.userprofile
        profile.refresh_from_db()
        self.assertTrue(profile.fedi_enabled)
        self.assertTrue(profile.fedi_discoverable)
        self.assertTrue(profile.fedi_watchlist)
        self.assertTrue(profile.fedi_watched)
        self.assertTrue(profile.fedi_rating_review)

    def test_toggle_counting_specials_in_progress(self):
        self.client.force_login(self.user)
        url = reverse("settings")
        self.client.post(
            url,
            {"tab": "account", "gravatar_slug": "", "progress_includes_specials": "on"},
        )
        profile = self.user.userprofile
        profile.refresh_from_db()
        self.assertTrue(profile.progress_includes_specials)
        # Submitting the account form without the switch turns it back off.
        self.client.post(url, {"tab": "account", "gravatar_slug": ""})
        profile.refresh_from_db()
        self.assertFalse(profile.progress_includes_specials)

    def test_spoilers_are_hidden_until_a_member_says_otherwise(self):
        self.assertTrue(self.user.userprofile.hides_spoilers)

    def test_turning_the_spoiler_switch_off_and_on(self):
        self.client.force_login(self.user)
        url = reverse("settings")
        shown = {"tab": "account", "gravatar_slug": "", "hides_spoilers_shown": "1"}
        profile = self.user.userprofile

        self.client.post(url, shown)
        profile.refresh_from_db()
        self.assertFalse(profile.hides_spoilers)

        self.client.post(url, {**shown, "hides_spoilers": "on"})
        profile.refresh_from_db()
        self.assertTrue(profile.hides_spoilers)

    def test_a_form_without_the_spoiler_switch_leaves_it_on(self):
        self.client.force_login(self.user)

        self.client.post(reverse("settings"), {"tab": "account", "gravatar_slug": ""})

        profile = self.user.userprofile
        profile.refresh_from_db()
        self.assertTrue(profile.hides_spoilers)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FeedOwnPostsSwitchTests(TestCase):
    """The switch the feed carries: what it writes, and where it comes back to."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="switcher", password="pwd", email="s@example.com"
        )

    def setUp(self):
        self.client.force_login(self.user)

    def switch(self, **fields):
        return self.client.post(reverse("set_feed_own_posts"), fields)

    def test_the_choice_is_kept_on_the_account(self):
        self.switch(show_own="1", next=reverse("subscribed_timeline"))
        profile = self.user.userprofile
        profile.refresh_from_db()
        self.assertTrue(profile.feed_shows_own_posts)

        self.switch(show_own="0", next=reverse("subscribed_timeline"))
        profile.refresh_from_db()
        self.assertFalse(profile.feed_shows_own_posts)

    def test_it_comes_back_to_the_feed_as_it_was_being_read(self):
        response = self.switch(show_own="1", next="/subscribed?page=2")
        self.assertEqual(response["Location"], "/subscribed?page=2")

    def test_next_may_not_leave_this_site(self):
        response = self.switch(show_own="1", next="https://evil.example/")
        self.assertEqual(response["Location"], reverse("subscribed_timeline"))

    def test_a_visitor_cannot_write_to_an_account(self):
        self.client.logout()

        response = self.switch(show_own="1")

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class UserProfileTabsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="bob", password="pwd", email="b@example.com")
        cls.watchlist_movie = Movie.objects.create(
            title="Watchlist Movie",
            overview="desc",
            release_date=date(2020, 1, 1),
            tmdb_poster_path="/poster1.jpg",
        )
        cls.watched_movie = Movie.objects.create(
            title="Watched Movie",
            overview="desc",
            release_date=date(2020, 1, 2),
            tmdb_poster_path="/poster2.jpg",
        )
        Watchlist.objects.create(user=cls.user, movie=cls.watchlist_movie)
        Watched.objects.create(user=cls.user, movie=cls.watched_movie, watched_date=timezone.now())

    def test_watchlist_tab(self):
        url = reverse("user_profile_legacy", args=[self.user.username])
        resp = self.client.get(url + "?tab=watchlist")
        self.assertContains(resp, "Watchlist Movie")
        self.assertNotContains(resp, "Watched Movie")

    def test_a_page_opens_on_what_its_owner_has_been_doing(self):
        url = reverse("user_profile_legacy", args=[self.user.username])
        resp = self.client.get(url)
        self.assertEqual(resp.context["active_tab"], "activity")

    def test_a_tab_nobody_offers_falls_back_to_the_first_one(self):
        url = reverse("user_profile_legacy", args=[self.user.username])
        resp = self.client.get(url + "?tab=bogus")
        self.assertEqual(resp.context["active_tab"], "activity")

    def test_the_lists_tab_opens_for_anyone(self):
        # Each list says who may read it, so the tab itself is nobody's secret;
        # what it holds for a visitor is tested with the lists.
        url = reverse("user_profile_legacy", args=[self.user.username])
        self.assertEqual(self.client.get(url + "?tab=lists").context["active_tab"], "lists")

    def test_watched_tab(self):
        url = reverse("user_profile_legacy", args=[self.user.username])
        resp = self.client.get(url + "?tab=watched")
        self.assertContains(resp, "Watched Movie")
        self.assertNotContains(resp, "Watchlist Movie")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ProfileFollowLinksTests(TestCase):
    """A profile must say how many accounts it deals with, and lead to them."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="bob", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.url = reverse("user_profile_legacy", args=["bob"])

    def test_the_profile_counts_both_sides_and_links_to_them(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/carol",
            state=FediFollowing.ACCEPTED,
        )
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/dave",
            inbox="https://remote.example/users/dave/inbox",
            state=FediFollower.ACCEPTED,
        )
        resp = self.client.get(self.url)
        self.assertContains(resp, reverse("following", args=["bob"]))
        self.assertContains(resp, reverse("followers", args=["bob"]))
        self.assertContains(resp, "<strong>1</strong> following")
        self.assertContains(resp, "<strong>1</strong> follower")

    def test_a_pending_request_is_counted_for_its_author_only(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/carol",
            state=FediFollowing.PENDING,
        )
        self.assertContains(self.client.get(self.url), "<strong>0</strong> following")
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.url), "<strong>1</strong> following")

    def test_the_account_menu_leads_to_the_list(self):
        self.client.force_login(self.user)
        resp = self.client.get(self.url)
        self.assertContains(resp, reverse("following", args=["bob"]))


class HomeTests(TestCase):
    """The landing page is for guests, and a member lands on the feed."""

    def test_a_guest_gets_the_landing_page(self):
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "users/home.html")

    def test_the_landing_page_makes_no_development_claim_by_default(self):
        self.assertNotContains(self.client.get(reverse("home")), "development only")

    @override_settings(DEV_SERVER_NOTICE=True)
    def test_a_development_server_warns_its_guests(self):
        self.assertContains(self.client.get(reverse("home")), "development only")

    def test_a_signed_in_member_goes_to_the_feed(self):
        # "/" is the start_url of the installed app, so this is also what
        # decides which page opens when the app is launched from a home screen.
        User = get_user_model()
        self.client.force_login(User.objects.create_user(username="bob", password="pwd"))
        self.assertRedirects(self.client.get(reverse("home")), reverse("subscribed_timeline"))

    def test_the_page_the_bar_leads_to_is_not_the_one_the_brand_leads_to(self):
        # The brand and one of two entries used to land on the same page, which
        # is what made a menu holding two of them worth nobody's tap.
        User = get_user_model()
        self.client.force_login(User.objects.create_user(username="bob", password="pwd"))
        landed_on = self.client.get(reverse("home"), follow=True).redirect_chain[-1][0]
        self.assertNotEqual(landed_on, reverse("actor", args=["bob"]))

    def test_signing_in_lands_where_opening_the_app_lands(self):
        # Two ways in, one idea of where a member starts.
        User = get_user_model()
        User.objects.create_user(username="bob", password="hunter2hunter2")
        signed_in = self.client.post(
            reverse("login"), {"username": "bob", "password": "hunter2hunter2"}
        )
        self.assertRedirects(signed_in, settings.LOGIN_REDIRECT_URL)
        self.assertEqual(settings.LOGIN_REDIRECT_URL, reverse("subscribed_timeline"))

    def test_the_address_that_stands_for_your_own_page_still_leads_to_it(self):
        # Nothing opens on it any more, but the launcher shortcut and the way
        # back from a page that is not there still cannot spell out a username.
        User = get_user_model()
        self.client.force_login(User.objects.create_user(username="bob", password="pwd"))
        self.assertRedirects(self.client.get(reverse("my_movies")), reverse("actor", args=["bob"]))

    def test_the_address_the_dashboard_had_still_leads_somewhere(self):
        User = get_user_model()
        self.client.force_login(User.objects.create_user(username="bob", password="pwd"))
        self.assertRedirects(
            self.client.get(reverse("dashboard")),
            reverse("my_movies"),
            target_status_code=302,
        )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ProfileSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="carol", password="pwd", email="c@example.com")

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))

    def test_search_profiles_returns_profile_link(self):
        url = reverse("search")
        resp = self.client.get(url, {"q": f"@{self.user.username}"})
        self.assertContains(resp, reverse("user_profile_legacy", args=[self.user.username]))
        self.assertNotContains(resp, 'target="_blank"')

    def test_search_remote_profile_links_to_proxy(self):
        remote = FediRemoteActor.objects.create(
            id="https://remote/actors/alice", username="alice", host="remote"
        )
        FediFollower.objects.create(
            actor=self.user.fediactor,
            remote_actor_id=remote.id,
            inbox="https://remote/inbox",
        )
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://remote/act/1",
            "type": "Create",
            "actor": remote.id,
            "object": {"id": "https://remote/note/1", "type": "Note", "content": "hi"},
        }
        FediRemoteActivity.objects.create(
            remote_actor=remote, ap_id=payload["id"], type="Create", payload=payload
        )
        url = reverse("search")
        resp = self.client.get(url, {"q": "@alice@remote"})
        self.assertContains(resp, reverse("remote_profile", args=["remote", "alice"]))
        self.assertNotContains(resp, 'target="_blank"')

    @patch("users.views.discover_actor")
    def test_a_server_that_did_not_answer_is_not_an_account_that_is_not_there(self, mock_discover):
        """Nobody was asked, so nobody can be said to be missing."""
        mock_discover.side_effect = ServerUnreachable
        resp = self.client.get(reverse("search"), {"q": "@erin@remote.example"})
        self.assertContains(resp, "No answer from remote.example")
        self.assertNotContains(resp, "Nobody found")

    @patch("users.views.discover_actor")
    def test_a_server_saying_it_has_nobody_is_reported_as_nobody(self, mock_discover):
        mock_discover.side_effect = Http404
        resp = self.client.get(reverse("search"), {"q": "@erin@remote.example"})
        self.assertContains(resp, "Nobody found")
        self.assertNotContains(resp, "No answer from")

    @patch("users.views.discover_actor")
    def test_a_full_handle_is_asked_for_even_beside_a_namesake(self, mock_discover):
        # Knowing alicette over there says nothing about whether alice is there.
        FediRemoteActor.objects.create(
            id="https://remote.example/actors/alicette", username="alicette", host="remote.example"
        )
        FediFollowing.objects.create(
            actor=self.user.fediactor,
            remote_actor_id="https://remote.example/actors/alicette",
            state=FediFollowing.ACCEPTED,
        )
        actor_id = "https://remote.example/actors/alice"
        mock_discover.return_value = (actor_id, {"id": actor_id}, "Alice", "")

        resp = self.client.get(reverse("search"), {"q": "@alice@remote.example"})

        handles = [found["handle"] for found in resp.context["results"]]
        self.assertEqual(handles, ["@alice@remote.example", "@alicette@remote.example"])
        mock_discover.assert_called_once_with("alice", "remote.example")

    @patch("users.views.discover_actor")
    def test_an_account_already_known_is_not_asked_for_again(self, mock_discover):
        FediRemoteActor.objects.create(
            id="https://remote.example/actors/alice", username="alice", host="remote.example"
        )

        resp = self.client.get(reverse("search"), {"q": "@Alice@remote.example"})

        self.assertEqual(
            [found["handle"] for found in resp.context["results"]], ["@alice@remote.example"]
        )
        mock_discover.assert_not_called()

    def test_a_member_is_listed_with_the_follows_their_page_counts(self):
        FediFollower.objects.create(
            actor=self.user.fediactor,
            remote_actor_id="https://remote.example/actors/alice",
            inbox="https://remote.example/inbox",
            state=FediFollower.ACCEPTED,
        )
        FediFollower.objects.create(
            actor=self.user.fediactor,
            remote_actor_id="https://remote.example/actors/bob",
            inbox="https://remote.example/inbox",
            state=FediFollower.PENDING,
        )

        for n in (1, 2):
            FediFollowing.objects.create(
                actor=self.user.fediactor,
                remote_actor_id=f"https://remote.example/actors/f{n}",
                state=FediFollowing.ACCEPTED,
            )

        resp = self.client.get(reverse("search"), {"q": "@carol"})

        self.assertContains(resp, "1 follower ·")
        self.assertContains(resp, "2 following")

    def test_listing_members_costs_the_same_however_many_there_are(self):
        User = get_user_model()

        def queries_for_carols():
            with CaptureQueriesContext(connection) as captured:
                self.client.get(reverse("search"), {"q": "@carol"})
            return len(captured)

        queries_for_carols()  # what the first request alone reads and keeps a while
        one = queries_for_carols()
        for n in range(5):
            User.objects.create_user(username=f"carol{n}", password="pwd")
        self.assertEqual(queries_for_carols(), one)

    @patch("users.views.discover_actor")
    def test_search_webfinger_discovery(self, mock_discover):
        actor_id = "https://remote.example/actors/erin"
        mock_discover.return_value = (
            actor_id,
            {"id": actor_id},
            "Erin",
            "https://remote.example/erin.jpg",
        )
        url = reverse("search")
        resp = self.client.get(url, {"q": "@erin@remote.example"})
        self.assertContains(resp, reverse("remote_profile", args=["remote.example", "erin"]))
        self.assertNotContains(resp, 'target="_blank"')
        self.assertTrue(FediRemoteActor.objects.filter(id=actor_id).exists())

    @patch("fedi.utils.dialling.get")
    @patch("requests.get")
    def test_search_fetches_unknown_remote_profile(self, mock_get, mock_dial):
        jrd = {
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://remote.example/actors/alice",
                }
            ]
        }
        actor = {
            "id": "https://remote.example/actors/alice",
            "type": "Person",
            "preferredUsername": "alice",
            "name": "Alice",
            "icon": {"url": "https://remote.example/alice.jpg"},
        }
        jrd_resp = actor_response(jrd)
        actor_resp = actor_response(actor)

        def side_effect(url, *args, **kwargs):
            # Matched on the path, because the question a WebFinger asks now
            # travels in the address itself rather than beside it: the request
            # is built once, checked, and dialled at what was checked.
            if url.startswith("https://remote.example/.well-known/webfinger"):
                return jrd_resp
            if url == actor["id"]:
                return actor_resp
            raise AssertionError(f"unexpected url {url}")

        mock_get.side_effect = side_effect
        # WebFinger is asked by name, the actor at the address that was checked
        # for it — two doors out of this server, and the answer is the same.
        mock_dial.side_effect = side_effect
        url = reverse("search")
        with resolving_publicly():
            resp = self.client.get(url, {"q": "@alice@remote.example"})
        self.assertContains(resp, reverse("remote_profile", args=["remote.example", "alice"]))
        self.assertTrue(
            FediRemoteActor.objects.filter(id="https://remote.example/actors/alice").exists()
        )

    @patch("requests.get")
    def test_search_profiles_jrd_without_self_link(self, mock_get):
        jrd_resp = Mock()
        jrd_resp.status_code = 200
        jrd_resp.json.return_value = {"links": []}
        mock_get.return_value = jrd_resp
        url = reverse("search")
        resp = self.client.get(url, {"q": "@alice@remote.example"})
        self.assertEqual(resp.context["results"], [])
        self.assertFalse(FediRemoteActor.objects.exists())

    def test_search_does_not_duplicate_local_follow(self):
        User = get_user_model()
        target = User.objects.create_user(username="dave", password="pwd")
        from fedi.actors.services import create_following

        create_following(self.user.fediactor, target.fediactor.actor_id)
        url = reverse("search")
        resp = self.client.get(url, {"q": "@dave"})
        self.assertContains(resp, reverse("user_profile_legacy", args=["dave"]))
        self.assertNotContains(resp, reverse("remote_profile", args=["example.com", "dave"]))

    def test_search_profiles_includes_avatar_url(self):
        profile = self.user.userprofile
        profile.avatar_url = "https://example.com/avatar.jpg"
        profile.save()
        url = reverse("search")
        resp = self.client.get(url, {"q": f"@{self.user.username}"})
        self.assertContains(resp, profile.avatar_url)

    def test_a_member_without_a_picture_is_not_looked_up_at_gravatar(self):
        url = reverse("search")
        resp = self.client.get(url, {"q": f"@{self.user.username}"})

        # A row used to fall back to a Gravatar keyed on a hash of the member's
        # address, which handed that hash to a third party for every stranger
        # who searched — for members who had never asked for a picture. The
        # drawn placeholder their own page uses stands in instead.
        self.assertNotIn("gravatar.com", resp.content.decode())
        self.assertContains(resp, "bi-person-circle")

    def test_a_remote_account_is_given_no_follower_count(self):
        # What used to be printed was how many rows here name that account —
        # one, most often. An account with two thousand followers on its own
        # server was announced as having one, which reads as a dead account.
        FediRemoteActor.objects.create(
            id="https://remote.example/actors/alice", username="alice", host="remote.example"
        )
        FediFollower.objects.create(
            actor=self.user.fediactor,
            remote_actor_id="https://remote.example/actors/alice",
            inbox="https://remote.example/inbox",
        )

        resp = self.client.get(reverse("search"), {"q": "@alice@remote.example"})

        self.assertContains(resp, reverse("remote_profile", args=["remote.example", "alice"]))
        self.assertNotContains(resp, "follower")
        # The two were the wrong way round as well: this row is somebody here
        # following alice, and it was printed as alice following somebody.
        self.assertNotContains(resp, "1 following")

    def test_an_account_held_here_still_says_how_many_it_has(self):
        FediFollower.objects.create(
            actor=self.user.fediactor,
            remote_actor_id="https://remote.example/actors/alice",
            inbox="https://remote.example/inbox",
            state=FediFollower.ACCEPTED,
        )

        resp = self.client.get(reverse("search"), {"q": "@carol"})

        self.assertContains(resp, "1 follower")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class UserActivityTabTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="dave", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        movie = Movie.objects.create(
            title="Activity Movie",
            overview="desc",
            release_date=date(2020, 1, 3),
            tmdb_poster_path="/poster3.jpg",
        )
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        obj = {
            "id": note_id,
            "type": "Note",
            "content": "hello content",
            "url": f"https://example.com/movies/details/{movie.id}",
        }
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": cls.actor.actor_id,
            "object": obj,
        }
        FediActivity.objects.create(
            actor=cls.actor, ap_id=payload["id"], type="Create", payload=payload
        )
        cls.note_id = note_id
        cls.url = reverse("user_profile_legacy", args=[cls.user.username])

    def test_activity_tab_renders_timeline_card(self):
        resp = self.client.get(self.url + "?tab=activity")
        self.assertContains(resp, "hello content")
        self.assertContains(resp, "activity-card")

    def test_an_unlisted_card_keeps_the_activity_tab_out_of_search_engines(self):
        self.assertNotIn("X-Robots-Tag", self.client.get(self.url + "?tab=activity"))
        FediActivity.objects.update(visibility="unlisted")

        resp = self.client.get(self.url + "?tab=activity")

        self.assertContains(resp, "hello content")
        self.assertEqual(resp["X-Robots-Tag"], "noindex")

    def test_an_unlisted_card_keeps_a_shelfs_activity_view_out_of_search_engines(self):
        url = self.url + "?tab=watched&view=activity"
        FediActivity.objects.update(action="watched")
        self.assertNotIn("X-Robots-Tag", self.client.get(url))
        FediActivity.objects.update(visibility="unlisted")

        resp = self.client.get(url)

        self.assertContains(resp, "hello content")
        self.assertEqual(resp["X-Robots-Tag"], "noindex")

    def test_activity_tab_shows_delete_for_owner(self):
        self.client.force_login(self.user)
        resp = self.client.get(self.url + "?tab=activity")
        # The post is named by the form that would take it down, not merely
        # named somewhere on the page: liking one names it too.
        self.assertContains(resp, reverse("delete_activity", args=["dave"]))
        self.assertContains(resp, "Delete")

    def test_activity_tab_hides_delete_for_others(self):
        self.client.force_login(
            get_user_model().objects.create_user(username="erin", password="pwd")
        )
        resp = self.client.get(self.url + "?tab=activity")
        self.assertNotContains(resp, reverse("delete_activity", args=["dave"]))
        self.assertNotContains(resp, "Delete")


class GravatarTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="zoe", password="pwd", email="z@example.com")
        profile = cls.user.userprofile
        profile.gravatar_slug = "testslug"
        profile.save()

    @patch("users.models.requests.get")
    def test_update_avatar_from_gravatar(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            "avatar_url": "https://example.com/avatar.jpg",
            "hash": "abc123",
        }
        profile = self.user.userprofile
        # It points the picture without writing it: the caller is saving a form
        # and does the one write, so followers hear about the new picture and
        # whatever else moved in the same Update.
        self.assertTrue(profile.update_avatar_from_gravatar())
        self.assertEqual(
            profile.avatar_url,
            "https://gravatar.com/avatar/abc123?s=400&d=mp&r=g",
        )

    @patch("users.models.requests.get")
    def test_update_gravatar_slug_via_settings_success(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {"hash": "abc123"}
        mock_get.return_value.raise_for_status.return_value = None
        self.client.force_login(self.user)
        url = reverse("settings")
        resp = self.client.post(url, {"gravatar_slug": "newslug"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Picture updated from Gravatar.")
        profile = self.user.userprofile
        profile.refresh_from_db()
        self.assertEqual(
            profile.avatar_url,
            "https://gravatar.com/avatar/abc123?s=400&d=mp&r=g",
        )
        self.assertEqual(profile.gravatar_slug, "newslug")

    @patch("users.models.requests.get")
    def test_update_gravatar_slug_via_settings_error(self, mock_get):
        mock_get.side_effect = Exception("boom")
        self.client.force_login(self.user)
        url = reverse("settings")
        resp = self.client.post(url, {"gravatar_slug": "badslug"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "That Gravatar profile could not be read.")
        profile = self.user.userprofile
        profile.refresh_from_db()
        self.assertEqual(profile.avatar_url, "")
        self.assertEqual(profile.gravatar_slug, "badslug")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SearchingForPeopleTests(TestCase):
    """One address answers both searches, so both must read the same words."""

    @classmethod
    def setUpTestData(cls):
        get_user_model().objects.create_user(username="alice", password="pwd")

    def test_a_handle_pasted_with_a_space_still_finds_the_account(self):
        # A handle copied out of somewhere else, or typed on a phone keyboard
        # that adds a space, is the same handle.
        for query in ("@alice", " @alice", "@alice ", "  @alice  "):
            with self.subTest(query=query):
                response = self.client.get(reverse("search"), {"q": query})
                self.assertEqual(response.status_code, 200, f"{query!r} bounced")
                self.assertContains(response, "alice")


class TheFederationPanelSaysWhatItDecidesTests(TestCase):
    """The three switches read like privacy and are not."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")

    def setUp(self):
        self.client.force_login(self.user)

    def test_the_panel_says_the_switches_hide_nothing_here(self):
        body = self.client.get(reverse("settings"), {"tab": "federation"}).content.decode()

        self.assertIn("What leaves this server", body)
        self.assertIn("None of these hides anything here", body)

    def test_lists_are_said_to_leave_only_while_posting_is_on(self):
        sent = "list is sent to your followers"
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()

        body = self.client.get(reverse("settings"), {"tab": "federation"}).content.decode()
        self.assertNotIn(sent, body)
        self.assertIn("Nothing you do here leaves this server", body)

        profile.fedi_enabled = True
        profile.save()
        body = self.client.get(reverse("settings"), {"tab": "federation"}).content.decode()
        self.assertIn(sent, body)

    def test_who_may_follow_and_who_may_read_each_point_at_the_other(self):
        federation = self.client.get(reverse("settings"), {"tab": "federation"}).content.decode()
        privacy = self.client.get(reverse("settings"), {"tab": "privacy"}).content.decode()

        self.assertIn('href="/settings/?tab=privacy#id_default_visibility"', federation)
        self.assertIn('id="id_default_visibility"', privacy)
        self.assertIn('href="/settings/?tab=federation#id_approves_followers"', privacy)
        self.assertIn('id="id_approves_followers"', federation)


def _found_on_its_server(username, host):
    return f"https://{host}/users/{username}", {"type": "Person"}, username, ""


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SearchDiscoveryTests(TestCase):
    """A handle somewhere else is looked up for a member; a visitor is asked to sign in."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def search(self, handle, client=None):
        return (client or self.client).get(reverse("search"), {"q": handle})

    @patch("users.views.discover_actor", side_effect=_found_on_its_server)
    def test_a_visitor_asks_no_server_and_keeps_no_account(self, discover):
        response = self.search("@u1@s1.example")

        self.assertRedirects(
            response,
            log_in_first(f"{reverse('search')}?q=%40u1%40s1.example"),
            fetch_redirect_response=False,
        )
        discover.assert_not_called()
        self.assertFalse(FediRemoteActor.objects.exists())

    @patch("users.views.discover_actor", side_effect=_found_on_its_server)
    def test_a_member_discovers_as_many_as_they_look_for(self, discover):
        self.client.force_login(get_user_model().objects.create_user("alice", password="x"))

        answers = [self.search(f"@u{n}@s{n}.example").status_code for n in range(4)]

        self.assertEqual(answers, [200, 200, 200, 200])
        self.assertEqual(discover.call_count, 4)

    @patch("users.views.discover_actor", side_effect=_found_on_its_server)
    def test_an_account_somebody_here_follows_is_found_by_a_visitor(self, discover):
        alice = get_user_model().objects.create_user("alice", password="x")
        FediRemoteActor.objects.create(
            id="https://known.example/users/bob", username="bob", host="known.example"
        )
        FediFollowing.objects.create(
            actor=alice.fediactor,
            remote_actor_id="https://known.example/users/bob",
            state=FediFollowing.ACCEPTED,
        )

        self.assertEqual(self.search("@bob@known.example").status_code, 200)

        discover.assert_not_called()
