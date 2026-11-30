"""A server says which code it runs, as Git describes it, without anybody writing a number."""

import subprocess
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from moviebuff import version
from moviebuff.version import REPOSITORY, Version, parse, running_version, user_agent


class ParseTests(SimpleTestCase):
    def test_each_thing_git_can_say_reads_as_semver(self):
        cases = (
            ("v0.2.0", "0.2.0", f"{REPOSITORY}/releases/tag/v0.2.0"),
            ("v0.2.0-0-g4802b251", "0.2.0", f"{REPOSITORY}/releases/tag/v0.2.0"),
            ("v0.2.0-5-g4802b251", "0.2.0+5.4802b251", f"{REPOSITORY}/commit/4802b251"),
            ("v0.2.0-5-g4802b251-dirty", "0.2.0+5.4802b251.modified", None),
            ("4802b251", "0.0.0+4802b251", f"{REPOSITORY}/commit/4802b251"),
            ("4802b251-dirty", "0.0.0+4802b251.modified", None),
            ("", "unknown", None),
            (None, "unknown", None),
            ("$Format:%(describe)$", "unknown", None),
        )
        for described, shown, url in cases:
            with self.subTest(described=described):
                found = parse(described)
                self.assertEqual(str(found), shown)
                self.assertEqual(found.url, url)

    def test_only_a_clean_tag_is_a_release(self):
        self.assertTrue(parse("v0.2.0-0-g4802b251\n").is_release)
        self.assertFalse(parse("v0.2.0-0-g4802b251-dirty").is_release)
        self.assertFalse(parse("4802b251").is_release)


class RunningVersionTests(SimpleTestCase):
    def setUp(self):
        running_version.cache_clear()
        self.addCleanup(running_version.cache_clear)

    def test_asks_git_from_the_last_release_tag(self):
        described = subprocess.CompletedProcess([], 0, stdout="v0.2.0-3-gabcdef12\n")
        with patch.object(version.subprocess, "run", return_value=described) as run:
            self.assertEqual(str(running_version()), "0.2.0+3.abcdef12")
            self.assertEqual(str(running_version()), "0.2.0+3.abcdef12")
        self.assertEqual(run.call_count, 1)
        self.assertIn("v[0-9]*", run.call_args.args[0])

    def test_a_git_that_cannot_answer_is_logged_not_raised(self):
        failure = subprocess.CalledProcessError(128, ["git"])
        with (
            patch.object(version.subprocess, "run", side_effect=failure),
            self.assertLogs("moviebuff.version", "WARNING"),
        ):
            self.assertEqual(str(running_version()), "unknown")

    def test_an_archive_reads_what_git_archive_wrote(self):
        archived = self.enterContext(patch.object(version, "ARCHIVED"))
        root = self.enterContext(patch.object(version, "ROOT"))
        (root / ".git").exists.return_value = False
        archived.read_text.return_value = "v0.2.0\n"
        self.assertEqual(running_version(), Version(release="0.2.0"))


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class UserAgentTests(SimpleTestCase):
    def test_a_request_names_the_code_and_the_server_it_comes_from(self):
        with patch.object(version, "running_version", return_value=parse("v0.4.0")):
            self.assertEqual(user_agent(), "MovieBuff/0.4.0 (+https://example.com/)")

    def test_a_contact_given_takes_the_servers_place(self):
        with patch.object(version, "running_version", return_value=parse("v0.4.0")):
            self.assertEqual(user_agent("ops@example.com"), "MovieBuff/0.4.0 (ops@example.com)")


class FooterTests(TestCase):
    def test_every_page_names_its_version_and_its_source(self):
        shown = Version(release="0.2.0", commits=5, commit="4802b251")
        with patch("moviebuff.context_processors.running_version", return_value=shown):
            page = self.client.get(reverse("about"))
        self.assertContains(
            page,
            f'<a href="{REPOSITORY}/commit/4802b251">MovieBuff 0.2.0+5.4802b251</a>',
            html=True,
        )
        self.assertContains(page, f'href="{REPOSITORY}"')

    @override_settings(SOURCE_URL="https://git.example.com/me/moviebuff")
    def test_a_server_naming_its_own_code_links_to_it(self):
        shown = Version(release="0.2.0", commits=5, commit="4802b251")
        with patch("moviebuff.context_processors.running_version", return_value=shown):
            page = self.client.get(reverse("about"))

        self.assertContains(page, 'href="https://git.example.com/me/moviebuff"')
        self.assertContains(page, 'href="https://git.example.com/me/moviebuff/commit/4802b251"')
        self.assertNotContains(page, f'href="{REPOSITORY}')
