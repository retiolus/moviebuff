"""TMDB's key travels in the address, so an error raised reading TMDB must not carry it."""

import logging
import traceback
from unittest.mock import patch

import requests
from django.test import SimpleTestCase

from connectors.tmdb_connector import TMDbConnector

KEY = "SEKRETKEY"


def answering(status):
    """A TMDB answering ``status``, the way ``requests`` hands an answer back."""

    def send(request, **_kwargs):
        response = requests.Response()
        response.status_code = status
        response.url = request.url
        response.request = request
        response._content = b"not json"
        return response

    return send


def refusing(request, **_kwargs):
    """A TMDB refusing the connection, chained the way ``requests`` chains urllib3."""
    try:
        raise OSError(f"Max retries exceeded with url: {request.path_url}")
    except OSError as cause:
        raise requests.ConnectionError(cause, request=request) from cause


def timing_out(request, **_kwargs):
    raise requests.Timeout(f"Read timed out: {request.url}", request=request)


READS = {
    "search_movie": ("query",),
    "get_movie_details": (1,),
    "find_movie_by_imdb": ("tt1",),
    "find_tmdb_id": ("tt1", "imdb_id", True),
    "find_episode": ("tt1", "imdb_id"),
    "search_tv": ("query",),
    "search_page": ("movie", "query"),
    "get_person": (1,),
    "get_tv_details": (1,),
    "get_tv_season_details": (1, 1),
    "get_tv_episode_details": (1, 1, 1),
    "get_tv_episode_groups": (1,),
    "get_tv_episode_group": ("group",),
}


class TmdbErrorsCarryNoKeyTests(SimpleTestCase):
    def raised_by(self, method, args, send):
        connector = TMDbConnector(api_key=KEY)
        with (
            patch("requests.adapters.HTTPAdapter.send", side_effect=send),
            self.assertRaises(requests.RequestException) as raised,
        ):
            getattr(connector, method)(*args)
        return raised.exception

    def test_this_table_names_every_read_the_connector_has(self):
        reads = {name for name in vars(TMDbConnector) if not name.startswith("_")}
        self.assertEqual(reads, set(READS))

    def test_no_read_lets_the_key_out_however_it_fails(self):
        for method, args in READS.items():
            for send in (answering(500), answering(401), answering(404), refusing, timing_out):
                with self.subTest(method=method, send=send.__name__):
                    error = self.raised_by(method, args, send)
                    told = "".join(traceback.format_exception(error))
                    self.assertNotIn(KEY, told)
                    self.assertNotIn(KEY, str(error))
                    self.assertNotIn(KEY, repr(error))
                    self.assertIsNone(error.__cause__)
                    self.assertIsNone(error.__context__)
                    self.assertIsNone(error.request)
                    self.assertIsNone(getattr(error.response, "url", None))

    def test_callers_still_read_what_kind_of_failure_it_was(self):
        missing = self.raised_by("get_movie_details", (1,), answering(404))
        self.assertIsInstance(missing, requests.HTTPError)
        self.assertEqual(missing.response.status_code, 404)
        self.assertIn("404", str(missing))

        refused = self.raised_by("get_movie_details", (1,), refusing)
        self.assertIsInstance(refused, requests.ConnectionError)
        self.assertIsNone(refused.response)

    def test_an_answer_that_is_not_json_is_still_a_failed_read_with_no_key(self):
        error = self.raised_by("get_movie_details", (1,), answering(200))
        self.assertIsInstance(error, ValueError)
        self.assertNotIn(KEY, "".join(traceback.format_exception(error)))

    def test_a_worker_logging_at_debug_does_not_write_the_address_down(self):
        self.assertFalse(logging.getLogger("urllib3.connectionpool").isEnabledFor(logging.DEBUG))
