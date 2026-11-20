"""Reading the official repository on Codeberg: what is believed of its answers."""

import json
from unittest.mock import patch

from django.test import SimpleTestCase

from connectors import codeberg_releases as codeberg
from connectors._http import Answer

REPOSITORY = codeberg.Repository.at("https://codeberg.org/retiolus/moviebuff")


def answered(status=200, body=b"", kind="application/json"):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return Answer(status, {"Content-Type": kind}, raw)


def text(body: bytes, status=200, kind="text/plain; charset=utf-8"):
    return answered(status, body, kind)


TOO_DEEP = b"[" * 200_000


class RepositoryTests(SimpleTestCase):
    def test_its_api_is_on_the_same_host(self):
        self.assertEqual(REPOSITORY.api, "https://codeberg.org/api/v1/repos/retiolus/moviebuff")

    def test_only_an_https_address_of_one_repository_is_taken(self):
        for address in (
            "http://codeberg.org/retiolus/moviebuff",
            "https://codeberg.org/retiolus",
            "https://codeberg.org/retiolus/moviebuff/src",
            "file:///etc/passwd",
        ):
            with self.subTest(address=address), self.assertRaises(ValueError):
                codeberg.Repository.at(address)


class ReleaseTagsTests(SimpleTestCase):
    def read_tags(self, answer):
        if not isinstance(answer, Answer):
            answer = None if answer is None else answered(body=answer)
        with patch.object(codeberg, "fetch", return_value=answer) as asked:
            return codeberg.release_tags(REPOSITORY), asked

    def test_only_tags_named_as_releases_are_kept_with_their_commit(self):
        found, asked = self.read_tags(
            [
                {"name": "v0.1.1", "commit": {"sha": "ab70b77bae73"}},
                {"name": "v0.2.0-rc1", "commit": {"sha": "cc"}},
                {"name": "latest", "commit": {"sha": "dd00"}},
                {"name": "v01.2.3", "commit": {"sha": "ee00"}},
                {"name": "v0.3.0", "commit": {"sha": "not hex"}},
                {"name": "v0.4.0"},
                "v0.5.0",
                {"name": ["v0.6.0"]},
            ]
        )

        self.assertEqual(found, {"0.1.1": "ab70b77bae73"})
        self.assertEqual(
            asked.call_args.args[1],
            "https://codeberg.org/api/v1/repos/retiolus/moviebuff/tags?limit=50",
        )
        self.assertEqual(asked.call_args.kwargs["max_bytes"], codeberg.TAGS_MAX_BYTES)

    def test_anything_but_a_list_is_no_answer(self):
        for answer in (
            None,
            {"message": "rate limited"},
            "v0.1.1",
            answered(403, []),
            answered(body=TOO_DEEP),
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self.read_tags(answer)[0])


class OnMainTests(SimpleTestCase):
    def on_main(self, answer, commit="4802b251"):
        with patch.object(codeberg, "fetch", return_value=answer) as asked:
            return codeberg.on_main(REPOSITORY, commit), asked

    def test_a_commit_main_holds_nothing_beyond_is_on_main(self):
        found, asked = self.on_main(answered(body={"total_commits": 0, "commits": []}))

        self.assertTrue(found)
        self.assertEqual(
            asked.call_args.args[1],
            "https://codeberg.org/api/v1/repos/retiolus/moviebuff/compare/main...4802b251",
        )
        self.assertEqual(asked.call_args.kwargs["max_bytes"], codeberg.COMPARE_MAX_BYTES)

    def test_a_branch_or_a_fork_s_pull_request_ahead_of_main_is_not(self):
        self.assertFalse(self.on_main(answered(body={"total_commits": 3, "commits": []}))[0])

    def test_a_commit_the_repository_never_saw_is_not(self):
        self.assertFalse(self.on_main(answered(404, {"message": "x"}))[0])

    def test_anything_else_says_nothing(self):
        for answer in (
            None,
            answered(500),
            answered(301),
            answered(body=b"not json"),
            answered(body=["a list"]),
            answered(body={"commits": []}),
            answered(body={"total_commits": "0"}),
            answered(body={"total_commits": False}),
            answered(body={"total_commits": -1}),
            answered(body=TOO_DEEP),
        ):
            with self.subTest(answer=answer):
                self.assertIsNone(self.on_main(answer)[0])

    def test_a_name_that_is_no_commit_is_never_sent(self):
        found, asked = self.on_main(answered(), commit="../../admin")

        self.assertFalse(found)
        asked.assert_not_called()


class ChangelogTests(SimpleTestCase):
    def test_it_is_read_at_the_release_tag_through_the_api(self):
        with patch.object(codeberg, "fetch", return_value=text(b"## 0.2.0\n")) as asked:
            read = codeberg.changelog_at(REPOSITORY, "0.2.0")

        self.assertEqual(read, "## 0.2.0\n")
        self.assertEqual(
            asked.call_args.args[1],
            "https://codeberg.org/api/v1/repos/retiolus/moviebuff/raw/CHANGELOG.md?ref=v0.2.0",
        )

    def test_markdown_served_as_markdown_is_read_too(self):
        with patch.object(
            codeberg, "fetch", return_value=text(b"## 0.2.0\n", kind="text/markdown")
        ):
            self.assertEqual(codeberg.changelog_at(REPOSITORY, "0.2.0"), "## 0.2.0\n")

    def test_a_release_without_the_file_has_an_empty_changelog(self):
        with patch.object(codeberg, "fetch", return_value=text(b"Not found", status=404)):
            self.assertEqual(codeberg.changelog_at(REPOSITORY, "0.2.0"), "")

    def test_a_refusal_a_page_or_bytes_that_are_not_text_are_no_changelog(self):
        for answer in (
            None,
            text(b"", status=500),
            text(b"<html>checking your browser</html>", kind="text/html"),
            text(b"\xff\xfe\x00"),
        ):
            with self.subTest(answer=answer), patch.object(codeberg, "fetch", return_value=answer):
                self.assertIsNone(codeberg.changelog_at(REPOSITORY, "0.2.0"))

    def test_each_version_lists_its_headings(self):
        found = codeberg.sections(
            "# Changelog\n\n## Unreleased\n\n### Security\n\n"
            "## 0.2.0 — 2026-11-20\n\n### Fixed\n\n- a\n\n###  Security  \n\n- b\n\n"
            "## [0.1.1] - 2026-11-12\n\n### Added\n\n"
            "## v0.1.0\n\nProse, then\n#### Not a section heading\n"
        )

        self.assertEqual(
            found, {"0.2.0": {"fixed", "security"}, "0.1.1": {"added"}, "0.1.0": set()}
        )
