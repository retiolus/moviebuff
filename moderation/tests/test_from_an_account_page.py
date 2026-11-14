"""The way from an account's page to its moderation page, for whoever may open it."""

from urllib.parse import quote

from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediRemoteActor
from moderation.models import Capability

from .harness import a_member, a_role, staff

CAROL = "https://peer.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ModerateThisAccountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bob = a_member("bob")
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")
        cls.members_mod = staff("mm", a_role("Members", 10, Capability.MANAGE_USERS))
        cls.servers_mod = staff("sm", a_role("Servers", 10, Capability.MANAGE_FEDERATION))
        cls.member_page = reverse("actor", args=["bob"])
        cls.peer_page = reverse("remote_profile", args=["peer.example", "carol"])
        cls.member_file = reverse("moderation_local_account", args=["bob"])
        cls.peer_file = f"{reverse('moderation_remote_account')}?id={quote(CAROL, safe='')}"

    def test_a_member_s_page_leads_whoever_moderates_members_to_their_file(self):
        self.client.force_login(self.members_mod)

        self.assertContains(self.client.get(self.member_page), self.member_file)

    def test_a_peer_s_page_leads_whoever_moderates_other_servers_to_its_file(self):
        self.client.force_login(self.servers_mod)

        self.assertContains(self.client.get(self.peer_page), self.peer_file)

    def test_the_link_is_offered_only_where_its_page_would_open(self):
        for viewer, page, file in (
            (self.servers_mod, self.member_page, self.member_file),
            (self.members_mod, self.peer_page, reverse("moderation_remote_account")),
            (a_member("eve"), self.member_page, self.member_file),
        ):
            with self.subTest(viewer=viewer.username, page=page):
                self.client.force_login(viewer)

                self.assertNotContains(self.client.get(page), file)
