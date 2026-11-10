"""What a refresh keeps per country: the day a film opens here, and where it streams."""

import datetime
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase

from moviebuff.countries import forget_served_countries
from movies.models import Movie, MovieRelease
from movies.releases import country_releases, home_releases, tmdb_providers
from movies.services import refresh_movie

PAYLOAD = {
    "title": "Gladiator",
    "overview": "A general becomes a slave.",
    "release_date": "2000-05-05",
    "status": "Released",
    "original_language": "en",
    "budget": 103000000,
    "runtime": 155,
    "genres": [{"id": 18, "name": "Drama"}],
    "vote_average": 8.2,
    "vote_count": 18000,
    "imdb_id": "tt0172495",
    "poster_path": "/poster.jpg",
    "release_dates": {
        "results": [
            {
                "iso_3166_1": "US",
                "release_dates": [
                    {"type": 3, "release_date": "2000-05-05T00:00:00.000Z"},
                    {"type": 5, "release_date": "2000-11-21T00:00:00.000Z"},
                ],
            },
            {
                "iso_3166_1": "FR",
                "release_dates": [
                    {"type": 3, "release_date": "2000-05-24T00:00:00.000Z"},
                    {"type": 4, "release_date": "2008-12-01T00:00:00.000Z"},
                ],
            },
            {
                "iso_3166_1": "JP",
                "release_dates": [{"type": 3, "release_date": "2000-09-16T00:00:00.000Z"}],
            },
        ]
    },
    "watch/providers": {
        "results": {
            "FR": {
                "flatrate": [
                    {"provider_name": "Max", "logo_path": "/max.png", "display_priority": 2},
                    {
                        "provider_name": "Netflix",
                        "logo_path": "/netflix.png",
                        "display_priority": 1,
                    },
                    {
                        "provider_name": "Netflix basic with Ads",
                        "logo_path": "/netflix-ads.png",
                        "display_priority": 3,
                    },
                ],
                "free": [{"provider_name": "arte.tv", "logo_path": "/arte.png"}],
                "rent": [{"provider_name": "Apple TV", "logo_path": "/apple.png"}],
            },
            "JP": {"rent": [{"provider_name": "Amazon Video"}]},
        }
    },
}

# What a refresh files for France out of the payload above.
FRANCE = [
    {"name": "Netflix", "logo": "/netflix.png", "free": False},
    {"name": "Max", "logo": "/max.png", "free": False},
    {"name": "arte.tv", "logo": "/arte.png", "free": True},
]


def a_connector(payload=None):
    connector = Mock()
    connector.get_movie_details.return_value = payload or PAYLOAD
    return connector


