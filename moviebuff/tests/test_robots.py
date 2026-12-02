"""What the server asks of crawlers."""

from django.test import TestCase


class RobotsTests(TestCase):
    def test_ai_crawlers_are_kept_off_and_every_crawler_off_the_endless_pages(self):
        response = self.client.get("/robots.txt")

        self.assertEqual(response["Content-Type"], "text/plain")
        body = response.content.decode()
        ai = body.split("User-agent: *", 1)[0]
        self.assertIn("User-agent: GPTBot", ai)
        self.assertIn("Disallow: /\n", ai)
        rest = body.split("User-agent: *", 1)[1]
        for path in ("/people/", "/movies/search/tmdb/", "/tv/tmdb/", "/users/*/remote-follow"):
            self.assertIn(f"Disallow: {path}", rest)
