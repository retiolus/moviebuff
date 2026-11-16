"""What stands in for the picture of an account that has none."""

import re

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from moviebuff.avatars import stand_in_for

MOVIEBUFF = "/static/img/avatar-default.png"
FEDIVERSE = "/static/img/avatar-fediverse.svg"


class Unasked:
    """A set of servers that fails the test if it is looked into."""

    def __contains__(self, host):
        raise AssertionError(f"looked up {host} for an account of ours")


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class StandInTests(SimpleTestCase):
    def test_each_account_wears_the_mark_of_the_software_its_server_runs(self):
        hosts = {"films.example"}
        for handle, expected in (
            ("@alice", MOVIEBUFF),
            # How the account search spells one of ours.
            ("@alice@example.com", MOVIEBUFF),
            ("@ellen@films.example", MOVIEBUFF),
            ("@carol@peer.example", FEDIVERSE),
            # An account named by its address, for want of a name to write.
            ("https://peer.example/users/x", FEDIVERSE),
            ("https://films.example/users/x", MOVIEBUFF),
            # One whose address held no name either: its server alone.
            ("peer.example", FEDIVERSE),
        ):
            with self.subTest(handle=handle):
                self.assertEqual(stand_in_for(handle, hosts), expected)

    def test_an_account_of_ours_never_asks_which_servers_run_moviebuff(self):
        self.assertEqual(stand_in_for("@alice", Unasked()), MOVIEBUFF)
        self.assertEqual(stand_in_for("@alice@example.com", Unasked()), MOVIEBUFF)

    def test_a_page_that_could_not_say_counts_every_other_server_as_elsewhere(self):
        # A template rendered without the request has no list to read.
        self.assertEqual(stand_in_for("@ellen@films.example", ""), FEDIVERSE)


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class PictureThatDoesNotLoadTests(SimpleTestCase):
    def draw(self, src, of, hosts=frozenset()):
        return render_to_string(
            "moviebuff/components/avatar.html",
            {"src": src, "of": of, "size": 32, "MOVIEBUFF_HOSTS": hosts},
        )

    def test_a_picture_carries_the_mark_that_stands_in_if_it_never_arrives(self):
        # Without asking which servers run MovieBuff: a page of pictures would
        # pay for it, against the rare one that fails.
        drawn = self.draw("https://gravatar.example/a.png", "@carol@peer.example", Unasked())
        self.assertIn('src="https://gravatar.example/a.png"', drawn)
        self.assertIn(f'data-stand-in="{FEDIVERSE}"', drawn)

    def test_the_stand_in_itself_has_nothing_to_fall_back_on(self):
        drawn = self.draw("", "@alice")
        self.assertIn(f'src="{MOVIEBUFF}"', drawn)
        self.assertNotIn("data-stand-in", drawn)


class TopBarTests(TestCase):
    """The face in the top bar is where a member looks for their own account."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def face(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("actor", args=["alice"])).content.decode()
        summary = re.search(r"app-account-menu.*?<summary.*?</summary>", page, re.DOTALL)
        self.assertIsNotNone(summary)
        return summary.group(0), page

    def test_a_member_without_a_picture_sees_a_person_not_the_mark(self):
        summary, page = self.face()

        self.assertIn("bi-person-circle", summary)
        self.assertNotIn(MOVIEBUFF, summary)
        # The mark still stands in for them everywhere else, as others see it.
        self.assertIn(MOVIEBUFF, page)

    def test_a_member_with_a_picture_sees_it(self):
        profile = self.user.userprofile
        profile.avatar_url = "https://example.com/alice.png"
        profile.save()

        summary, _ = self.face()

        self.assertIn("https://example.com/alice.png", summary)
        self.assertNotIn("bi-person-circle", summary)
