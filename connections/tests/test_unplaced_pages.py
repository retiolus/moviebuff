"""The list of titles to sort, what points to it, and the page for answering one by hand."""

import datetime
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from connections import unplaced
from connections.models import InboxEvent, MediaServerConnection, TitleLink
from connections.tests.test_ingest import THEIR_ACCOUNT, a_film, an_episode, an_event
from moviebuff.catalogue_search import Found
from moviebuff.viewings import EARLY_SCREENINGS
from movies.models import Movie, Watched
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.services.removals import remove_viewing
from tv.services.viewings import quick_watch

ONE_PIECE = {"type": "Series", "name": "One Piece", "provider_ids": {"Tmdb": "37854"}}


def s22(number, kind="watched", **seen):
    return an_event(
        kind, an_episode(season=22, number=number, title="ToonsHub", **seen), series=ONE_PIECE
    )


@override_settings(LANGUAGE_CODE="en")
class PageCase(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        self.client.force_login(self.user)
        self.connection = MediaServerConnection.objects.create(
            user=self.user, remote_user_id=THEIR_ACCOUNT, remote_user_name="Reader"
        )
        self.show = TvShow.objects.create(tmdb_id=37854, title="One Piece", translations={})
        self.season = TvSeason.objects.create(
            show=self.show, season_number=22, episode_count=20, translations={}
        )
        self.episodes = {
            number: TvEpisode.objects.create(
                season=self.season,
                episode_number=number,
                tmdb_episode_id=number,
                name=f"The Name of {number}",
                air_date="2026-01-01",
            )
            for number in range(1089, 1109)
        }

        # Eager in a test, it would reach for TMDB behind every page that draws the panel.
        patcher = patch("connections.tasks.queue_crossing")
        self.queue_crossing = patcher.start()
        self.addCleanup(patcher.stop)

    def stranded(self, body=None, connection=None):
        return InboxEvent.objects.create(
            connection=connection or self.connection,
            body=body or s22(8),
            status=InboxEvent.UNRESOLVED,
            summary="Stranded",
        )

    def to_sort(self):
        return self.client.get(reverse("unplaced_list"))

    def panel(self):
        return self.client.get(reverse("bring_from", args=["jellyfin"]))

    def tab(self):
        return self.client.get(reverse("settings"), {"tab": "connections"})


class ListTests(PageCase):
    def test_something_waiting_has_it_looked_up_again_behind_the_page(self):
        self.stranded()

        self.to_sort()

        self.queue_crossing.assert_called_once_with(self.connection)

    def test_nothing_waiting_asks_for_nothing(self):
        self.to_sort()

        self.queue_crossing.assert_not_called()

    def test_a_suggestion_is_shown_and_nothing_written_by_looking(self):
        quick_watch(self.user, self.episodes[1095])
        self.stranded()

        response = self.to_sort()

        self.assertContains(response, "S22E08")
        self.assertContains(response, "S22E1096")
        self.assertContains(response, "The Name of 1096")
        self.assertEqual(TvWatch.objects.count(), 1)

    def test_each_title_says_what_was_seen_and_what_would_be_logged(self):
        quick_watch(self.user, self.episodes[1095])
        self.stranded()

        response = self.to_sort()

        self.assertContains(response, "Seen on Jellyfin")
        self.assertContains(response, "Will be logged here")
        self.assertContains(response, "Pick another episode")
        self.assertContains(response, "t add it")
        self.assertContains(response, "Yes, that")

    def test_a_title_with_no_suggestion_says_nothing_matched_yet(self):
        self.stranded()

        response = self.to_sort()

        self.assertContains(response, "Not found here yet")
        self.assertContains(response, "Pick the episode")
        self.assertNotContains(response, "Pick another episode")

    def test_the_whole_season_box_is_offered_when_one_numbering_fits(self):
        quick_watch(self.user, self.episodes[1095])
        self.stranded()

        self.assertContains(self.to_sort(), 'name="whole_season"')

    def test_several_offer_one_button_each_and_one_for_all(self):
        quick_watch(self.user, self.episodes[1095])
        first = self.stranded()
        second = self.stranded(s22(9))
        pairs = (
            f'value="{first.pk}:{self.episodes[1096].pk}"',
            f'value="{second.pk}:{self.episodes[1097].pk}"',
        )

        response = self.to_sort()

        for pair in pairs:
            # Its own form and the form for all of them.
            self.assertContains(response, pair, count=2)
        self.assertContains(response, "Yes to all 2")

    def test_numberings_that_do_not_line_up_offer_no_whole_season(self):
        for source, target in ((8, 1090), (12, 1100)):
            TitleLink.objects.create(
                connection=self.connection,
                key=f"episode|tmdb:37854|22|{source}",
                series_key="tmdb:37854",
                season_number=22,
                episode_number=source,
                episode=self.episodes[target],
            )
        self.stranded(s22(7))
        self.stranded(s22(13))

        self.assertNotContains(self.to_sort(), 'name="whole_season"')

    def test_every_form_in_the_section_carries_a_token(self):
        quick_watch(self.user, self.episodes[1095])
        self.stranded()
        self.stranded(s22(9))
        film = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))
        InboxEvent.objects.filter(pk=film.pk).update(
            candidates=[{"tmdb_id": 603, "title": "The Matrix", "year": "", "poster_path": ""}]
        )
        TitleLink.objects.create(connection=self.connection, key="k", episode=self.episodes[1100])

        page = self.to_sort().content.decode()
        section = page[page.index("<main") : page.index("</main>")]

        self.assertGreater(section.count("<form"), 3)
        self.assertEqual(section.count("<form"), section.count("csrfmiddlewaretoken"))

    def test_those_waiting_past_a_page_are_counted(self):
        quick_watch(self.user, self.episodes[1090])
        for number in range(1, unplaced.ITEMS_SHOWN + 2):
            self.stranded(s22(number))

        self.assertContains(self.to_sort(), "1 more episode of this season is waiting")

    def test_a_series_with_no_number_offers_series_to_name(self):
        event = self.stranded(
            an_event(
                "watched",
                an_episode(season=1, number=1, title="x"),
                series={"type": "Series", "name": "Severance", "provider_ids": {}},
            )
        )
        InboxEvent.objects.filter(pk=event.pk).update(
            candidates=[{"tmdb_id": 95396, "title": "Severance", "year": "2022", "poster_path": ""}]
        )

        response = self.to_sort()

        self.assertContains(response, "Nothing here matches this series yet. Is it one of these?")
        self.assertContains(response, 'value="95396"')

    def test_a_known_series_is_not_offered_series_to_name(self):
        event = self.stranded()
        InboxEvent.objects.filter(pk=event.pk).update(
            candidates=[{"tmdb_id": 1, "title": "Wrong", "year": "", "poster_path": ""}]
        )

        self.assertNotContains(
            self.to_sort(), "Nothing here matches this series yet. Is it one of these?"
        )

    def test_no_box_without_a_suggestion(self):
        self.stranded()

        response = self.to_sort()

        self.assertNotContains(response, 'name="whole_season"')
        self.assertContains(
            response,
            reverse("unplaced_choose", args=[self.connection.pk, InboxEvent.objects.get().pk]),
        )

    def test_a_film_shows_what_a_search_found(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))
        InboxEvent.objects.filter(pk=event.pk).update(
            candidates=[
                {
                    "tmdb_id": 603,
                    "title": "<b>The</b> Matrix",
                    "year": "1999",
                    "poster_path": "/a.jpg",
                }
            ]
        )

        response = self.to_sort()

        self.assertContains(response, "&lt;b&gt;The&lt;/b&gt; Matrix")
        self.assertNotContains(response, "<b>The</b> Matrix")
        self.assertContains(response, 'alt="Poster of &lt;b&gt;The&lt;/b&gt; Matrix"')

    def test_each_kind_of_link_is_listed_and_can_be_forgotten(self):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix", last_updated=1)
        made = [
            TitleLink.objects.create(connection=self.connection, key="a", movie=movie),
            TitleLink.objects.create(connection=self.connection, key="b", show=self.show),
            TitleLink.objects.create(
                connection=self.connection,
                key="c",
                season_number=3,
                season=self.season,
                offset=1086,
            ),
            TitleLink.objects.create(
                connection=self.connection,
                key="d",
                season_number=22,
                episode_number=8,
                episode=self.episodes[1096],
            ),
        ]

        response = self.panel()

        self.assertContains(response, "The Matrix")
        self.assertContains(response, "S03 → S22 (+1086)")
        self.assertContains(response, "S22E08 → S22E1096")
        for link in made:
            self.assertContains(
                response, reverse("link_forget", args=[self.connection.pk, link.pk])
            )

    def test_the_list_of_links_stops_at_the_latest(self):
        for number in (1096, 1097, 1098):
            TitleLink.objects.create(
                connection=self.connection, key=f"k{number}", episode=self.episodes[number]
            )

        with patch.object(unplaced, "LINKS_SHOWN", 2):
            self.assertEqual(len(unplaced.link_rows(self.connection)), 2)

    def test_a_season_marked_whole_can_still_be_set_aside(self):
        event = self.stranded(
            an_event(
                "marked_watched", {"type": "Season", "name": "S", "season": 2, "provider_ids": {}}
            )
        )

        self.assertContains(
            self.to_sort(), reverse("unplaced_set_aside", args=[self.connection.pk, event.pk])
        )