class ReadingTheReleaseListTests(SimpleTestCase):
    def test_only_the_countries_asked_for_come_back(self):
        found = country_releases(PAYLOAD["release_dates"], {"FR"})

        self.assertEqual(
            found,
            {
                ("FR", MovieRelease.CINEMA): datetime.date(2000, 5, 24),
                ("FR", MovieRelease.DIGITAL): datetime.date(2008, 12, 1),
            },
        )

    def test_a_re_release_does_not_move_the_day_it_opened(self):
        payload = {
            "results": [
                {
                    "iso_3166_1": "FR",
                    "release_dates": [
                        {"type": 3, "release_date": "2024-02-07T00:00:00.000Z"},
                        {"type": 3, "release_date": "2000-05-24T00:00:00.000Z"},
                    ],
                }
            ]
        }

        found = country_releases(payload, {"FR"})

        self.assertEqual(found[("FR", MovieRelease.CINEMA)], datetime.date(2000, 5, 24))

    def test_a_kind_this_server_has_no_word_for_is_passed_over(self):
        # 1 is a premiere and 6 a broadcast; neither is a day anybody can buy a
        # ticket for, and TMDB is free to number more of them later.
        payload = {
            "results": [
                {
                    "iso_3166_1": "FR",
                    "release_dates": [
                        {"type": 1, "release_date": "2000-05-01T00:00:00.000Z"},
                        {"type": 6, "release_date": "2003-01-01T00:00:00.000Z"},
                    ],
                }
            ]
        }

        self.assertEqual(country_releases(payload, {"FR"}), {})

    def test_the_earliest_anywhere_still_reads_the_same_list(self):
        digital, physical = home_releases(PAYLOAD["release_dates"])

        self.assertEqual(digital, datetime.date(2008, 12, 1))
        self.assertEqual(physical, datetime.date(2000, 11, 21))

    def test_a_subscription_and_a_free_service_are_named_and_a_shop_is_not(self):
        found = tmdb_providers(PAYLOAD, {"FR", "JP"})

        # Rent is a shop: a film is for sale everywhere the week it leaves
        # cinemas, which says nothing about where to watch it. Subscriptions
        # lead in TMDB's order, and a service's cheaper plan is the service.
        self.assertEqual(found, {"FR": FRANCE})

    def test_a_plan_ranked_before_its_service_is_named_by_the_service(self):
        payload = {
            "watch/providers": {
                "results": {
                    "FR": {
                        "flatrate": [
                            {"provider_name": "Netflix basic with Ads", "display_priority": 1},
                            {"provider_name": "Netflix", "display_priority": 2},
                        ],
                    }
                }
            }
        }

        self.assertEqual(
            tmdb_providers(payload, {"FR"}),
            {"FR": [{"name": "Netflix", "logo": "", "free": False}]},
        )

    def test_a_service_resold_by_another_is_named_once_by_its_own_listing(self):
        cases = [
            (
                ["Anime Digital Network Amazon Channel", "Animation Digital Network"],
                ["Animation Digital Network"],
            ),
            (["HBO Max Amazon Channel", "Max Apple TV Channel"], ["HBO Max Amazon Channel"]),
            (["France TV Amazon Channel", "france.tv"], ["france.tv"]),
            # A reseller that is the one way in to its service is that way in.
            (["Netflix", "MUBI Amazon Channel"], ["Netflix", "MUBI Amazon Channel"]),
        ]
        for names, shown in cases:
            with self.subTest(names=names):
                self.assertEqual(self._offered(flatrate=names), shown)

    def test_a_service_and_its_plus_are_two_services(self):
        self.assertEqual(self._offered(flatrate=["AMC+", "AMC"]), ["AMC+", "AMC"])

    def test_the_own_listing_without_a_logo_keeps_the_reseller_s(self):
        offered = tmdb_providers(
            {
                "watch/providers": {
                    "results": {
                        "FR": {
                            "flatrate": [
                                {"provider_name": "MUBI Amazon Channel", "logo_path": "/m.png"},
                                {"provider_name": "MUBI"},
                            ]
                        }
                    }
                }
            },
            {"FR"},
        )

        self.assertEqual(offered, {"FR": [{"name": "MUBI", "logo": "/m.png", "free": False}]})

    def test_a_long_list_of_subscriptions_leaves_room_for_what_is_free(self):
        entries = [{"provider_name": f"Service {n}"} for n in range(10)]
        payload = {
            "watch/providers": {
                "results": {"US": {"flatrate": entries, "free": [{"provider_name": "Tubi TV"}]}}
            }
        }

        offered = [offer["name"] for offer in tmdb_providers(payload, {"US"})["US"]]

        self.assertEqual(offered, [f"Service {n}" for n in range(6)] + ["Tubi TV"])

    def test_several_plans_ranked_before_their_service_fold_into_it(self):
        offered = self._offered(
            flatrate=["Netflix basic with Ads", "Netflix Standard with Ads", "Netflix", "Max"]
        )

        self.assertEqual(offered, ["Netflix", "Max"])

    def test_a_service_carrying_the_title_for_free_is_free_whatever_plan_came_first(self):
        payload = {
            "watch/providers": {
                "results": {
                    "FR": {
                        "flatrate": [{"provider_name": "M6+ Max"}],
                        "ads": [{"provider_name": "M6+"}],
                    }
                }
            }
        }

        self.assertEqual(
            tmdb_providers(payload, {"FR"}), {"FR": [{"name": "M6+", "logo": "", "free": True}]}
        )

    def test_entries_tmdb_did_not_rank_go_last(self):
        offered = self._offered(
            flatrate=[
                {"provider_name": "Unranked"},
                {"provider_name": "Netflix", "display_priority": 9},
            ]
        )

        self.assertEqual(offered, ["Netflix", "Unranked"])

    def test_a_payload_of_the_wrong_shape_degrades_to_nothing_rather_than_an_error(self):
        country = {
            "flatrate": [
                {"provider_name": 5, "logo_path": "/x.png"},
                {"provider_name": "Netflix", "logo_path": 7, "display_priority": "1"},
                "Max",
                {"provider_name": "arte.tv", "display_priority": 2},
            ],
            "free": {"provider_name": "Pluto TV"},
        }
        for payload in (
            {"watch/providers": {"results": {"FR": country}}},
            {"watch/providers": {"results": ["FR"]}},
            {"watch/providers": ["results"]},
            {"watch/providers": {"results": {"FR": ["flatrate"]}}},
        ):
            with self.subTest(payload=payload):
                tmdb_providers(payload, {"FR"})

        self.assertEqual(
            tmdb_providers({"watch/providers": {"results": {"FR": country}}}, {"FR"}),
            {
                "FR": [
                    {"name": "arte.tv", "logo": "", "free": False},
                    {"name": "Netflix", "logo": "", "free": False},
                ]
            },
        )

    def _offered(self, *, flatrate):
        entries = [{"provider_name": e} if isinstance(e, str) else e for e in flatrate]
        payload = {"watch/providers": {"results": {"FR": {"flatrate": entries}}}}
        return [offer["name"] for offer in tmdb_providers(payload, {"FR"})["FR"]]

    def test_a_payload_naming_the_section_without_the_slash_is_read_too(self):
        found = tmdb_providers({"watch_providers": PAYLOAD["watch/providers"]}, {"FR"})

        self.assertEqual(found, {"FR": FRANCE})

    def test_a_film_nobody_streams_carries_no_platform(self):
        self.assertEqual(tmdb_providers({}, {"FR"}), {})


