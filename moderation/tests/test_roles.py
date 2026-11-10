"""The rule of rank: what somebody managing roles may make, change and hand out."""

from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase

from moderation.access import capabilities_of
from moderation.models import Capability, ModerationAction, Role, StaffMember
from moderation.services.roles import (
    RoleRefused,
    role_create,
    role_delete,
    role_grant,
    role_revoke,
    role_update,
)

from .harness import a_member, a_role, a_role_manager, a_superuser, staff


class MakingRolesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.boss = a_role_manager(position=50)

    def test_a_role_below_ones_own_is_made_and_logged(self):
        role = role_create(
            by=self.boss, name="Helpers", position=20, permissions=[Capability.MANAGE_ROLES]
        )

        line = ModerationAction.objects.get()
        self.assertEqual(line.kind, ModerationAction.Kind.ROLE_CREATED)
        self.assertEqual(
            (line.by, line.by_label, line.target_label), (self.boss, "boss", "Helpers")
        )
        self.assertEqual(line.data, {"position": 20, "permissions": ["manage_roles"]})
        self.assertEqual(role.permissions, ["manage_roles"])

    def test_no_role_is_made_at_or_above_ones_own_rank(self):
        for position in (50, 51):
            with self.subTest(position=position), self.assertRaises(RoleRefused):
                role_create(by=self.boss, name=f"R{position}", position=position, permissions=[])
        self.assertFalse(ModerationAction.objects.exists())

    def test_a_permission_one_does_not_hold_is_not_given(self):
        role = role_create(
            by=self.boss,
            name="Helpers",
            position=20,
            permissions=[Capability.ADMINISTRATOR, Capability.MANAGE_REPORTS],
        )

        self.assertEqual(role.permissions, [])

    def test_a_refused_name_leaves_no_line_in_the_log(self):
        a_role("Helpers", 10)

        with self.assertRaises(ValidationError):
            role_create(by=self.boss, name="helpers ", position=20, permissions=[])

        self.assertFalse(ModerationAction.objects.exists())

    def test_somebody_without_the_capability_makes_nothing(self):
        reader = staff("reader", a_role("Readers", 60, Capability.VIEW_AUDIT_LOG))

        with self.assertRaises(RoleRefused):
            role_create(by=reader, name="Helpers", position=1, permissions=[])


class ChangingRolesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.boss = staff(
            "boss",
            a_role("Managers", 50, Capability.MANAGE_ROLES, Capability.MANAGE_REPORTS),
        )
        cls.helpers = a_role("Helpers", 20, Capability.VIEW_DEVOPS)

    def test_permissions_one_does_not_hold_stay_as_the_role_had_them(self):
        role = role_update(
            by=self.boss,
            role=self.helpers,
            name="Helpers",
            position=20,
            permissions=[Capability.MANAGE_REPORTS],
        )

        self.assertEqual(role.permissions, ["manage_reports", "view_devops"])

    def test_a_change_is_logged_with_what_it_changed(self):
        role_update(
            by=self.boss,
            role=self.helpers,
            name="Assistants",
            position=30,
            permissions=[Capability.MANAGE_REPORTS],
        )

        line = ModerationAction.objects.get()
        self.assertEqual(line.kind, ModerationAction.Kind.ROLE_CHANGED)
        self.assertEqual(
            line.data,
            {
                "name": ["Helpers", "Assistants"],
                "position": [20, 30],
                "permissions": [["view_devops"], ["manage_reports", "view_devops"]],
            },
        )

    def test_saving_without_a_change_writes_nothing_in_the_log(self):
        role_update(by=self.boss, role=self.helpers, name="Helpers", position=20, permissions=[])

        self.assertFalse(ModerationAction.objects.exists())

    def test_a_role_at_or_above_ones_own_is_not_changed(self):
        peer = a_role("Peers", 50)
        for role in (peer, a_role("Above", 70)):
            with self.subTest(role=role.name), self.assertRaises(RoleRefused):
                role_update(by=self.boss, role=role, name="X", position=1, permissions=[])

    def test_a_role_is_not_raised_to_ones_own_rank(self):
        with self.assertRaises(RoleRefused):
            role_update(
                by=self.boss, role=self.helpers, name="Helpers", position=50, permissions=[]
            )

    def test_deleting_a_role_leaves_its_holders_without_one(self):
        doomed = a_role("Doomed", 20, Capability.MANAGE_REPORTS)
        staff("ann", doomed)
        staff("ben", doomed)

        count = role_delete(by=self.boss, role=doomed)

        self.assertEqual(count, 2)
        self.assertFalse(Role.objects.filter(pk=doomed.pk).exists())
        self.assertFalse(StaffMember.objects.filter(user__username__in=["ann", "ben"]).exists())
        line = ModerationAction.objects.get()
        self.assertEqual(line.kind, ModerationAction.Kind.ROLE_DELETED)
        self.assertEqual(line.data["holders"], ["ann", "ben"])

    def test_a_role_at_ones_own_rank_is_not_deleted(self):
        with self.assertRaises(RoleRefused):
            role_delete(by=self.boss, role=a_role("Peers", 50))


class HandingOutRolesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.boss = staff(
            "boss", a_role("Managers", 50, Capability.MANAGE_ROLES, Capability.VIEW_AUDIT_LOG)
        )
        cls.helpers = a_role("Helpers", 20, Capability.VIEW_AUDIT_LOG)
        cls.member = a_member("carol")

    def test_a_role_given_is_held_at_once_and_logged(self):
        capabilities_of(self.member)

        role_grant(by=self.boss, user=self.member, role=self.helpers)

        self.assertEqual(capabilities_of(self.member), frozenset({Capability.VIEW_AUDIT_LOG}))
        line = ModerationAction.objects.get()
        self.assertEqual(line.kind, ModerationAction.Kind.ROLE_GRANTED)
        self.assertEqual(line.target_label, "carol")
        self.assertEqual(line.data, {"role": "Helpers", "previous": ""})

    def test_a_new_role_takes_the_place_of_the_old_one(self):
        role_grant(by=self.boss, user=self.member, role=self.helpers)
        other = a_role("Others", 10)

        role_grant(by=self.boss, user=self.member, role=other)

        self.assertEqual(StaffMember.objects.get(user=self.member).role, other)
        self.assertEqual(
            ModerationAction.objects.first().data, {"role": "Others", "previous": "Helpers"}
        )

    def test_giving_a_role_already_held_writes_nothing(self):
        role_grant(by=self.boss, user=self.member, role=self.helpers)

        role_grant(by=self.boss, user=self.member, role=self.helpers)

        self.assertEqual(ModerationAction.objects.count(), 1)

    def test_nobody_hands_themselves_a_role(self):
        with self.assertRaises(RoleRefused):
            role_grant(by=self.boss, user=self.boss, role=self.helpers)

    def test_no_role_reaches_a_superuser(self):
        with self.assertRaises(RoleRefused):
            role_grant(by=self.boss, user=a_superuser(), role=self.helpers)

    def test_nobody_hands_out_a_role_at_or_above_their_own(self):
        with self.assertRaises(RoleRefused):
            role_grant(by=self.boss, user=self.member, role=a_role("Peers", 50))

    def test_nobody_changes_the_role_of_somebody_at_or_above_them(self):
        equal = staff("equal", a_role("Equals", 50))
        for change in (
            lambda: role_grant(by=self.boss, user=equal, role=self.helpers),
            lambda: role_revoke(by=self.boss, user=equal),
        ):
            with self.subTest(), self.assertRaises(RoleRefused):
                change()
        self.assertEqual(StaffMember.objects.get(user=equal).role.name, "Equals")

    def test_a_deactivated_account_is_given_nothing(self):
        self.member.is_active = False
        self.member.save()

        with self.assertRaises(RoleRefused):
            role_grant(by=self.boss, user=self.member, role=self.helpers)

    def test_a_role_taken_away_is_gone_at_once_and_logged(self):
        role_grant(by=self.boss, user=self.member, role=self.helpers)
        capabilities_of(self.member)

        self.assertTrue(role_revoke(by=self.boss, user=self.member))

        self.assertEqual(capabilities_of(self.member), frozenset())
        line = ModerationAction.objects.first()
        self.assertEqual(line.kind, ModerationAction.Kind.ROLE_REVOKED)
        self.assertEqual(line.data, {"role": "Helpers"})

    def test_taking_away_a_role_nobody_holds_writes_nothing(self):
        self.assertFalse(role_revoke(by=self.boss, user=self.member))
        self.assertFalse(ModerationAction.objects.exists())

    def test_a_superuser_hands_out_any_role(self):
        top = a_role("Top", 999, Capability.ADMINISTRATOR)

        role_grant(by=a_superuser(), user=self.member, role=top)

        self.assertIn(Capability.MANAGE_ROLES, capabilities_of(self.member))


class BeyondOnesHoldTests(TestCase):
    """A role below one's rank still carries only what it was given by somebody higher."""

    @classmethod
    def setUpTestData(cls):
        cls.boss = a_role_manager(position=200)
        cls.admins = a_role("Admins", 100, Capability.ADMINISTRATOR)
        cls.member = a_member("sock")

    def test_a_role_granting_more_than_one_holds_is_not_handed_out(self):
        with self.assertRaises(RoleRefused):
            role_grant(by=self.boss, user=self.member, role=self.admins)

        self.assertEqual(capabilities_of(self.member), frozenset())
        self.assertFalse(ModerationAction.objects.exists())

    def test_nor_taken_away_from_whoever_holds_it(self):
        admin = staff("admin", self.admins)

        with self.assertRaises(RoleRefused):
            role_revoke(by=self.boss, user=admin)

        self.assertTrue(StaffMember.objects.filter(user=admin).exists())

    def test_nor_deleted(self):
        with self.assertRaises(RoleRefused):
            role_delete(by=self.boss, role=self.admins)

        self.assertTrue(Role.objects.filter(pk=self.admins.pk).exists())

    def test_a_role_deleted_meanwhile_is_given_to_nobody(self):
        helpers = a_role("Helpers", 20)
        Role.objects.filter(pk=helpers.pk).delete()

        with self.assertRaises(RoleRefused):
            role_grant(by=self.boss, user=self.member, role=helpers)

        self.assertFalse(StaffMember.objects.filter(user=self.member).exists())


class NameTakenMeanwhileTests(TestCase):
    def test_a_name_taken_after_the_check_is_refused_like_any_other(self):
        boss = a_role_manager(position=50)
        a_role("Helpers", 10)

        with patch.object(Role, "clean", lambda role: None), self.assertRaises(ValidationError):
            role_create(by=boss, name="helpers", position=20, permissions=[])

        self.assertEqual(Role.objects.filter(name__iexact="helpers").count(), 1)
        self.assertFalse(ModerationAction.objects.exists())