class WhereTheListIsTests(PageCase):
    def test_a_member_with_no_server_has_no_such_page(self):
        self.connection.delete()

        self.assertEqual(self.to_sort().status_code, 404)

    def test_nothing_waiting_sends_the_member_to_the_panel(self):
        self.assertRedirects(
            self.to_sort(), f"{reverse('settings')}?tab=connections", fetch_redirect_response=False
        )

    def test_what_waits_for_another_member_is_not_shown(self):
        other = get_user_model().objects.create_user("other", password="pass-for-tests")
        theirs = MediaServerConnection.objects.create(
            user=other, remote_user_id="f" * 32, remote_user_name="Other"
        )
        self.stranded(connection=theirs)

        self.assertEqual(self.to_sort().status_code, 302)

    def test_the_panel_counts_what_waits_and_asks_nothing_itself(self):
        self.stranded()

        response = self.panel()

        self.assertContains(response, "1 title your server sent is waiting")
        self.assertContains(response, reverse("unplaced_list"))
        self.assertNotContains(response, reverse("unplaced_confirm", args=[self.connection.pk]))
        self.queue_crossing.assert_not_called()

    def test_nothing_waiting_puts_nothing_on_the_panel(self):
        self.assertNotContains(self.panel(), reverse("unplaced_list"))

    def test_an_answer_comes_back_to_the_list_and_the_last_one_to_the_panel(self):
        first = self.stranded()
        self.stranded(s22(9))

        response = self.client.post(
            reverse("unplaced_set_aside", args=[self.connection.pk, first.pk])
        )
        self.assertRedirects(response, reverse("unplaced_list"))

        last = InboxEvent.objects.get(status=InboxEvent.UNRESOLVED)
        response = self.client.post(
            reverse("unplaced_set_aside", args=[self.connection.pk, last.pk]), follow=True
        )
        self.assertRedirects(response, f"{reverse('settings')}?tab=connections")
        self.assertContains(response, "Set aside.")


