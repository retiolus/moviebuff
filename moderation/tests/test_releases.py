"""Telling whoever manages the server that a newer MovieBuff has been released."""

import json
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from celery.signals import worker_ready
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from moderation.models import AnnouncedRelease, Capability, ReleaseCheck
from moderation.selectors_releases import release_banner_for, release_standing
from moderation.services.releases import check_for_release
from moviebuff.version import parse
from notifications.models import Notification
from notifications.push import payload_for, wanted, where_it_leads
from notifications.selectors import newest_worth_a_sound
from users.models import ReleaseAlerts

from .harness import a_member, a_role, a_superuser, staff

CHANGELOG = """# Changelog

## Unreleased

### Security

- Not released yet: never counts.

## 0.3.0 — 2026-12-01

### Added

- Something.

## 0.2.0 — 2026-11-20

### Security

- A hole closed.

### Upgrading

- Run a command.

## 0.1.1 — 2026-11-12

### Security

- Already installed: never counts.
"""

TAGS = {"0.1.0": "1149d2c6aa", "0.1.1": "ab70b77baa", "0.2.0": "cc00", "0.3.0": "dd00"}
OFFICIAL = "v0.1.1-5-g4802b251"


class FakeCodeberg:
    """The connector, answering as told and counting what it was asked."""

    def __init__(self, *, tags=TAGS, on_main=True, changelog=CHANGELOG):
        self.tags, self.main, self.changelog = tags, on_main, changelog
        self.asked = []

    def release_tags(self, repository):
        self.asked.append("tags")
        self.repository = repository
        return None if self.tags is None else dict(self.tags)

    def on_main(self, repository, commit):
        self.asked.append(f"commit:{commit}")
        return self.main

    def changelog_at(self, repository, version):
        self.asked.append(f"changelog:{version}")
        return self.changelog


