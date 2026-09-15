"""A fetch dials the address it checked, not the one the name gives next.

Between the check and the connection a name is free to change its mind, and a
peer that means us harm changes it on purpose: public while it is being judged,
127.0.0.1 once the judging is over. The checked address is therefore carried all
the way down to the socket, and the name is never asked twice.
"""

import socket
from unittest.mock import patch

import requests
from django.test import TestCase, override_settings

from fedi.tests.fakes import A_PUBLIC_ADDRESS
from fedi.utils import fetch_ap_object
from moviebuff import dialling

NOTE = "https://peer.example/notes/1"
ANOTHER_PUBLIC_ADDRESS = "198.51.100.9"


def _refusing(dialled, *, answering=()):
    """Record every address dialled, and refuse all but those in ``answering``."""

    def dial(address, *args, **kwargs):
        dialled.append(address)
        if address[0] in answering:
            return socket.socket()
        raise ConnectionRefusedError("nobody home")

    return patch("urllib3.util.connection.create_connection", side_effect=dial)


def _resolving(*answers):
    """Answer each lookup with the next address, so a name can change its mind."""
    return patch(
        "fedi.utils.socket.getaddrinfo",
        side_effect=[[(socket.AF_INET, None, None, "", (address, 443))] for address in answers],
    )


class DialWhatWasCheckedTests(TestCase):
    def test_the_socket_goes_to_the_address_it_was_given(self):
        dialled = []
        with _refusing(dialled), self.assertRaises(requests.ConnectionError):
            dialling.get(NOTE, [A_PUBLIC_ADDRESS], timeout=1)

        self.assertEqual(dialled, [(A_PUBLIC_ADDRESS, 443)])

    def test_a_first_address_that_answers_nothing_falls_to_the_next(self):
        # A peer whose AAAA record leads nowhere is still a peer this server has
        # always reached at its second address, and pinning must not cost that.
        dialled = []
        with _refusing(dialled), self.assertRaises(requests.ConnectionError):
            dialling.get(NOTE, [A_PUBLIC_ADDRESS, ANOTHER_PUBLIC_ADDRESS], timeout=1)

        self.assertEqual(dialled, [(A_PUBLIC_ADDRESS, 443), (ANOTHER_PUBLIC_ADDRESS, 443)])

    def test_nothing_checked_means_nothing_dialled(self):
        # If the pinning ever comes unwired, the fetch fails rather than quietly
        # going back to resolving the name on the way out.
        dialled = []
        with _refusing(dialled), self.assertRaises(requests.ConnectionError):
            dialling.get(NOTE, [], timeout=1)

        self.assertEqual(dialled, [])


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class ANameIsAskedOnceTests(TestCase):
    def test_a_name_that_answers_differently_is_dialled_where_it_was_checked(self):
        dialled = []
        with (
            _resolving(A_PUBLIC_ADDRESS, "127.0.0.1") as lookup,
            _refusing(dialled),
        ):
            self.assertIsNone(fetch_ap_object(NOTE))

        self.assertEqual(
            dialled, [(A_PUBLIC_ADDRESS, 443)], "the socket did not go to the checked address"
        )
        self.assertEqual(lookup.call_count, 1, "the name was asked more than once")