class WaitingCountTests(PageCase):
    def test_only_what_is_asked_about_is_counted(self):
        self.stranded()
        self.stranded(s22(9))
        # Taken back since: nothing to ask about it.
        self.stranded(s22(10))
        self.stranded(s22(10, kind="marked_unwatched"))

        self.assertEqual(unplaced.titles_waiting_for(self.user), 2)

    def test_a_member_with_nothing_waiting_costs_one_query(self):
        with self.assertNumQueries(1):
            self.assertEqual(unplaced.titles_waiting_for(self.user), 0)

    def test_the_account_menu_and_the_tab_carry_the_count(self):
        self.stranded()
        self.stranded(s22(9))

        page = self.tab().content.decode()

        self.assertIn("app-account-dot", page)
        self.assertIn("Your account, 2 titles to sort", page)
        self.assertIn(f'href="{reverse("unplaced_list")}"', page)
        self.assertIn('2<span class="visually-hidden"> titles to sort</span>', page)

    def test_nothing_waiting_draws_no_dot_and_no_entry(self):
        page = self.client.get(reverse("settings")).content.decode()

        self.assertNotIn("app-account-dot", page)
        self.assertNotIn(reverse("unplaced_list"), page)


class ConfirmViewTests(PageCase):
    def post(self, **data):
        return self.client.post(
            reverse("unplaced_confirm", args=[self.connection.pk]), data, follow=True
        )

    def test_confirming_writes_and_says_so(self):
        event = self.stranded()

        response = self.post(pair=[f"{event.pk}:{self.episodes[1096].pk}"])

        self.assertEqual(TvWatch.objects.get().episode, self.episodes[1096])
        self.assertContains(response, "1 episode added")

    def test_the_box_ticked_keeps_the_season(self):
        event = self.stranded()

        self.post(pair=[f"{event.pk}:{self.episodes[1096].pk}"], whole_season="on")

        self.assertEqual(TitleLink.objects.get(season__isnull=False).offset, 1088)

    def test_something_unreadable_changes_nothing_and_says_so(self):
        self.stranded()

        response = self.post(pair=["nonsense"])

        self.assertFalse(TvWatch.objects.exists())
        self.assertContains(response, "could not be read")

    def test_nothing_sent_changes_nothing(self):
        self.stranded()

        self.post()

        self.assertFalse(TvWatch.objects.exists())

    def test_an_episode_not_out_yet_is_refused_in_words(self):
        event = self.stranded()
        TvEpisode.objects.filter(pk=self.episodes[1096].pk).update(
            air_date=timezone.localdate() + EARLY_SCREENINGS + datetime.timedelta(days=1)
        )

        response = self.post(pair=[f"{event.pk}:{self.episodes[1096].pk}"])

        self.assertContains(response, "has not come out")
        self.assertFalse(TvWatch.objects.exists())

    def test_distances_that_differ_keep_no_season_and_say_so(self):
        first = self.stranded()
        second = self.stranded(s22(9))

        response = self.post(
            pair=[f"{first.pk}:{self.episodes[1096].pk}", f"{second.pk}:{self.episodes[1100].pk}"],
            whole_season="on",
        )

        self.assertContains(response, "keep asking you")
        self.assertFalse(TitleLink.objects.filter(season__isnull=False).exists())

    def test_an_answer_already_given_says_so(self):
        event = self.stranded()
        pair = f"{event.pk}:{self.episodes[1096].pk}"
        self.post(pair=[pair])

        self.assertContains(self.post(pair=[pair]), "no longer waiting")

    def test_a_viewing_taken_back_says_so_and_not_that_it_is_there(self):
        watch = quick_watch(self.user, self.episodes[1096])
        remove_viewing(watch)
        event = self.stranded(s22(8, seen=timezone.now().isoformat()))

        response = self.post(pair=[f"{event.pk}:{self.episodes[1096].pk}"])

        self.assertContains(response, "You had taken that viewing off your account")
        self.assertNotContains(response, "already on your account")

    def test_an_episode_already_on_the_account_says_so(self):
        quick_watch(self.user, self.episodes[1096])
        event = self.stranded()

        response = self.post(pair=[f"{event.pk}:{self.episodes[1096].pk}"])

        self.assertContains(response, "already on your account")


