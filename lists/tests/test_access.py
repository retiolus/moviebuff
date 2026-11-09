"""Who reads, edits and manages a list, at each of the four degrees."""

from django.contrib.auth.models import AnonymousUser, User
from django.test import TestCase
from django.urls import reverse

from fedi.models import FediFollowing
from fedi.services.blocks import block, unblock
from fedi.utils_actor import ensure_activitypub_identity
from lists.forms import ShareForm
from lists.models import List, ListMember, Role, Visibility
from lists.selectors import (
    can_edit,
    can_manage,
    can_view,
    lists_editable_by,
    lists_on_profile,
    lists_shared_with,
)
from lists.services import ListError, member_share
from users.models import Restriction


def member(username):
    user = User.objects.create_user(username, password="pass-for-tests")
    ensure_activitypub_identity(user, expose=True)
    return user


class ListAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = member("owner")
        cls.follower = member("follower")
        cls.viewer = member("viewer")
        cls.editor = member("editor")
        cls.stranger = member("stranger")
        FediFollowing.objects.create(
            actor=cls.follower.fediactor,
            remote_actor_id=cls.owner.fediactor.actor_id,
            state=FediFollowing.ACCEPTED,
        )
        # A request still waiting is not a follow.
        FediFollowing.objects.create(
            actor=cls.stranger.fediactor,
            remote_actor_id=cls.owner.fediactor.actor_id,
            state=FediFollowing.PENDING,
        )
        cls.lists = {}
        for visibility in Visibility.values:
            lst = List.objects.create(owner=cls.owner, title=visibility, visibility=visibility)
            ListMember.objects.create(list=lst, user=cls.viewer, role=Role.VIEWER)
            ListMember.objects.create(list=lst, user=cls.editor, role=Role.EDITOR)
            cls.lists[visibility] = lst

    def readers(self, visibility):
        lst = self.lists[visibility]
        everyone = {
            "owner": self.owner,
            "follower": self.follower,
            "viewer": self.viewer,
            "editor": self.editor,
            "stranger": self.stranger,
            "anonymous": AnonymousUser(),
        }
        return {name for name, user in everyone.items() if can_view(lst, user)}

    def test_an_open_list_is_read_by_anyone(self):
        everyone = {"owner", "follower", "viewer", "editor", "stranger", "anonymous"}
        self.assertEqual(self.readers(Visibility.PUBLIC), everyone)
        self.assertEqual(self.readers(Visibility.UNLISTED), everyone)

    def test_a_list_for_followers_is_read_by_them_and_the_people_on_it(self):
        self.assertEqual(
            self.readers(Visibility.FOLLOWERS), {"owner", "follower", "viewer", "editor"}
        )

    def test_a_private_list_is_read_by_its_owner_and_the_people_on_it_only(self):
        self.assertEqual(self.readers(Visibility.PRIVATE), {"owner", "viewer", "editor"})

    def test_only_the_owner_and_editors_change_a_list(self):
        for lst in self.lists.values():
            with self.subTest(visibility=lst.visibility):
                self.assertTrue(can_edit(lst, self.owner))
                self.assertTrue(can_edit(lst, self.editor))
                self.assertFalse(can_edit(lst, self.viewer))
                self.assertFalse(can_edit(lst, self.follower))
                self.assertFalse(can_edit(lst, AnonymousUser()))

    def test_only_the_owner_manages_a_list(self):
        for lst in self.lists.values():
            with self.subTest(visibility=lst.visibility):
                self.assertTrue(can_manage(lst, self.owner))
                self.assertFalse(can_manage(lst, self.editor))

    def test_the_profile_shows_each_visitor_the_lists_they_may_read(self):
        # The profile asks the database what can_view asks in Python, so the two
        # are checked against each other for every visitor.
        for user in (self.owner, self.follower, self.viewer, self.stranger, AnonymousUser()):
            with self.subTest(user=str(user)):
                shown = {lst.visibility for lst in lists_on_profile(self.owner, user)}
                readable = {v for v, lst in self.lists.items() if can_view(lst, user)}
                self.assertEqual(shown, readable)

    def test_a_list_shown_to_somebody_on_it_twice_is_drawn_once(self):
        self.assertEqual(lists_on_profile(self.owner, self.editor).count(), 4)

    def test_the_lists_shared_with_somebody_and_those_they_may_add_to(self):
        self.assertEqual(lists_shared_with(self.viewer).count(), 4)
        self.assertFalse(lists_editable_by(self.viewer).exists())
        self.assertEqual(lists_editable_by(self.editor).count(), 4)
        self.assertEqual(lists_editable_by(self.owner).count(), 4)

    def test_a_block_takes_back_the_places_either_gave_the_other_until_lifted(self):
        private = self.lists[Visibility.PRIVATE]
        theirs = List.objects.create(owner=self.editor, title="x", visibility=Visibility.PRIVATE)
        ListMember.objects.create(list=theirs, user=self.owner, role=Role.EDITOR)

        block(self.owner.fediactor, self.editor.fediactor.actor_id)

        self.assertFalse(can_view(private, self.editor))
        self.assertFalse(can_edit(private, self.editor))
        self.assertFalse(lists_editable_by(self.editor).filter(owner=self.owner).exists())
        self.assertFalse(lists_shared_with(self.editor).exists())
        self.assertFalse(lists_shared_with(self.owner).exists())
        self.assertNotIn(private, lists_on_profile(self.owner, self.editor))
        self.assertTrue(can_view(private, self.viewer))

        unblock(self.owner.fediactor, self.editor.fediactor.actor_id)

        self.assertTrue(can_edit(private, self.editor))
        self.assertEqual(lists_shared_with(self.owner).get(), theirs)

    def test_nobody_is_given_a_place_across_a_block(self):
        private = self.lists[Visibility.PRIVATE]
        block(self.stranger.fediactor, self.owner.fediactor.actor_id)

        form = ShareForm({"handle": "stranger", "role": Role.VIEWER}, lst=private)

        self.assertFalse(form.is_valid())
        self.assertIn("handle", form.errors)
        with self.assertRaises(ListError):
            member_share(lst=private, user=self.stranger, role=Role.VIEWER)

    def test_a_suspended_owner_s_lists_are_read_and_edited_by_nobody_else(self):
        self.owner.userprofile.restriction = Restriction.SUSPENDED
        self.owner.userprofile.save(update_fields=["restriction"])
        public = List.objects.select_related("owner__userprofile").get(
            pk=self.lists[Visibility.PUBLIC].pk
        )

        for user in (self.follower, self.viewer, self.editor, AnonymousUser()):
            with self.subTest(user=str(user)):
                self.assertFalse(can_view(public, user))
                self.assertFalse(lists_on_profile(self.owner, user).exists())
        self.assertFalse(can_edit(public, self.editor))
        self.assertFalse(lists_shared_with(self.viewer).exists())
        self.assertFalse(lists_editable_by(self.editor).exists())
        self.assertEqual(self.client.get(reverse("list_detail", args=[public.pk])).status_code, 404)
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(reverse("list_detail", args=[public.pk])).status_code, 404)
