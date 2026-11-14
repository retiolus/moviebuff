"""The role pages: making, changing, deleting a role, and handing it out."""

from django.test import TestCase
from django.urls import reverse

from moderation.models import Capability, ModerationAction, Role, StaffMember
from moderation.services.roles import RoleGone, role_delete, role_update

from .harness import a_member, a_role, a_role_manager, a_superuser, staff


class RolePagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.boss = a_role_manager(position=50)

    def setUp(self):
        self.client.force_login(self.boss)

    def test_a_role_is_made_from_the_form(self):
        answer = self.client.post(
            reverse("moderation_role_new"),
            {"name": "Helpers", "position": "20", "permissions": [Capability.MANAGE_ROLES]},
            follow=True,
        )

        role = Role.objects.get(name="Helpers")
        self.assertRedirects(answer, reverse("moderation_role", args=[role.pk]))
        self.assertContains(answer, "Role Helpers made.")

    def test_a_preset_fills_the_form_in_the_readers_language(self):
        root = a_superuser()
        root.userprofile.language = "fr"
        root.userprofile.save()
        self.client.force_login(root)

        answer = self.client.get(reverse("moderation_role_new") + "?preset=moderator")

        self.assertContains(answer, 'value="Modérateur"')
        self.assertIn(Capability.MANAGE_REPORTS, answer.context["form"].initial["permissions"])

    def test_only_the_permissions_one_holds_are_offered(self):
        answer = self.client.get(reverse("moderation_role_new"))

        offered = [value for value, _label in answer.context["form"].fields["permissions"].choices]
        self.assertEqual(offered, [Capability.MANAGE_ROLES])

    def test_a_rank_too_high_is_refused_next_to_its_field(self):
        answer = self.client.post(
            reverse("moderation_role_new"), {"name": "Helpers", "position": "50"}
        )

        self.assertEqual(answer.status_code, 200)
        self.assertTrue(answer.context["form"].errors["position"])
        self.assertFalse(Role.objects.filter(name="Helpers").exists())

    def test_a_name_already_taken_is_refused_next_to_its_field(self):
        a_role("Helpers", 10)

        answer = self.client.post(
            reverse("moderation_role_new"), {"name": "HELPERS", "position": "20"}
        )

        self.assertEqual(answer.status_code, 200)
        self.assertIn("name", answer.context["form"].errors)

    def test_a_role_below_is_changed_from_its_page(self):
        role = a_role("Helpers", 20)

        self.client.post(
            reverse("moderation_role", args=[role.pk]), {"name": "Assistants", "position": "21"}
        )

        role.refresh_from_db()
        self.assertEqual((role.name, role.position), ("Assistants", 21))

    def test_a_rename_is_confirmed_under_the_new_name(self):
        role = a_role("Helpers", 20)

        answer = self.client.post(
            reverse("moderation_role", args=[role.pk]),
            {"name": "Assistants", "position": "20"},
            follow=True,
        )

        self.assertContains(answer, "Role Assistants saved.")

    def test_a_role_beyond_ones_hold_offers_no_way_to_hand_it_out(self):
        role = a_role("Reporters", 20, Capability.MANAGE_REPORTS)
        staff("ann", role)

        page = self.client.get(reverse("moderation_role", args=[role.pk]))

        self.assertNotContains(page, reverse("moderation_role_grant", args=[role.pk]))
        self.assertNotContains(page, reverse("moderation_role_delete", args=[role.pk]))
        self.assertContains(page, "you can't give it, take it away or delete it")
        self.assertEqual(
            self.client.get(reverse("moderation_role_delete", args=[role.pk])).status_code, 403
        )

    def test_a_refused_grant_is_said_next_to_the_field_with_the_name_kept(self):
        role = a_role("Helpers", 20)

        answer = self.client.post(
            reverse("moderation_role_grant", args=[role.pk]), {"username": "nobody"}
        )

        self.assertEqual(answer.status_code, 400)
        self.assertEqual(
            answer.context["grant_form"].errors["username"],
            ["Nobody on this server goes by that name."],
        )
        self.assertContains(answer, 'value="nobody"', status_code=400)
        self.assertContains(answer, 'id="id_username_error"', status_code=400)

    def test_each_take_it_away_button_names_whom(self):
        role = a_role("Helpers", 20)
        staff("ann", role)
        staff("ben", role)

        page = self.client.get(reverse("moderation_role", args=[role.pk]))

        self.assertContains(page, "from @ann")
        self.assertContains(page, "from @ben")

    def test_presets_are_offered_only_when_they_could_be_made_as_they_stand(self):
        self.assertEqual(self.client.get(reverse("moderation_roles")).context["presets"], {})
        self.client.force_login(a_superuser())
        self.assertEqual(
            set(self.client.get(reverse("moderation_roles")).context["presets"]),
            {"moderator", "admin"},
        )

    def test_a_role_deleted_by_somebody_else_meanwhile_is_said_so(self):
        role = a_role("Helpers", 20)
        stale = Role.objects.get(pk=role.pk)
        Role.objects.filter(pk=role.pk).delete()

        for change in (
            lambda: role_update(by=self.boss, role=stale, name="X", position=5, permissions=[]),
            lambda: role_delete(by=self.boss, role=stale),
        ):
            with self.subTest(), self.assertRaises(RoleGone):
                change()

    def test_a_refusal_over_the_members_current_role_names_that_role(self):
        role = a_role("Low", 10)
        victim = staff("victim", a_role("Reporters", 20, Capability.MANAGE_REPORTS))

        answer = self.client.post(
            reverse("moderation_role_grant", args=[role.pk]), {"username": "victim"}
        )

        self.assertContains(
            answer,
            "@victim holds the role Reporters, which you may not change.",
            status_code=400,
        )
        self.assertEqual(StaffMember.objects.get(user=victim).role.name, "Reporters")

    def test_a_role_at_or_above_is_not_even_opened_for_change(self):
        role = a_role("Peers", 50)

        self.assertEqual(
            self.client.get(reverse("moderation_role", args=[role.pk])).status_code, 403
        )
        answer = self.client.post(
            reverse("moderation_role", args=[role.pk]), {"name": "Mine", "position": "1"}
        )
        self.assertEqual(answer.status_code, 403)
        role.refresh_from_db()
        self.assertEqual(role.name, "Peers")

    def test_the_page_names_permissions_kept_beyond_the_readers_own(self):
        role = a_role("Helpers", 20, Capability.VIEW_DEVOPS)

        answer = self.client.get(reverse("moderation_role", args=[role.pk]))

        self.assertEqual(answer.context["kept"], [Capability.VIEW_DEVOPS.label])

    def test_deleting_asks_first_then_deletes(self):
        role = a_role("Helpers", 20)
        staff("ann", role)

        asked = self.client.get(reverse("moderation_role_delete", args=[role.pk]))
        self.assertContains(asked, "@ann")
        self.assertTrue(Role.objects.filter(pk=role.pk).exists())

        done = self.client.post(reverse("moderation_role_delete", args=[role.pk]), follow=True)
        self.assertRedirects(done, reverse("moderation_roles"))
        self.assertFalse(Role.objects.filter(pk=role.pk).exists())

    def test_a_role_is_given_by_name_and_taken_away(self):
        role = a_role("Helpers", 20)
        carol = a_member("Carol")

        given = self.client.post(
            reverse("moderation_role_grant", args=[role.pk]), {"username": "@carol"}, follow=True
        )
        self.assertContains(given, "@Carol now holds the role Helpers.")
        self.assertEqual(StaffMember.objects.get(user=carol).role, role)

        taken = self.client.post(
            reverse("moderation_role_revoke", args=[role.pk, carol.pk]), follow=True
        )
        self.assertContains(taken, "@Carol no longer holds the role Helpers.")
        self.assertFalse(StaffMember.objects.filter(user=carol).exists())

    def test_an_unknown_name_is_said_so(self):
        role = a_role("Helpers", 20)

        answer = self.client.post(
            reverse("moderation_role_grant", args=[role.pk]), {"username": "nobody"}
        )

        self.assertContains(answer, "Nobody on this server goes by that name.", status_code=400)
        self.assertFalse(ModerationAction.objects.exists())

    def test_a_refused_grant_is_said_so(self):
        role = a_role("Helpers", 20)

        answer = self.client.post(
            reverse("moderation_role_grant", args=[role.pk]), {"username": "boss"}
        )

        self.assertContains(answer, "You may not change your own role.", status_code=400)

    def test_taking_away_a_role_the_member_does_not_hold_is_a_404(self):
        role = a_role("Helpers", 20)
        other = a_role("Others", 10)
        dave = staff("dave", other)

        answer = self.client.post(reverse("moderation_role_revoke", args=[role.pk, dave.pk]))

        self.assertEqual(answer.status_code, 404)
        self.assertTrue(StaffMember.objects.filter(user=dave).exists())

    def test_the_list_marks_what_the_reader_may_change(self):
        a_role("Helpers", 20)
        a_role("Peers", 50)

        answer = self.client.get(reverse("moderation_roles"))

        changeable = {role.name: role.changeable for role in answer.context["roles"]}
        self.assertEqual(changeable["Helpers"], True)
        self.assertEqual(changeable["Peers"], False)
        self.assertNotContains(
            answer, reverse("moderation_role", args=[Role.objects.get(name="Peers").pk]) + '"'
        )


class WayInTests(TestCase):
    def test_the_account_menu_alone_leads_staff_in(self):
        boss = a_role_manager()
        self.client.force_login(boss)

        page = self.client.get(reverse("actor", args=["boss"]))

        # A button beside Settings read as moderating the account on the page.
        self.assertContains(page, reverse("moderation_home"), count=1)

    def test_a_member_is_shown_no_way_in(self):
        member = a_member("alice")
        self.client.force_login(member)

        page = self.client.get(reverse("actor", args=["alice"]))

        self.assertNotContains(page, reverse("moderation_home"))


class LowestRankTests(TestCase):
    def test_a_manager_at_the_lowest_rank_is_offered_no_form_it_cannot_send(self):
        bottom = a_role_manager("bottom", position=1)
        self.client.force_login(bottom)

        listed = self.client.get(reverse("moderation_roles"))

        self.assertNotContains(listed, reverse("moderation_role_new"))
        self.assertEqual(self.client.get(reverse("moderation_role_new")).status_code, 403)
