"""Reading a MyAnimeList export, and the two things its file leaves unsaid.

Most entries carry no date at all — 194 of the 206 in the export this was
written against — and every entry is an "anime" whether it ran once or for
twelve episodes. Both are pinned down here, because both decide what the import
can honestly claim.
"""

import gzip
import io

from django.test import SimpleTestCase

from connectors.myanimelist_export import read_export

DOCUMENT = """<?xml version="1.0" encoding="UTF-8" ?>
<myanimelist>
  <myinfo><user_id>1</user_id><user_name>member</user_name></myinfo>
  <anime>
    <series_animedb_id>41457</series_animedb_id>
    <series_title><![CDATA[86]]></series_title>
    <series_type>TV</series_type>
    <series_episodes>11</series_episodes>
    <my_watched_episodes>11</my_watched_episodes>
    <my_start_date>0000-00-00</my_start_date>
    <my_finish_date>0000-00-00</my_finish_date>
    <my_score>9</my_score>
    <my_status>Completed</my_status>
    <my_comments><![CDATA[Bleak and beautiful.]]></my_comments>
    <my_times_watched>1</my_times_watched>
    <my_tags><![CDATA[mecha, war]]></my_tags>
  </anime>
  <anime>
    <series_animedb_id>199</series_animedb_id>
    <series_title><![CDATA[Spirited Away]]></series_title>
    <series_type>Movie</series_type>
    <series_episodes>1</series_episodes>
    <my_watched_episodes>1</my_watched_episodes>
    <my_finish_date>2025-06-03</my_finish_date>
    <my_score>0</my_score>
    <my_status>Plan to Watch</my_status>
  </anime>
  <anime>
    <series_animedb_id>21</series_animedb_id>
    <series_title><![CDATA[One Piece]]></series_title>
    <series_type>TV</series_type>
    <series_episodes>0</series_episodes>
    <my_watched_episodes>412</my_watched_episodes>
    <my_score>7</my_score>
    <my_status>On-Hold</my_status>
  </anime>
</myanimelist>
"""


class MyAnimeListExportTests(SimpleTestCase):
    def test_reads_every_entry(self):
        entries = read_export(io.BytesIO(DOCUMENT.encode()))

        self.assertEqual([e.mal_id for e in entries], [41457, 199, 21])

    def test_reads_the_same_document_gzipped(self):
        entries = read_export(io.BytesIO(gzip.compress(DOCUMENT.encode())))

        self.assertEqual(entries[0].title, "86")

    def test_a_date_the_list_does_not_have_reads_as_none(self):
        first, second, _ = read_export(io.BytesIO(DOCUMENT.encode()))

        self.assertEqual(first.finish_date, "")
        self.assertEqual(second.finish_date, "2025-06-03")

    def test_tells_a_film_from_a_series(self):
        series, film, _ = read_export(io.BytesIO(DOCUMENT.encode()))

        self.assertFalse(series.is_movie)
        self.assertTrue(film.is_movie)

    def test_reads_a_standing_this_project_has_a_shelf_for(self):
        completed, planned, on_hold = read_export(io.BytesIO(DOCUMENT.encode()))

        self.assertEqual(completed.shelf, "watched")
        self.assertEqual(planned.shelf, "watchlist")
        # Stopped for now is neither dropped nor being watched, and this project
        # has no word for it — so the import leaves the standing to the member.
        self.assertEqual(on_hold.shelf, "")

    def test_reads_what_the_member_wrote_and_scored(self):
        first = read_export(io.BytesIO(DOCUMENT.encode()))[0]

        self.assertEqual(first.score, 9)
        self.assertEqual(first.comments, "Bleak and beautiful.")
        self.assertEqual(first.tags, ("mecha", "war"))
        self.assertEqual(first.watched_episodes, 11)

    def test_something_that_is_not_an_export_is_refused(self):
        self.assertIsNone(read_export(io.BytesIO(b"<html><body>no</body></html>")))
        self.assertIsNone(read_export(io.BytesIO(b"not xml at all")))

    def test_an_entry_with_no_number_names_nothing_and_is_dropped(self):
        document = "<myanimelist><anime><series_title>X</series_title></anime></myanimelist>"

        self.assertEqual(read_export(io.BytesIO(document.encode())), [])