class RoutesTests(PageCase):
    def routes(self):
        event = self.stranded()
        link = TitleLink.objects.create(
            connection=self.connection, key="k", episode=self.episodes[1096]
        )
        pk = self.connection.pk
        return {
            "unplaced_confirm": [pk],
            "unplaced_name": [pk, event.pk],
            "unplaced_set_aside": [pk, event.pk],
            "link_forget": [pk, link.pk],
        }, event

    def test_what_writes_takes_only_a_post(self):
        routes, _event = self.routes()
        for name, args in routes.items():
            with self.subTest(name):
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 405)

    def test_the_choice_takes_only_a_get(self):
        event = self.stranded()
        url = reverse("unplaced_choose", args=[self.connection.pk, event.pk])

        self.assertEqual(self.client.post(url).status_code, 405)

    def test_signed_out_reaches_none_of_it(self):
        routes, event = self.routes()
        self.client.logout()
        for name, args in routes.items():
            with self.subTest(name):
                self.assertEqual(self.client.post(reverse(name, args=args)).status_code, 302)
        url = reverse("unplaced_choose", args=[self.connection.pk, event.pk])
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_a_post_with_no_token_is_refused(self):
        routes, _event = self.routes()
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        for name, args in routes.items():
            with self.subTest(name):
                self.assertEqual(strict.post(reverse(name, args=args)).status_code, 403)


