"""What a report reads of a stranger's markup is parsed under a waiting page, so only so much is.

The report form strips the content and the warning of each of an account's latest
posts while the member waits, and a web worker gives up after 30 seconds.
"""

import time
from unittest.mock import patch

import bleach
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediReport
from fedi.services.reports import file_report, take_report
from fedi.tests.test_peer_markup_bound import MAL, MOST_PARSED, MOVIE, stored_by_a_stranger

# One tag of distinct attributes, under what one activity may weigh when fetched.
ONE_TAG_OF_NOTHING_BUT_ATTRIBUTES = ("<a " + " ".join(f"a{n}=1" for n in range(40_000)))[
    :231_892
] + ">"
NOTE = "https://mal.example/notes/1"
# Far under the worker's 30 seconds, and far over what the cut leaves to parse.
SECONDS_TO_SPARE = 10


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AReportParsesABoundedNoteTests(TestCase):
    def setUp(self):
        cache.clear()
        self.alice = get_user_model().objects.create_user("alice", password="pwd")
        self.alice.userprofile.fedi_enabled = True
        self.alice.userprofile.save()

    def assert_parsed_only_what_is_within_reach(self, cleaned):
        self.assertTrue(cleaned.call_args_list, "nothing was parsed")
        self.assertLessEqual(max(len(call.args[0]) for call in cleaned.call_args_list), MOST_PARSED)

    def test_the_form_parses_only_bounded_markup_and_answers_with_time_to_spare(self):
        for number in range(3):
            stored_by_a_stranger(
                f"{NOTE}{number}",
                ONE_TAG_OF_NOTHING_BUT_ATTRIBUTES,
                MOVIE,
                summary=ONE_TAG_OF_NOTHING_BUT_ATTRIBUTES,
            )
        self.client.force_login(self.alice)

        began = time.monotonic()
        with patch("fedi.utils.bleach.clean", wraps=bleach.clean) as cleaned:
            page = self.client.get(reverse("report_account"), {"account": MAL})
        took = time.monotonic() - began

        self.assertEqual(len(page.context["offered"]), 3)
        self.assert_parsed_only_what_is_within_reach(cleaned)
        self.assertLess(took, SECONDS_TO_SPARE)

    def test_the_copy_a_report_keeps_parses_only_bounded_markup(self):
        picture = {
            "type": "Image",
            "url": "https://mal.example/a.png",
            "name": ONE_TAG_OF_NOTHING_BUT_ATTRIBUTES,
        }
        stored_by_a_stranger(
            NOTE,
            "<p>Words</p>",
            MOVIE,
            summary=ONE_TAG_OF_NOTHING_BUT_ATTRIBUTES,
            attachment=[picture],
        )

        with patch("fedi.utils.bleach.clean", wraps=bleach.clean) as cleaned:
            report = file_report(reporter=self.alice, account=MAL, posts=[NOTE])

        self.assertEqual(report.snapshots.get().content, "<p>Words</p>")
        self.assert_parsed_only_what_is_within_reach(cleaned)

    def test_the_words_of_a_flag_are_parsed_only_so_far(self):
        flag = {
            "id": "https://mal.example/flags/1",
            "type": "Flag",
            "content": ONE_TAG_OF_NOTHING_BUT_ATTRIBUTES,
            "object": [self.alice.fediactor.actor_id],
        }

        with patch("fedi.utils.bleach.clean", wraps=bleach.clean) as cleaned:
            take_report(flag, MAL)

        self.assertTrue(FediReport.objects.filter(ap_id=flag["id"]).exists())
        self.assert_parsed_only_what_is_within_reach(cleaned)
