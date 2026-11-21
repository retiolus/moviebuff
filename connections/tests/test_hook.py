"""The one address here that nobody signs in to reach.

Everything else under this prefix is a member in a browser with a session behind
them. The hook is a machine in somebody's living room: no session, no CSRF token,
nobody signed in, and a payload written by software this server did not install
and cannot authenticate. The secret in the URL is the whole of what it has to say
who it speaks for, which makes one question here more important than all the
others — whose account does an event land on. The answer has to be "whoever holds
the secret", never "whoever the body names", because a payload is a claim and a
claim is not an authorization.

The rest is about the deadline and the cost. A media server holds a socket open
waiting for a number, retries what it thinks failed and gives up on what hung, so
the request writes the body down, hands it to a worker and stops — which is what
the handover assertion below pins. And whoever is posting to this address does
not get to decide what a row of this table costs, so a body past the cap is
refused before anything is written.
"""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from connections import ingest, tasks, views
from connections.ingest import MAX_BODY_BYTES
from connections.models import InboxEvent, MediaServerConnection

THEIR_ACCOUNT = "b3e1f0a24c5d4e6f8091a2b3c4d5e6f7"
SOMEBODY_ELSE = "0f9e8d7c6b5a4938271605f4e3d2c1b0"


def an_event(account=THEIR_ACCOUNT, name="Reader"):
    """Return a body shaped the way the plugin serialises one."""
    return json.dumps(
        {
            "version": 1,
            "event": "watched",
            "user_id": account,
            "user_name": name,
            "item": {
                "type": "Movie",
                "name": "The Matrix",
                "year": 1999,
                "provider_ids": {"Tmdb": "603"},
            },
            "state": {"played": True, "played_at": "2026-08-20T20:30:00.0000000Z"},
        }
    )


class HookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # The budget below is counted in the cache, which no test rolls back the
        # way it rolls back the database: a burst spent in one test is still
        # spent when the next one reuses the same connection id.
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)

    def address(self, secret=None):
        return reverse("connection_hook", args=[secret or self.connection.secret])

    def send(self, body=None, *, secret=None, client=None):
        """Post one event the way a media server does, with nothing read out of band."""
        client = client or self.client
        # Nothing is read here on purpose: reading an event can mean several calls
        # across the internet, and what these tests are about is the answer that
        # goes back before any of that happens.
        with patch.object(tasks.process_event, "apply_async") as handed_over:
            response = client.post(
                self.address(secret),
                data=an_event() if body is None else body,
                content_type="application/json",
            )
        return response, handed_over

    def test_an_event_from_a_connected_server_is_filed_and_answered_at_once(self):
        response, handed_over = self.send()

        self.assertEqual(response.status_code, 202)
        event = InboxEvent.objects.get()
        self.assertEqual(event.connection, self.connection)
        self.assertEqual(event.status, InboxEvent.RECEIVED)
        self.assertIn("The Matrix", event.body)
        # Handed to a worker rather than read here, which is the whole shape of
        # this view: the sender is holding a socket open.
        # Late enough for every episode of a season marked at once to be in.
        handed_over.assert_called_once_with((event.pk,), countdown=tasks.BURST_WAIT)

    def test_an_address_nobody_holds_files_nothing_and_says_nothing(self):
        response, handed_over = self.send(secret="not-a-secret-anybody-was-given")

        # The same 404 a deleted connection answers with, so nothing here tells a
        # stranger whether a secret exists.
        self.assertEqual(response.status_code, 404)
        self.assertFalse(InboxEvent.objects.exists())
        handed_over.assert_not_called()

    def test_the_hook_is_not_a_page_anybody_can_open(self):
        response = self.client.get(self.address())

        self.assertEqual(response.status_code, 405)
        self.assertFalse(InboxEvent.objects.exists())

    def test_a_body_past_the_cap_is_refused_before_anything_is_written(self):
        response, handed_over = self.send(b"x" * (MAX_BODY_BYTES + 1))

        self.assertEqual(response.status_code, 413)
        self.assertFalse(InboxEvent.objects.exists())
        handed_over.assert_not_called()

    def test_the_member_written_to_is_the_one_holding_the_secret(self):
        # The test this endpoint exists to pass. Two members, each with their own
        # connection, and an event posted to one address while naming the other
        # member's account on the far side. Acting on what the body claims would
        # let anybody holding one member's address write to another member's
        # diary, so the secret picks the account and the payload is only ever
        # evidence about what happened on it.
        stranger = get_user_model().objects.create_user("stranger", password="pass-for-tests")
        theirs = MediaServerConnection.objects.create(
            user=stranger, remote_user_id=SOMEBODY_ELSE, remote_user_name="Stranger"
        )

        response, _handed_over = self.send(an_event(account=SOMEBODY_ELSE, name="Stranger"))

        self.assertEqual(response.status_code, 202)
        event = InboxEvent.objects.get()
        self.assertEqual(event.connection, self.connection)
        self.assertEqual(event.connection.user, self.user)
        self.assertFalse(theirs.events.exists())

    def test_a_server_sending_more_than_its_minute_allows_is_held_off(self):
        # A burst has to clear: marking a season played sends one event per
        # episode inside the same second. What this bounds is the other case — a
        # hook left on every progress tick, or an address that got out — where
        # each request costs a row and a task for nothing.
        #
        # The budget is counted per minute of the clock, which a hundred and
        # twenty requests can straddle: the clock is held still while they are sent.
        with patch("moviebuff.throttle.time.time", return_value=60.0):
            for _spent in range(views.HOOK_RATELIMIT):
                self.send()

            response, handed_over = self.send()

        self.assertEqual(response.status_code, 429)
        self.assertEqual(InboxEvent.objects.count(), views.HOOK_RATELIMIT)
        handed_over.assert_not_called()

    def test_a_connection_only_ever_keeps_its_recent_history(self):
        # Nothing up to here has any reason to stop arriving, and every row is a
        # body somebody else's machine chose the size of. The viewings written
        # from them are the member's and are kept elsewhere.
        for spent in range(ingest.KEPT_EVENTS + 3):
            InboxEvent.objects.create(connection=self.connection, body=f"{{}}{spent}")

        self.send()

        self.assertEqual(self.connection.events.count(), ingest.KEPT_EVENTS)
        self.assertIn("The Matrix", self.connection.events.first().body)

    def test_an_event_the_broker_refused_is_taken_along_by_the_next_one(self):
        # Keeping a body nothing was listening for is only half a promise. The
        # first event that does reach the worker is the moment this server knows
        # there is something on the other end again, and it is when the stalled
        # ones go over — otherwise they sit unread until the window drops them.
        with patch.object(tasks.process_event, "apply_async", side_effect=OSError("no broker")):
            self.client.post(self.address(), data=an_event(), content_type="application/json")
        stalled = InboxEvent.objects.get()
        self.assertEqual(stalled.status, InboxEvent.RECEIVED)
        self.assertNotEqual(stalled.outcome, "")

        _response, handed_over = self.send()

        self.assertEqual(handed_over.call_count, 2)
        self.assertIn(
            (((stalled.pk,),), {"countdown": tasks.BURST_WAIT}), handed_over.call_args_list
        )
        stalled.refresh_from_db()
        # Cleared as it goes, so the next event does not hand it over again.
        self.assertEqual(stalled.outcome, "")

    def test_an_event_a_dying_worker_was_holding_is_handed_back_rather_than_lost(self):
        # The case the catch-up above cannot reach. An event that was queued
        # successfully wrote no reason on its row, so nothing here will ever
        # offer it again — and a worker restarted by an ordinary deploy takes
        # the message with it unless the broker is told to wait for the work to
        # finish before considering it delivered. A member's viewing is not this
        # server's to lose to a deploy.
        self.assertTrue(tasks.process_event.acks_late)
        self.assertTrue(tasks.process_event.reject_on_worker_lost)

    def test_an_event_still_waiting_its_turn_is_never_handed_over_twice(self):
        _first, _handed = self.send()

        _second, handed_over = self.send()

        self.assertEqual(handed_over.call_count, 1)

    def test_a_media_server_carries_no_csrf_token_and_needs_none(self):
        # A browser is what a CSRF token protects, and there is no browser at the
        # other end of this. A client that enforces the check is how a decorator
        # quietly dropped from this view would be caught.
        response, _handed_over = self.send(client=Client(enforce_csrf_checks=True))

        self.assertEqual(response.status_code, 202)
        self.assertEqual(InboxEvent.objects.count(), 1)