class AccessTests(PageCase):
    def setUp(self):
        super().setUp()
        self.other = get_user_model().objects.create_user("other", password="pass-for-tests")
        self.client.force_login(self.other)
        self.event = self.stranded()
        self.link = TitleLink.objects.create(
            connection=self.connection, key="k", episode=self.episodes[1096]
        )

    def test_somebody_elses_connection_is_a_404_everywhere(self):
        pk = self.connection.pk
        for name, args, method in (
            ("unplaced_confirm", [pk], "post"),
            ("unplaced_choose", [pk, self.event.pk], "get"),
            ("unplaced_name", [pk, self.event.pk], "post"),
            ("unplaced_set_aside", [pk, self.event.pk], "post"),
            ("link_forget", [pk, self.link.pk], "post"),
        ):
            with self.subTest(name):
                response = getattr(self.client, method)(reverse(name, args=args))
                self.assertEqual(response.status_code, 404)
        self.event.refresh_from_db()
        self.assertEqual(self.event.status, InboxEvent.UNRESOLVED)
        self.assertTrue(TitleLink.objects.filter(pk=self.link.pk).exists())

    def test_signed_out_is_sent_to_sign_in(self):
        self.client.logout()
        response = self.client.post(reverse("unplaced_confirm", args=[self.connection.pk]))
        self.assertEqual(response.status_code, 302)

    def test_someone_elses_event_through_ones_own_connection_does_nothing(self):
        mine = MediaServerConnection.objects.create(
            user=self.other, remote_user_id=THEIR_ACCOUNT, remote_user_name="Reader"
        )
        self.client.post(reverse("unplaced_set_aside", args=[mine.pk, self.event.pk]))
        self.client.post(reverse("link_forget", args=[mine.pk, self.link.pk]))
        self.assertEqual(
            self.client.get(reverse("unplaced_choose", args=[mine.pk, self.event.pk])).status_code,
            404,
        )
        self.event.refresh_from_db()
        self.assertEqual(self.event.status, InboxEvent.UNRESOLVED)
        self.assertTrue(TitleLink.objects.filter(pk=self.link.pk).exists())


class SetAsideTests(PageCase):
    def test_setting_aside_writes_nothing_and_clears_every_event_of_the_title(self):
        one = self.stranded()
        two = self.stranded()

        self.client.post(reverse("unplaced_set_aside", args=[self.connection.pk, one.pk]))

        one.refresh_from_db()
        two.refresh_from_db()
        self.assertEqual((one.status, two.status), (InboxEvent.IGNORED, InboxEvent.IGNORED))
        self.assertFalse(TvWatch.objects.exists())
        self.assertFalse(TitleLink.objects.exists())


