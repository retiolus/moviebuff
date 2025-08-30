from django.test import SimpleTestCase

from fedi.utils_remote import parse_remote_movie_activity


class ParseRemoteMovieActivityTests(SimpleTestCase):
    def test_parse_watched_with_rating_review(self):
        payload = {
            "object": {
                "type": "Note",
                "content": "Watched something",
                "movie": {"tmdb_id": 1},
                "rating": 4,
                "review": "Great!",
            }
        }
        parsed = parse_remote_movie_activity(payload)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["type"], "Watched")
        self.assertEqual(parsed["movie_id"], 1)
        self.assertEqual(parsed["rating"], 4)
        self.assertEqual(parsed["review"], "Great!")

    def test_parse_watchlist(self):
        payload = {
            "object": {
                "type": "Note",
                "content": "Added to watchlist",
                "movie": {"tmdb_id": 1},
            }
        }
        parsed = parse_remote_movie_activity(payload)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["type"], "AddedToWatchList")
        self.assertEqual(parsed["movie_id"], 1)

    def test_parse_invalid(self):
        self.assertIsNone(parse_remote_movie_activity({"object": {"content": "hello"}}))
