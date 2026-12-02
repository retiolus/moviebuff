"""What reads from a peer on this server's own initiative can have a worker to itself."""

from unittest.mock import patch

from celery import current_app
from django.conf import settings
from django.test import SimpleTestCase, override_settings
from django.utils.module_loading import autodiscover_modules

from fedi.tasks import (
    deliver_activity,
    fetch_thread_task,
    read_peer_lists,
    read_remote_list_task,
)

READS_FROM_A_PEER = {
    "fedi.tasks.fetch_answered_note_task",
    "fedi.tasks.fetch_thread_task",
    "fedi.tasks.learn_accounts",
    "fedi.tasks.file_held_entry_task",
    "fedi.tasks.read_peer_lists",
    "fedi.tasks.read_remote_list_task",
    "fedi.tasks.refresh_due_remotes",
    "fedi.tasks.refresh_remote_states",
    "fedi.tasks.sync_remote_actor_task",
}
# Named one by one, so that a new task has to be placed on one side or the other.
STAYS_ON_THE_DEFAULT_QUEUE = {
    # The inbox, and what is sent. Reads a key or an inbox on the way, as it must.
    "fedi.tasks.process_inbox_activity",
    "fedi.tasks.relearn_key",
    "fedi.tasks.deliver_activity",
    "fedi.tasks.backfill_posts",
    "fedi.tasks.send_follow",
    "fedi.tasks.send_undo_follow",
    "fedi.tasks.send_to_actor",
    "fedi.tasks.deliver_farewell",
    "fedi.tasks.sweep_farewells",
    # A held delivery a moderator let through, taken in as the inbox would.
    "fedi.tasks.take_released",
    # A member's own media server, or Plex, TMDB, Wikidata, Codeberg, or the member's push service.
    "connections.tasks.cross_waiting",
    "connections.tasks.keep_title",
    "connections.tasks.link_plex",
    "connections.tasks.name_title",
    "connections.tasks.open_season",
    "connections.tasks.process_event",
    "connections.tasks.pull_library",
    "imports.tasks.scan_import",
    "imports.tasks.apply_import",
    "imports.tasks.pull_plex",
    "imports.tasks.end_plex_sign_in",
    "imports.tasks.end_plex_reading",
    "moviebuff.tasks.warm_calendar",
    "moviebuff.tasks.warm_calendar_for",
    "moviebuff.tasks.sweep_wikidata_ids",
    "moderation.tasks.check_for_release",
    "notifications.tasks.deliver_push",
    "notifications.tasks.forget_handled_alerts",
    # Nobody else's server.
    "fedi.tasks.forget_held_mentions",
    "fedi.tasks.purge_suspended_domain",
    "fedi.tasks.report_not_passed_on",
    "fedi.tasks.report_passed_on",
    "lists.tasks.publish_quiet_lists",
    "moderation.tasks.age_old_reports",
    "moderation.tasks.decision_mailed",
    "moderation.tasks.end_due_restrictions",
    "moderation.tasks.erase_suspended_accounts",
    "moderation.tasks.anonymise_old_moderation_log",
    "moderation.tasks.notice_mailed",
    "moderation.tasks.purge_remote_account",
    "moderation.tasks.settle_vanished_alerts",
    "moderation.tasks.watch_health",
    "moviebuff.tasks.clear_expired_sessions",
    "moviebuff.tasks.forget_expired_cache_entries",
    "moviebuff.tasks.send_mail",
    "recap.tasks.draw_card",
    "users.tasks.build_data_export",
    "users.tasks.end_other_sessions_again",
    "users.tasks.expire_unanswered_sign_ups",
    "users.tasks.forget_old_exports",
    "users.tasks.forget_old_origins",
    "users.tasks.forget_wrong_codes",
}


def queue_of(name: str) -> str:
    return current_app.amqp.router.route({}, name, (), {})["queue"].name


def our_tasks() -> set[str]:
    autodiscover_modules("tasks")
    return {name for name in current_app.tasks if not name.startswith("celery.")}


class PeerReadsQueueTests(SimpleTestCase):
    def test_every_task_is_placed_on_one_side_or_the_other(self):
        self.assertEqual(our_tasks(), READS_FROM_A_PEER | STAYS_ON_THE_DEFAULT_QUEUE)

    def test_no_queue_is_named_unless_the_environment_names_one(self):
        self.assertEqual(settings.CELERY_PEER_READS_QUEUE, "")

    @override_settings(CELERY_PEER_READS_QUEUE="")
    def test_unset_every_task_stays_on_the_default_queue(self):
        for name in our_tasks():
            with self.subTest(task=name):
                self.assertEqual(queue_of(name), current_app.conf.task_default_queue)

    @override_settings(CELERY_PEER_READS_QUEUE="peer-reads")
    def test_set_every_read_from_a_peer_goes_to_it(self):
        for name in READS_FROM_A_PEER:
            with self.subTest(task=name):
                self.assertEqual(queue_of(name), "peer-reads")

    @override_settings(CELERY_PEER_READS_QUEUE="peer-reads")
    def test_set_the_inbox_and_deliveries_stay_on_the_default_queue(self):
        for name in STAYS_ON_THE_DEFAULT_QUEUE:
            with self.subTest(task=name):
                self.assertEqual(queue_of(name), current_app.conf.task_default_queue)

    def sent(self, task, *args) -> str:
        """The queue a real ``apply_async`` hands ``task``'s message to."""
        with (
            patch.dict(current_app.conf.changes, {"CELERY_TASK_ALWAYS_EAGER": False}),
            patch.object(current_app.amqp, "send_task_message") as send,
        ):
            task.apply_async(args=args, countdown=30)
        return send.call_args.kwargs["queue"].name

    @override_settings(CELERY_PEER_READS_QUEUE="peer-reads")
    def test_a_message_sent_is_sent_to_the_queue_its_task_routes_to(self):
        self.assertEqual(self.sent(read_remote_list_task, 1), "peer-reads")
        self.assertEqual(self.sent(read_peer_lists), "peer-reads")
        self.assertEqual(self.sent(fetch_thread_task, "https://a.example/1"), "peer-reads")
        self.assertEqual(self.sent(deliver_activity, 1, 1), current_app.conf.task_default_queue)

    @override_settings(CELERY_PEER_READS_QUEUE="")
    def test_unset_a_message_sent_is_sent_to_the_default_queue(self):
        self.assertEqual(self.sent(read_remote_list_task, 1), current_app.conf.task_default_queue)