class ForgetViewTests(PageCase):
    def test_forgetting_says_what_stays(self):
        link = TitleLink.objects.create(
            connection=self.connection, key="k", episode=self.episodes[1096]
        )

        response = self.client.post(
            reverse("link_forget", args=[self.connection.pk, link.pk]), follow=True
        )

        self.assertContains(response, "Viewings it already added stay")
        self.assertFalse(TitleLink.objects.exists())

    def test_forgetting_what_is_gone_says_so(self):
        response = self.client.post(
            reverse("link_forget", args=[self.connection.pk, 99999]), follow=True
        )

        self.assertContains(response, "already gone")


class NameViewTests(PageCase):
    def test_naming_a_film_goes_through_the_worker_and_is_kept(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))
        Movie.objects.create(tmdb_id=603, title="The Matrix", last_updated=1)

        response = self.client.post(
            reverse("unplaced_name", args=[self.connection.pk, event.pk]),
            {"tmdb_id": "603"},
            follow=True,
        )

        self.assertContains(response, "in a moment")
        self.assertEqual(Watched.objects.get(user=self.user).movie.tmdb_id, 603)

    def test_naming_a_series_does_not_promise_a_viewing(self):
        event = self.stranded(
            an_event(
                "watched",
                an_episode(season=1, number=1, title="x"),
                series={"type": "Series", "name": "Severance", "provider_ids": {}},
            )
        )

        with patch("connections.tasks.queue_naming", return_value=True):
            response = self.client.post(
                reverse("unplaced_name", args=[self.connection.pk, event.pk]),
                {"tmdb_id": "95396"},
                follow=True,
            )

        self.assertContains(response, "offered to you here")

    def test_something_no_longer_waiting_is_said_and_not_queued(self):
        with patch("connections.tasks.queue_naming") as queued:
            response = self.client.post(
                reverse("unplaced_name", args=[self.connection.pk, 99999]),
                {"tmdb_id": "603"},
                follow=True,
            )

        queued.assert_not_called()
        self.assertContains(response, "no longer waiting")

    def test_naming_is_spent_from_the_search_budget(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        with (
            patch("connections.unplaced_views.may_search", return_value=False),
            patch("connections.tasks.queue_naming") as queued,
        ):
            response = self.client.post(
                reverse("unplaced_name", args=[self.connection.pk, event.pk]),
                {"tmdb_id": "603"},
                follow=True,
            )

        queued.assert_not_called()
        self.assertContains(response, "a lot in one minute")

    def test_a_broker_that_is_out_is_said(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        with patch("connections.tasks.name_title.delay", side_effect=OSError("no broker")):
            response = self.client.post(
                reverse("unplaced_name", args=[self.connection.pk, event.pk]),
                {"tmdb_id": "603"},
                follow=True,
            )

        self.assertContains(response, "try again")

    def test_a_number_that_is_not_one_is_refused(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        response = self.client.post(
            reverse("unplaced_name", args=[self.connection.pk, event.pk]),
            {"tmdb_id": "abc"},
            follow=True,
        )

        self.assertContains(response, "could not be read")


class ChooseViewTests(PageCase):
    def url(self, event):
        return reverse("unplaced_choose", args=[self.connection.pk, event.pk])

    def test_a_known_series_lists_its_episodes_without_asking_tmdb(self):
        event = self.stranded()

        with patch("moviebuff.catalogue_search.TMDbConnector", side_effect=AssertionError("TMDB")):
            response = self.client.get(self.url(event))

        self.assertContains(response, "S22E1096")
        self.assertContains(response, f'value="{event.pk}:{self.episodes[1096].pk}"')

    def test_an_episode_not_out_yet_is_not_offered(self):
        event = self.stranded()
        TvEpisode.objects.filter(pk=self.episodes[1096].pk).update(
            air_date=timezone.localdate() + datetime.timedelta(days=1)
        )

        self.assertNotContains(self.client.get(self.url(event)), "S22E1096")

    def test_a_film_asks_nothing_until_somebody_searches(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        with patch("connections.unplaced_views.catalogue_search.find") as find:
            response = self.client.get(self.url(event))

        find.assert_not_called()
        self.assertContains(response, 'value="Nameless"')

    def test_a_search_shows_what_it_found(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))
        hit = {"id": 603, "title": "The Matrix", "release_date": "1999-03-30", "poster_path": ""}

        with patch(
            "connections.unplaced_views.catalogue_search.find", return_value=Found(hits=[hit])
        ):
            response = self.client.get(self.url(event), {"q": "matrix"})

        self.assertContains(response, "The Matrix")
        self.assertContains(response, 'value="603"')

    def test_a_search_is_spent_from_the_searchers_budget(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        with (
            patch("connections.unplaced_views.may_search", return_value=False),
            patch("moviebuff.catalogue_search.TMDbConnector", side_effect=AssertionError("TMDB")),
        ):
            response = self.client.get(self.url(event), {"q": "matrix never searched before"})

        self.assertContains(response, "searched a lot")

    def test_tmdb_being_out_is_said(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        with patch(
            "connections.unplaced_views.catalogue_search.find",
            side_effect=requests.ConnectionError("down"),
        ):
            response = self.client.get(self.url(event), {"q": "matrix"})

        self.assertContains(response, "could not reach TMDB")

    def test_something_taken_back_since_is_a_404(self):
        event = self.stranded()
        self.stranded(s22(8, "marked_unwatched"))

        self.assertEqual(self.client.get(self.url(event)).status_code, 404)

    def test_a_series_with_no_number_is_searched_among_series(self):
        event = self.stranded(
            an_event(
                "watched",
                an_episode(season=1, number=1, title="x"),
                series={"type": "Series", "name": "Severance", "provider_ids": {}},
            )
        )

        with patch(
            "connections.unplaced_views.catalogue_search.find", return_value=Found()
        ) as find:
            first = self.client.get(self.url(event))
            self.client.get(self.url(event), {"q": "severance"})

        self.assertContains(first, 'value="Severance"')
        self.assertEqual(find.call_args.args[1], "tv")

    def test_a_film_is_searched_among_films(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        with patch(
            "connections.unplaced_views.catalogue_search.find", return_value=Found()
        ) as find:
            self.client.get(self.url(event), {"q": "matrix"})

        self.assertEqual(find.call_args.args[1], "movie")

    def test_the_season_asked_for_is_the_one_shown(self):
        other = TvSeason.objects.create(show=self.show, season_number=3, translations={})
        TvEpisode.objects.create(
            season=other,
            episode_number=1,
            tmdb_episode_id=1,
            name="Elsewhere",
            air_date="2026-01-01",
        )
        event = self.stranded()

        response = self.client.get(self.url(event), {"season": "3"})

        self.assertContains(response, "Elsewhere")
        self.assertNotContains(response, "The Name of 1096")

    def test_the_season_shown_first_is_the_one_with_its_number(self):
        other = TvSeason.objects.create(show=self.show, season_number=3, translations={})
        TvEpisode.objects.create(
            season=other,
            episode_number=1,
            tmdb_episode_id=1,
            name="Elsewhere",
            air_date="2026-01-01",
        )
        event = self.stranded()

        self.assertContains(self.client.get(self.url(event)), "The Name of 1096")

    def test_a_season_nobody_has_read_is_asked_for(self):
        empty = TvSeason.objects.create(show=self.show, season_number=3, translations={})
        event = self.stranded()

        with patch("connections.tasks.queue_opening") as opening:
            response = self.client.get(self.url(event), {"season": "3"})

        opening.assert_called_once_with(self.show, empty.season_number)
        self.assertContains(response, "Look again in a moment")

    def test_choosing_is_a_radio_and_one_button_so_enter_cannot_pick_for_you(self):
        event = self.stranded()

        response = self.client.get(self.url(event))

        self.assertContains(response, 'type="radio" name="pair"', count=20)
        self.assertNotContains(response, 'name="pair" value=')
        self.assertContains(response, "required")

    def test_something_no_longer_waiting_is_a_404(self):
        event = self.stranded()
        InboxEvent.objects.filter(pk=event.pk).update(status=InboxEvent.PROCESSED)

        self.assertEqual(self.client.get(self.url(event)).status_code, 404)
