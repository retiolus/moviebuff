"""The suite's no-network rule, asserted: removing the runner's guard must fail here."""

import socket

from django.test import SimpleTestCase

from moviebuff.test_runner import NoNetworkError


class NoNetworkInTestsTests(SimpleTestCase):
    def test_a_peer_is_not_resolved(self):
        with self.assertRaises(NoNetworkError) as refused:
            socket.getaddrinfo("peer.example", 443)

        self.assertIn("peer.example", str(refused.exception))

    def test_the_refusal_reads_as_a_name_that_leads_nowhere(self):
        # Code under test already handles a name that does not resolve.
        self.assertIsInstance(NoNetworkError("x"), socket.gaierror)

    def test_this_machine_still_answers_for_itself(self):
        self.assertTrue(socket.getaddrinfo("localhost", 80))
        self.assertTrue(socket.getaddrinfo("127.0.0.1", 80))
