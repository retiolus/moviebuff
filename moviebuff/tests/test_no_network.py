"""The rule the suite is held to, asserted like anything else.

A rule written in a document is kept until somebody forgets it. These say what
the runner does, so that removing it fails here rather than months later on the
one machine whose resolver answers for everything.
"""

import socket

from django.test import SimpleTestCase

from moviebuff.test_runner import NoNetworkError


class NoNetworkInTestsTests(SimpleTestCase):
    def test_a_peer_is_not_resolved(self):
        with self.assertRaises(NoNetworkError) as refused:
            socket.getaddrinfo("peer.example", 443)

        # The host is in the message, because the test that wanted it is the one
        # thing the person reading the failure does not have.
        self.assertIn("peer.example", str(refused.exception))

    def test_the_refusal_reads_as_a_name_that_leads_nowhere(self):
        # Code under test already knows what to do with a name that does not
        # resolve. It must not have to learn a second failure for this one.
        self.assertIsInstance(NoNetworkError("x"), socket.gaierror)

    def test_this_machine_still_answers_for_itself(self):
        # The database, the test server, and anything else local.
        self.assertTrue(socket.getaddrinfo("localhost", 80))
        self.assertTrue(socket.getaddrinfo("127.0.0.1", 80))
