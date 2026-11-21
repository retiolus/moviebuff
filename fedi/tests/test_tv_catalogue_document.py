"""What a catalogue peer reads off a show, a season and an episode served here.

The documents these pages answer with are the only thing another catalogue ever
sees of a series: it fetches one, decides what the subject is, and files what the
member said against whatever it already holds. Two habits of that reader are what
this module pins, both learned against a live NeoDB instance rather than guessed.

It keeps an address only when the address names the same *kind* of thing as the
document carrying it — so a series' address on a season's document is dropped,
and a season that carried nothing else had no identity left at all. And it copies
metadata key by key, with no translation between naming conventions, so a title
under a name it does not know is a title it does not have.

The series level has always worked and is pinned here so it stays that way: the
season and episode addresses are added beside the series', never in place of it.
"""

from unittest.mock import patch

from django.test import TestCase, override_settings

from fedi.services.tv import subject_from_catalogue_object, tv_ap_object
from moviebuff.catalogues import SOURCE_TMDB, SOURCE_WIKIDATA
from tv.models import TvEpisode, TvSeason, TvShow


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class WhatTheDocumentCarriesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(
            tmdb_id=37854, title="One Piece", overview="Pirates set sail."
        )
        cls.season = TvSeason.objects.create(
            show=cls.show,
            season_number=23,
            name="Elbaph",
            episode_count=26,
            overview="Giants.",
        )
        cls.episode = TvEpisode.objects.create(
            season=cls.season, episode_number=1156, tmdb_episode_id=1, name="A Tick"
        )

    def urls_of(self, subject, level):
        return [r["url"] for r in tv_ap_object(subject, level)["external_resources"]]

    def test_a_season_names_the_season_at_the_catalogue_not_just_the_series(self):
        self.assertIn(
            "https://www.themoviedb.org/tv/37854/season/23", self.urls_of(self.season, "season")
        )

    def test_an_episode_names_the_episode(self):
        self.assertIn(
            "https://www.themoviedb.org/tv/37854/season/23/episode/1156",
            self.urls_of(self.episode, "episode"),
        )

    def test_the_series_own_addresses_are_kept_beside_it(self):
        # Added, not substituted: a peer that reads the series off a season's
        # document goes on reading it, and only the reader that wants the season
        # itself gains anything.
        urls = self.urls_of(self.season, "season")
        self.assertIn("https://www.themoviedb.org/tv/37854", urls)

    def test_the_subjects_own_address_leads(self):
        # Order is the one thing this document says about which address matters:
        # the one naming this very subject, then the ones naming what it sits in.
        self.assertEqual(
            self.urls_of(self.season, "season")[0],
            "https://www.themoviedb.org/tv/37854/season/23",
        )

    def test_a_show_adds_nothing_of_its_own(self):
        # A series has no address below itself to add. Its own have always named
        # it, which is why a series was matched from the start and a season never.
        self.assertEqual(self.urls_of(self.show, "show"), ["https://www.themoviedb.org/tv/37854"])

    def test_an_episode_does_not_carry_the_series_imdb_number(self):
        # IMDb numbers a series and an episode in one sequence, and a catalogue
        # accepts an IMDb address on an episode. Left in, every episode of the
        # series would claim the series' number — and they would all collapse
        # onto whichever of them that catalogue saw first.
        self.show.external_ids.create(provider="imdb", value="tt0388629", source=SOURCE_TMDB)

        urls = self.urls_of(self.episode, "episode")

        self.assertNotIn("https://www.imdb.com/title/tt0388629/", urls)

    def test_neither_a_season_nor_an_episode_carries_the_series_wikidata_item(self):
        # A catalogue takes a Wikidata item on either, and ranks it among the ids
        # that speak for a thing: every season, or every episode, would be filed
        # as the series itself.
        self.show.external_ids.create(provider="wikidata", value="Q673", source=SOURCE_WIKIDATA)
        item = "https://www.wikidata.org/wiki/Q673"

        self.assertIn(item, self.urls_of(self.show, "show"))
        for subject, level in ((self.season, "season"), (self.episode, "episode")):
            with self.subTest(level=level):
                self.assertNotIn(item, self.urls_of(subject, level))

    def test_a_season_keeps_it_though(self):
        # No catalogue takes an IMDb address for a season, and the series' ids are
        # what says which series the season belongs to.
        self.show.external_ids.create(provider="imdb", value="tt0388629", source=SOURCE_TMDB)

        self.assertIn("https://www.imdb.com/title/tt0388629/", self.urls_of(self.season, "season"))

    def test_an_episode_still_names_the_series_where_it_is_unambiguous(self):
        self.assertIn("https://www.themoviedb.org/tv/37854", self.urls_of(self.episode, "episode"))

    def test_a_show_the_catalogue_does_not_hold_names_no_season_address(self):
        # Half an address is not an address: without the series' number there is
        # nothing to hang the season's on, and a guess would resolve to nothing.
        orphan = TvShow.objects.create(tmdb_id=None, title="Off-catalogue")
        season = TvSeason.objects.create(show=orphan, season_number=1)

        self.assertEqual(self.urls_of(season, "season"), [])


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class BothSpellingsTests(TestCase):
    """The numbers and the title, written the way each reader expects them."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Severance", overview="Work.")
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=2, name="Cold Harbor", episode_count=10
        )
        cls.episode = TvEpisode.objects.create(
            season=cls.season, episode_number=7, tmdb_episode_id=2, name="Chikhai Bardo"
        )

    def test_every_level_says_it_is_television_in_a_catalogues_own_words(self):
        # NeoDB refuses a document without ``category`` as no catalogue item at all.
        for subject, level in (
            (self.show, "show"),
            (self.season, "season"),
            (self.episode, "episode"),
        ):
            with self.subTest(level=level):
                self.assertEqual(tv_ap_object(subject, level)["category"], "tv")

    def test_a_season_writes_its_number_both_ways(self):
        obj = tv_ap_object(self.season, "season")

        self.assertEqual(obj["seasonNumber"], 2)
        self.assertEqual(obj["season_number"], 2)

    def test_an_episode_writes_both_of_its_numbers_both_ways(self):
        obj = tv_ap_object(self.episode, "episode")

        self.assertEqual((obj["seasonNumber"], obj["episodeNumber"]), (2, 7))
        self.assertEqual((obj["season_number"], obj["episode_number"]), (2, 7))

    def test_a_show_writes_no_season_number_under_either_spelling(self):
        obj = tv_ap_object(self.show, "show")

        self.assertNotIn("seasonNumber", obj)
        self.assertNotIn("season_number", obj)

    def test_a_season_says_how_many_episodes_it_holds(self):
        self.assertEqual(tv_ap_object(self.season, "season")["episode_count"], 10)

    def test_a_season_of_unknown_length_claims_none(self):
        # Zero is not an answer to "how many"; saying nothing is.
        short = TvSeason.objects.create(show=self.show, season_number=3, episode_count=0)

        self.assertNotIn("episode_count", tv_ap_object(short, "season"))

    def test_the_title_travels_labelled_with_its_language(self):
        # The plain name is kept for readers that want a sentence; the labelled
        # list is the only one a catalogue copies onto the thing it stores.
        obj = tv_ap_object(self.show, "show")

        self.assertEqual(obj["name"], "Severance")
        self.assertEqual(obj["localized_title"], [{"lang": "en", "text": "Severance"}])

    def test_an_episode_also_carries_the_plain_title_and_blurb(self):
        # The one level whose reader replaces its parent's list of fields to copy
        # rather than extending it, and asks for a plain title and brief.
        told = TvEpisode.objects.create(
            season=self.season,
            episode_number=8,
            tmdb_episode_id=9,
            name="Sweet Vitriol",
            overview="Harmony goes to Salt's Neck.",
        )

        obj = tv_ap_object(told, "episode")

        self.assertEqual(obj["title"], obj["localized_title"][0]["text"])
        self.assertEqual(obj["brief"], obj["summary"])

    def test_nothing_written_about_an_episode_means_no_blurb_either(self):
        obj = tv_ap_object(self.episode, "episode")

        self.assertNotIn("brief", obj)
        self.assertIn("title", obj)

    def test_a_catalogue_is_given_the_subjects_own_title_not_the_whole_label(self):
        # A catalogue composes the rest itself, from the numbers travelling
        # beside the title: it writes a season as "{show} Season {n}" and an
        # episode as "{season} E{n}". Handed the label, it composes on top of it,
        # and an episode already spelling out S02E07 comes out with another E7
        # hung off the end. The label goes on speaking for itself in ``name``.
        season = tv_ap_object(self.season, "season")
        episode = tv_ap_object(self.episode, "episode")

        self.assertEqual(season["name"], "Severance — Cold Harbor")
        self.assertEqual(season["localized_title"], [{"lang": "en", "text": "Cold Harbor"}])
        self.assertEqual(episode["name"], "Severance S02E07 — Chikhai Bardo")
        self.assertEqual(episode["title"], "Chikhai Bardo")

    def test_a_season_nobody_named_falls_back_to_its_number(self):
        bare = TvSeason.objects.create(show=self.show, season_number=5)

        self.assertEqual(
            tv_ap_object(bare, "season")["localized_title"],
            [{"lang": "en", "text": "Season 5"}],
        )

    def test_the_summary_travels_labelled_too(self):
        obj = tv_ap_object(self.show, "show")

        self.assertEqual(obj["summary"], "Work.")
        self.assertEqual(obj["localized_description"], [{"lang": "en", "text": "Work."}])

    def test_a_subject_with_nothing_written_about_it_claims_no_description(self):
        bare = TvShow.objects.create(tmdb_id=2, title="Untold")

        obj = tv_ap_object(bare, "show")

        self.assertNotIn("summary", obj)
        self.assertNotIn("localized_description", obj)

    def test_every_term_the_document_uses_is_either_declared_or_plain(self):
        # A term nobody declared and ActivityStreams does not define is one a
        # strict reader is entitled to drop on the floor. Checked on the episode,
        # which carries every field any of the three levels can.
        show = TvShow.objects.create(
            tmdb_id=3, title="Shown", overview="Told.", tmdb_poster_path="/p.jpg"
        )
        season = TvSeason.objects.create(show=show, season_number=1, episode_count=6)
        episode = TvEpisode.objects.create(
            season=season, episode_number=1, tmdb_episode_id=3, overview="Aired."
        )
        activitystreams = {"id", "url", "type", "name", "summary", "image", "partOf"}

        obj = tv_ap_object(episode, "episode")
        declared = set(obj["@context"][1])

        loose = {k for k in obj if not k.startswith("@") and k not in declared}
        self.assertEqual(loose - activitystreams, set(), "an undeclared term crept in")
        # And the document really does exercise the whole vocabulary, or the
        # check above passes by carrying nothing.
        self.assertTrue({"summary", "image", "partOf"} <= loose)


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class ASeasonThatNamesNoSeasonTests(TestCase):
    """A document typed TVSeason that says nothing about which season it is.

    Every MovieBuff server running the code that came before this one serves
    exactly that: the number was written ``seasonNumber``, and the reader looks
    for ``season_number``. Reading one did not merely fail. The reader went on to
    the fetching branch, asked the catalogue for the season numbered ``None``,
    was handed something anyway, and tried to store it — where the column refuses
    a null and the request died with an IntegrityError. Reproduced across two
    live servers before the fix: pasting a production season link into another
    instance's search box answered 500, and pasting a show link answered 302.

    Note what these tests have to do to be worth anything. The obvious version —
    call the reader, assert ``None`` — passes with the guard taken back out,
    because a test runner has no catalogue key, so the fetch returns nothing and
    the crash never gets a chance to happen. The failure only exists where the
    catalogue answers, so the catalogue is made to answer here.
    """

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")

    def a_peers_document(self, **overrides):
        doc = {
            "type": "TVSeason",
            "id": "https://peer.example/tv/show/1/season/1/",
            "external_resources": [{"url": "https://www.themoviedb.org/tv/95396"}],
        }
        doc.update(overrides)
        return doc

    def answering_catalogue(self):
        """Stand in for a catalogue that hands back a season whatever it was asked."""
        return patch(
            "tv.services.catalogue._fetch",
            return_value={
                "name": "Specials",
                "overview": "",
                "air_date": "1999-12-15",
                "episodes": [],
            },
        )

    def test_reading_it_does_not_bring_the_request_down(self):
        with self.answering_catalogue():
            self.assertIsNone(subject_from_catalogue_object(self.a_peers_document()))

    def test_no_half_made_season_is_left_behind(self):
        with self.answering_catalogue():
            subject_from_catalogue_object(self.a_peers_document())

        self.assertEqual(TvSeason.objects.count(), 0)

    def test_the_catalogue_is_never_asked_for_a_season_with_no_number(self):
        # The invariant under the crash: a missing number must not reach the
        # branch that creates rows. Asserted on the call itself, so it holds
        # whatever the catalogue would have answered.
        with patch("tv.services.catalogue.ensure_season") as ensure:
            subject_from_catalogue_object(self.a_peers_document())

        ensure.assert_not_called()

    def test_it_does_not_answer_with_the_series(self):
        # The tempting near-miss. Filing a season's entry against the whole series
        # would have the member saying something they did not say.
        with self.answering_catalogue():
            self.assertNotEqual(subject_from_catalogue_object(self.a_peers_document()), self.show)

    def test_a_document_that_does_name_its_season_still_resolves(self):
        # The guard turns away the nameless, not the named.
        season = TvSeason.objects.create(show=self.show, season_number=1)

        with patch("tv.services.catalogue.ensure_season", return_value=season) as ensure:
            found = subject_from_catalogue_object(self.a_peers_document(season_number=1))

        ensure.assert_called_once()
        self.assertEqual(found, season)

    def test_season_zero_is_a_season_like_any_other(self):
        # Specials are numbered nought, and nought is falsy: a guard written
        # "if not season_number" would have thrown them away with the missing.
        specials = TvSeason.objects.create(show=self.show, season_number=0)

        with patch("tv.services.catalogue.ensure_season", return_value=specials):
            found = subject_from_catalogue_object(self.a_peers_document(season_number=0))

        self.assertEqual(found, specials)