@patch("moviebuff.countries.served_countries", return_value={"FR"})
class StoringWhatARefreshFindsTests(TestCase):
    def setUp(self):
        forget_served_countries()
        self.movie = Movie.objects.create(tmdb_id=98, title="Gladiator", overview="")

    def test_a_refresh_files_the_days_it_opens_here(self, _served):
        with patch("movies.services.served_countries", return_value={"FR"}):
            refresh_movie(self.movie, connector=a_connector())

        self.assertEqual(
            {(row.kind, row.day) for row in self.movie.releases.all()},
            {
                (MovieRelease.CINEMA, datetime.date(2000, 5, 24)),
                (MovieRelease.DIGITAL, datetime.date(2008, 12, 1)),
            },
        )

    def test_nothing_is_filed_for_a_country_nobody_here_reads_from(self, _served):
        with patch("movies.services.served_countries", return_value={"FR"}):
            refresh_movie(self.movie, connector=a_connector())

        self.assertFalse(self.movie.releases.filter(country="JP").exists())

    def test_a_date_tmdb_withdraws_is_withdrawn_here(self, _served):
        MovieRelease.objects.create(
            movie=self.movie,
            country="FR",
            kind=MovieRelease.PHYSICAL,
            day=datetime.date(2001, 1, 1),
        )

        with patch("movies.services.served_countries", return_value={"FR"}):
            refresh_movie(self.movie, connector=a_connector())

        # Unlike "the earliest anywhere, ever", which a withdrawal does not
        # unhappen, a day in one country stops being true when it stops being said.
        self.assertFalse(self.movie.releases.filter(kind=MovieRelease.PHYSICAL).exists())

    def test_a_country_nobody_asked_about_keeps_its_rows(self, _served):
        MovieRelease.objects.create(
            movie=self.movie,
            country="BE",
            kind=MovieRelease.CINEMA,
            day=datetime.date(2000, 5, 24),
        )

        with patch("movies.services.served_countries", return_value={"FR"}):
            refresh_movie(self.movie, connector=a_connector())

        # Narrowing the served set must not throw away what a later reader wants.
        self.assertTrue(self.movie.releases.filter(country="BE").exists())

    def test_a_moved_day_is_moved_rather_than_doubled(self, _served):
        MovieRelease.objects.create(
            movie=self.movie,
            country="FR",
            kind=MovieRelease.CINEMA,
            day=datetime.date(1999, 1, 1),
        )

        with patch("movies.services.served_countries", return_value={"FR"}):
            refresh_movie(self.movie, connector=a_connector())

        rows = self.movie.releases.filter(country="FR", kind=MovieRelease.CINEMA)
        self.assertEqual([row.day for row in rows], [datetime.date(2000, 5, 24)])

    def test_a_refresh_files_where_a_subscription_carries_it(self, _served):
        with patch("movies.services.served_countries", return_value={"FR"}):
            refresh_movie(self.movie, connector=a_connector())

        self.movie.refresh_from_db()
        self.assertEqual(self.movie.watch_providers, {"FR": FRANCE})

    def test_a_forced_refresh_asks_about_a_film_the_page_would_call_fresh(self, _served):
        connector = a_connector()
        with patch("movies.services.served_countries", return_value={"FR"}):
            refresh_movie(self.movie, connector=connector)
            connector.get_movie_details.reset_mock()
            # Everything the page reads is now on the row, so an ordinary
            # refresh answers from it — and the date it holds may still have
            # moved, which is the whole subject of the calendar.
            refresh_movie(self.movie, connector=connector)
            self.assertFalse(connector.get_movie_details.called)

            refresh_movie(self.movie, connector=connector, force=True)
            self.assertTrue(connector.get_movie_details.called)