@contextmanager
def running(described: str):
    version = parse(described)
    with (
        patch("moderation.services.releases.running_version", return_value=version),
        patch("moderation.selectors_releases.running_version", return_value=version),
    ):
        yield


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    EMAIL_HOST="smtp.example.org",
    RELEASE_CHECK_ENABLED=True,
)
class ReleaseCheckTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = a_superuser()
        cls.admin = staff("admin", a_role("Admins", 20, Capability.MANAGE_SETTINGS))
        cls.devops = staff("devops", a_role("Devops", 15, Capability.VIEW_DEVOPS))
        cls.mod = staff("mod", a_role("Reports", 10, Capability.MANAGE_REPORTS))
        cls.bob = a_member("bob")
        for user in (cls.root, cls.admin, cls.devops, cls.mod, cls.bob):
            user.email = f"{user.username}@example.org"
            user.save(update_fields=["email"])

    def setUp(self):
        cache.clear()

    def check(self, client=None, *, described=OFFICIAL, now=None):
        client = client or FakeCodeberg()
        with running(described), self.captureOnCommitCallbacks(execute=True):
            outcome = check_for_release(client=client, now=now)
        return outcome, client

    def told(self) -> set[str]:
        return set(
            Notification.objects.filter(kind=Notification.ALERT_RELEASE).values_list(
                "recipient__username", flat=True
            )
        )

    def mailed(self) -> set[str]:
        return {sent.to[0].split("@")[0] for sent in mail.outbox}

    def choose(self, user, choice):
        user.userprofile.alert_on_release = choice
        user.userprofile.save(update_fields=["alert_on_release"])

    # --- Asking, and whom -----------------------------------------------------

    def test_an_official_server_behind_tells_whoever_manages_it_and_nobody_else(self):
        outcome, client = self.check()

        self.assertEqual(outcome, "available")
        self.assertEqual(client.asked, ["tags", "commit:4802b251", "changelog:0.3.0"])
        self.assertEqual(self.told(), {"root", "admin"})
        self.assertEqual(self.mailed(), {"root", "admin"})
        row = Notification.objects.get(recipient=self.root)
        self.assertEqual(row.subject_text, "0.3.0+security")
        self.assertEqual(row.subject_url, reverse("moderation_health") + "#release-standing")
        self.assertEqual(row.actor_id, "")

    def test_the_mail_names_the_release_its_notes_and_what_to_read_first(self):
        self.check()

        sent = next(sent for sent in mail.outbox if sent.to == ["admin@example.org"])
        self.assertEqual(sent.subject, "New version: MovieBuff 0.3.0 (security)")
        self.assertIn("example.com runs 0.1.1+5.4802b251.", sent.body)
        self.assertIn("https://codeberg.org/retiolus/moviebuff/releases/tag/v0.3.0", sent.body)
        self.assertIn(
            "https://codeberg.org/retiolus/moviebuff/src/tag/v0.3.0/CHANGELOG.md#user-content-upgrading",
            sent.body,
        )
        self.assertIn("https://example.com/settings/?tab=notifications", sent.body)

    def test_a_release_is_told_once_however_often_it_is_asked_about(self):
        self.check()
        mail.outbox.clear()
        tomorrow = timezone.now() + timedelta(days=1, minutes=1)

        outcome, _client = self.check(now=tomorrow)

        self.assertEqual(outcome, "available")
        self.assertEqual(Notification.objects.filter(kind=Notification.ALERT_RELEASE).count(), 2)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(
            list(AnnouncedRelease.objects.values_list("version", flat=True)), ["0.3.0"]
        )

    def test_a_newer_release_than_the_one_told_is_told_in_turn(self):
        self.check(FakeCodeberg(tags={"0.1.1": "a", "0.2.0": "b"}))
        later = timezone.now() + timedelta(days=1, minutes=1)

        self.check(now=later)

        self.assertEqual(
            sorted(
                Notification.objects.filter(recipient=self.admin).values_list(
                    "subject_text", flat=True
                )
            ),
            ["0.2.0+security", "0.3.0+security"],
        )

    def test_codeberg_is_told_which_server_asks(self):
        _outcome, client = self.check()

        self.assertRegex(
            client.repository.user_agent, r"^MovieBuff/\S+ \(\+https://example\.com/\)$"
        )

    def test_codeberg_is_asked_at_most_once_a_day(self):
        self.check()
        within_the_day = timezone.now() + timedelta(hours=23)

        outcome, client = self.check(now=within_the_day)

        self.assertEqual(outcome, "not_due")
        self.assertEqual(client.asked, [])

    def test_another_version_is_asked_about_at_once(self):
        self.check()
        an_hour_later = timezone.now() + timedelta(hours=1)

        outcome, client = self.check(described="v0.3.0-0-gdd000000", now=an_hour_later)

        self.assertEqual(outcome, "up_to_date")
        self.assertEqual(client.asked, ["tags", "commit:dd000000"])

    def test_a_server_that_reached_the_release_says_its_alerts_are_resolved(self):
        self.check()

        with running("v0.3.0-1-gee000000"):
            check_for_release(client=FakeCodeberg(), now=timezone.now() + timedelta(minutes=5))

        row = Notification.objects.get(recipient=self.admin)
        self.assertIsNotNone(row.handled_at)
        self.assertEqual(row.handled_by_label, "")

    # --- Official or not ----------------------------------------------------

    def test_a_fork_or_unpublished_code_is_told_nothing(self):
        outcome, client = self.check(FakeCodeberg(on_main=False))

        self.assertEqual(outcome, "unofficial")
        self.assertNotIn("changelog:0.3.0", client.asked)
        self.assertEqual(self.told(), set())
        self.assertEqual(mail.outbox, [])
        with running(OFFICIAL):
            self.assertEqual(release_standing().state, "unofficial")
            self.assertIsNone(release_banner_for(self.admin))

    def test_changes_nobody_committed_count_as_their_commit(self):
        outcome, client = self.check(described=f"{OFFICIAL}-dirty")

        self.assertEqual(outcome, "available")
        self.assertIn("commit:4802b251", client.asked)
        self.assertEqual(self.told(), {"root", "admin"})

    def test_an_install_from_a_release_archive_is_official_by_its_tag(self):
        outcome, client = self.check(described="v0.1.1")

        self.assertEqual(outcome, "available")
        self.assertEqual(client.asked, ["tags", "changelog:0.3.0"])

    def test_an_archive_of_a_tag_the_repository_lacks_is_not_official(self):
        outcome, _client = self.check(described="v0.1.7")

        self.assertEqual(outcome, "unofficial")

    def test_a_commit_codeberg_cannot_vouch_for_is_asked_about_again_tomorrow(self):
        outcome, _client = self.check(FakeCodeberg(on_main=None))

        self.assertEqual(outcome, "unanswered")
        state = ReleaseCheck.objects.get()
        self.assertFalse(state.answered)
        self.assertIsNone(state.official)
        with running(OFFICIAL):
            self.assertEqual(release_standing().state, "unchecked")

    def test_an_answer_that_brings_the_task_down_is_not_asked_for_again_within_the_day(self):
        class Broken(FakeCodeberg):
            def release_tags(self, repository):
                raise RecursionError

        with running(OFFICIAL), self.assertRaises(RecursionError):
            check_for_release(client=Broken())

        outcome, client = self.check(now=timezone.now() + timedelta(hours=1))
        self.assertEqual(outcome, "not_due")
        self.assertEqual(client.asked, [])

    def test_an_answer_overtaken_by_another_version_s_is_dropped(self):
        class Overtaken(FakeCodeberg):
            def release_tags(self, repository):
                ReleaseCheck.objects.filter(pk=1).update(asked_for="0.3.0")
                return super().release_tags(repository)

        outcome, _client = self.check(Overtaken())

        self.assertEqual(outcome, "superseded")
        self.assertIsNone(ReleaseCheck.objects.get().official)
        self.assertEqual(self.told(), set())

    def test_code_that_names_no_commit_and_no_release_asks_nothing(self):
        outcome, client = self.check(described="")

        self.assertEqual(outcome, "unofficial")
        self.assertEqual(client.asked, [])

    @override_settings(RELEASE_CHECK_ENABLED=False)
    def test_switched_off_nothing_is_sent_to_codeberg(self):
        outcome, client = self.check()

        self.assertEqual(outcome, "off")
        self.assertEqual(client.asked, [])
        self.assertFalse(ReleaseCheck.objects.exists())
        with running(OFFICIAL):
            self.assertEqual(release_standing().state, "off")

    # --- Comparing ------------------------------------------------------------

    def test_versions_are_compared_as_numbers(self):
        tags = {"0.9.0": "a", "0.10.0": "b"}
        changelog = "## 0.10.0\n\n### Added\n\n- x\n"

        outcome, client = self.check(
            FakeCodeberg(tags=tags, changelog=changelog), described="v0.9.0-3-gab000000"
        )

        self.assertEqual(outcome, "available")
        self.assertIn("changelog:0.10.0", client.asked)

    def test_a_server_past_the_newest_release_is_up_to_date(self):
        outcome, client = self.check(described="v0.3.0-12-gab000000")

        self.assertEqual(outcome, "up_to_date")
        self.assertNotIn("changelog:0.3.0", client.asked)
        self.assertEqual(self.told(), set())

    # --- Security -------------------------------------------------------------

    def test_a_security_fix_in_a_release_missed_on_the_way_counts(self):
        self.check(described="v0.2.0-1-gab000000")
        missed_only_0_3_0 = Notification.objects.get(recipient=self.admin).subject_text

        self.assertEqual(missed_only_0_3_0, "0.3.0")
        self.assertFalse(ReleaseCheck.objects.get().upgrading)

    def test_a_changelog_without_a_security_section_is_no_security_fix(self):
        changelog = "## 0.3.0\n\nSome prose and no headings at all.\n"

        self.check(FakeCodeberg(changelog=changelog))

        self.assertEqual(Notification.objects.get(recipient=self.admin).subject_text, "0.3.0")

    def test_a_release_without_a_changelog_is_announced_as_a_plain_one(self):
        outcome, _client = self.check(FakeCodeberg(changelog=""))

        self.assertEqual(outcome, "available")
        self.assertEqual(Notification.objects.get(recipient=self.admin).subject_text, "0.3.0")

    def test_an_unreadable_changelog_announces_nothing_yet(self):
        outcome, _client = self.check(FakeCodeberg(changelog=None))

        self.assertEqual(outcome, "unanswered")
        self.assertFalse(AnnouncedRelease.objects.exists())
        self.assertEqual(self.told(), set())

    # --- The three choices ------------------------------------------------------

    def test_every_version_by_default(self):
        self.assertEqual(self.admin.userprofile.alert_on_release, ReleaseAlerts.ALL)
        self.check(FakeCodeberg(changelog="## 0.3.0\n### Added\n"))

        self.assertIn("admin", self.told())
        self.assertIn("admin", self.mailed())

    def test_security_fixes_only_skips_a_plain_release_and_hears_a_fix(self):
        self.choose(self.admin, ReleaseAlerts.SECURITY)

        self.check(FakeCodeberg(changelog="## 0.3.0\n### Added\n"))
        self.assertNotIn("admin", self.told())
        self.assertNotIn("admin", self.mailed())
        with running(OFFICIAL):
            self.assertIsNone(release_banner_for(self.admin))

        AnnouncedRelease.objects.all().delete()
        ReleaseCheck.objects.all().delete()
        self.check()
        self.assertIn("admin", self.told())
        self.assertIn("admin", self.mailed())
        with running(OFFICIAL):
            self.assertEqual(release_banner_for(self.admin).latest, "0.3.0")

    def test_none_hears_of_no_release(self):
        self.choose(self.admin, ReleaseAlerts.NONE)

        self.check()

        self.assertNotIn("admin", self.told())
        self.assertNotIn("admin", self.mailed())
        with running(OFFICIAL):
            self.assertIsNone(release_banner_for(self.admin))

    def test_the_push_names_the_release_and_marks_a_security_fix(self):
        self.check()

        row = Notification.objects.get(recipient=self.root)
        pushed = json.loads(payload_for(row))

        self.assertEqual(pushed["title"], "New version: MovieBuff 0.3.0")
        self.assertEqual(pushed["body"], "Security")
        self.assertEqual(
            where_it_leads(row), "https://example.com/moderation/health/#release-standing"
        )

    def test_the_sound_follows_the_choice(self):
        self.check(FakeCodeberg(changelog="## 0.3.0\n### Added\n"))
        row = Notification.objects.get(recipient=self.admin)
        self.assertEqual(newest_worth_a_sound(self.admin), row.pk)

        self.choose(self.admin, ReleaseAlerts.NONE)

        self.assertEqual(newest_worth_a_sound(self.admin), 0)

    def test_the_push_follows_the_choice(self):
        self.check(FakeCodeberg(changelog="## 0.3.0\n### Added\n"))
        row = Notification.objects.get(recipient=self.admin)
        self.assertTrue(wanted(row))

        self.choose(self.admin, ReleaseAlerts.SECURITY)
        row.refresh_from_db()

        self.assertFalse(wanted(row))

    # --- Pages ----------------------------------------------------------------

    def test_the_line_marks_a_security_fix(self):
        self.check()
        self.client.force_login(self.admin)

        response = self.client.get(reverse("notifications"))

        self.assertContains(
            response,
            'New version: MovieBuff 0.3.0 <span class="badge text-bg-warning">Security</span>',
        )

    def test_a_plain_release_carries_no_mark(self):
        self.check(FakeCodeberg(changelog="## 0.3.0\n### Added\n"))
        self.client.force_login(self.admin)

        response = self.client.get(reverse("notifications"))

        self.assertContains(response, "New version: MovieBuff 0.3.0")
        self.assertNotContains(response, "text-bg-warning")

    def test_whoever_may_not_see_the_health_page_is_led_to_the_settings(self):
        settings_only = staff("settings", a_role("Settings", 12, Capability.MANAGE_SETTINGS))
        devops_and_settings = staff(
            "both", a_role("Both", 13, Capability.MANAGE_SETTINGS, Capability.VIEW_DEVOPS)
        )

        self.check()

        def led(user):
            return Notification.objects.get(recipient=user).subject_url

        self.assertEqual(led(settings_only), reverse("moderation_settings"))
        self.assertEqual(
            led(devops_and_settings), reverse("moderation_health") + "#release-standing"
        )

    def test_a_pile_of_releases_leads_where_its_newest_does(self):
        settings_only = staff("settings", a_role("Settings", 12, Capability.MANAGE_SETTINGS))
        self.check(FakeCodeberg(tags={"0.1.1": "a", "0.2.0": "b"}))
        self.check(now=timezone.now() + timedelta(days=1, minutes=1))

        for reader, led_to in (
            (settings_only, reverse("moderation_settings")),
            (self.root, reverse("moderation_health") + "#release-standing"),
        ):
            with self.subTest(reader=reader.username):
                self.client.force_login(reader)
                lines = self.client.get(reverse("notifications")).context["lines"]
                self.assertEqual([line["total"] for line in lines], [2])
                self.assertEqual(lines[0]["subject_url"], led_to)
                self.assertEqual(lines[0]["said"], "New version: MovieBuff 0.3.0")

    def page(self, user, name="moderation_health", described=OFFICIAL):
        self.client.force_login(user)
        with running(described):
            return self.client.get(reverse(name))

    def test_the_health_page_names_the_release_its_notes_and_upgrading(self):
        self.check()

        response = self.page(self.root)

        self.assertContains(response, "0.3.0 available")
        self.assertContains(response, '<span class="badge text-bg-warning">Security</span>')
        self.assertContains(
            response, 'href="https://codeberg.org/retiolus/moviebuff/releases/tag/v0.3.0"'
        )
        self.assertContains(response, "CHANGELOG.md#user-content-upgrading")

    def test_the_health_page_says_up_to_date(self):
        self.check(described="v0.3.0-0-gdd000000")

        response = self.page(self.devops, described="v0.3.0-0-gdd000000")

        self.assertContains(response, "up to date")
        self.assertNotContains(response, 'id="release-banner"')

    def test_the_health_page_says_when_the_code_is_not_the_official_one(self):
        self.check(FakeCodeberg(on_main=False))

        self.assertContains(self.page(self.root), "not the official code")

    @override_settings(RELEASE_CHECK_ENABLED=False)
    def test_the_health_page_says_when_the_check_is_off(self):
        self.assertContains(self.page(self.root), "RELEASE_CHECK_ENABLED")

    def test_the_banner_tops_every_administration_page_for_whoever_is_told(self):
        self.check()

        for name in ("moderation_health", "moderation_settings"):
            with self.subTest(page=name):
                response = self.page(
                    self.admin if name == "moderation_settings" else self.root, name
                )
                self.assertContains(response, 'id="release-banner"')
                self.assertContains(response, "New version: MovieBuff 0.3.0")

    def test_no_banner_for_whoever_does_not_manage_the_server(self):
        self.check()

        response = self.page(self.devops)

        self.assertContains(response, "0.3.0 available")
        self.assertNotContains(response, 'id="release-banner"')

    def test_no_banner_once_the_server_runs_the_release(self):
        self.check()

        self.client.force_login(self.root)
        with running("v0.3.0-0-gdd000000"):
            response = self.client.get(reverse("moderation_health"))

        self.assertNotContains(response, 'id="release-banner"')
        self.assertContains(response, "up to date")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReleaseChoiceInSettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = staff("admin", a_role("Admins", 20, Capability.MANAGE_SETTINGS))
        cls.mod = staff("mod", a_role("Reports", 10, Capability.MANAGE_REPORTS))

    def panel(self, user):
        self.client.force_login(user)
        return self.client.get(reverse("settings"), {"tab": "notifications"})

    def save(self, **fields):
        self.client.force_login(self.admin)
        self.client.post(
            reverse("settings"),
            {"tab": "notifications", "alerts_shown": ["alert_on_release"], **fields},
        )
        self.admin.userprofile.refresh_from_db()
        return self.admin.userprofile.alert_on_release

    def test_whoever_manages_the_server_is_offered_three_choices(self):
        response = self.panel(self.admin)

        self.assertContains(response, "A new version of MovieBuff is out")
        for label in ("Every version", "Security fixes only", "None"):
            self.assertContains(response, f">{label}</option>")
        self.assertContains(response, '<option value="all" selected>')

    def test_a_moderator_who_does_not_is_not(self):
        self.assertNotContains(self.panel(self.mod), "alert_on_release")

    def test_each_choice_is_kept(self):
        for choice in ReleaseAlerts.values:
            with self.subTest(choice=choice):
                self.assertEqual(self.save(alert_on_release=choice), choice)

    def test_a_choice_that_is_none_of_the_three_changes_nothing(self):
        self.save(alert_on_release=ReleaseAlerts.SECURITY)

        self.assertEqual(self.save(alert_on_release="sometimes"), ReleaseAlerts.SECURITY)

    def test_a_panel_that_did_not_show_it_leaves_it_alone(self):
        self.save(alert_on_release=ReleaseAlerts.NONE)
        self.client.post(reverse("settings"), {"tab": "notifications"})

        self.admin.userprofile.refresh_from_db()
        self.assertEqual(self.admin.userprofile.alert_on_release, ReleaseAlerts.NONE)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    RELEASE_CHECK_ENABLED=True,
)
class KeptStateTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_the_pages_read_the_last_check_once_until_it_is_written_again(self):
        with running(OFFICIAL):
            self.assertEqual(release_standing().state, "unchecked")
            with self.assertNumQueries(0):
                self.assertEqual(release_standing().state, "unchecked")

            with self.captureOnCommitCallbacks(execute=True):
                check_for_release(client=FakeCodeberg())

            self.assertEqual(release_standing().state, "available")


class CheckOnStartTests(TestCase):
    def test_a_worker_starting_queues_a_look_for_a_newer_release(self):
        with patch("moderation.tasks.check_for_release.delay") as queued:
            worker_ready.send(sender=None)

        queued.assert_called_once_with()
