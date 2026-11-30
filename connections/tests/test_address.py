"""Which addresses this server will dial when a member asks it to fetch their library.

The target is a stranger's choice: loopback, the container network and metadata are refusals.
"""

import socket
import threading
from unittest.mock import patch

import requests
from django.test import SimpleTestCase

from connectors import media_server
from connectors.jellyfin_connector import JellyfinConnector
from connectors.media_server import Refusal, UnreachableServer, safe_base_url


def resolving_to(*addresses):
    infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)) for address in addresses]
    return patch("socket.getaddrinfo", return_value=infos)


class SchemeTests(SimpleTestCase):
    def test_plain_http_is_refused_because_the_key_travels_with_the_request(self):
        with self.assertRaises(UnreachableServer) as refused:
            safe_base_url("http://jellyfin.example.org")

        self.assertEqual(refused.exception.reason, Refusal.NOT_HTTPS)

    def test_something_that_is_not_a_web_address_at_all_is_refused(self):
        for written, reason in (
            ("file:///etc/passwd", Refusal.NOT_HTTPS),
            ("jellyfin.example.org", Refusal.NOT_HTTPS),
            ("", Refusal.NOT_HTTPS),
            ("https://", Refusal.NO_HOST),
            ("https://jellyfin.example.org:99999", Refusal.NOT_AN_ADDRESS),
        ):
            with self.subTest(written=written), self.assertRaises(UnreachableServer) as refused:
                safe_base_url(written)
            self.assertEqual(refused.exception.reason, reason)


class InsideTests(SimpleTestCase):
    def test_an_address_written_as_one_is_judged_without_a_lookup(self):
        inside = (
            "https://127.0.0.1:8096",
            "https://[::1]:8096",
            "https://10.0.0.4",
            "https://192.168.1.20",
            "https://172.16.3.1",
            # The metadata service, which answers to anything that can reach it.
            "https://169.254.169.254",
            # Carrier-grade NAT, which Python does not call private and which is
            # still somebody's inside.
            "https://100.64.0.1",
            "https://0.0.0.0",
            "https://[fe80::1]",
        )
        for written in inside:
            with self.subTest(written=written), patch("socket.getaddrinfo") as looked_up:
                with self.assertRaises(UnreachableServer) as refused:
                    safe_base_url(written)
                looked_up.assert_not_called()
            self.assertEqual(refused.exception.reason, Refusal.PRIVATE_ADDRESS)

    def test_a_name_answering_from_inside_is_refused(self):
        with resolving_to("127.0.0.1"), self.assertRaises(UnreachableServer):
            safe_base_url("https://jellyfin.example.org")

    def test_a_name_answering_from_both_sides_is_refused(self):
        # A name is judged on all its records, not the first: the private one may serve the real
        # request.
        with resolving_to("93.184.216.34", "192.168.1.20"), self.assertRaises(UnreachableServer):
            safe_base_url("https://jellyfin.example.org")

    def test_a_name_that_answers_to_nothing_is_refused_rather_than_carried(self):
        with patch("socket.getaddrinfo", side_effect=socket.gaierror):
            with self.assertRaises(UnreachableServer) as refused:
                safe_base_url("https://jellyfin.example.org")

        self.assertEqual(refused.exception.reason, Refusal.UNKNOWN_NAME)
        self.assertEqual(refused.exception.host, "jellyfin.example.org")


class SlowResolverTests(SimpleTestCase):
    """A name is judged while a member is in front of the form, so it is timed."""

    def test_a_resolver_that_never_answers_is_given_up_on_rather_than_waited_out(self):
        # The one bound no timeout covers: the resolver's own budget is tens of seconds, and a
        # silent nameserver would hold a worker per press.
        answer = threading.Event()

        def never(*names, **options):
            answer.wait(30)
            return []

        with patch("connectors.media_server.RESOLVE_SECONDS", 0.05):
            with patch("socket.getaddrinfo", side_effect=never):
                try:
                    with self.assertRaises(UnreachableServer) as refused:
                        safe_base_url("https://jellyfin.example.org")
                finally:
                    answer.set()

        # Told apart from a name answering nothing: "check for a typo" misleads a sleeping
        # nameserver.
        self.assertEqual(refused.exception.reason, Refusal.LOOKUP_TOO_SLOW)


class NormaliseTests(SimpleTestCase):
    def test_a_public_address_comes_back_as_what_every_request_is_glued_to(self):
        with resolving_to("93.184.216.34"):
            # The path is kept (Jellyfin behind a reverse proxy); trailing slash, query and fragment
            # go.
            self.assertEqual(
                safe_base_url("https://media.example.org:8920/jellyfin/?x=1#top"),
                "https://media.example.org:8920/jellyfin",
            )


class DialledWhereItWasJudgedTests(SimpleTestCase):
    """Judging the name and dialling it are asked once between them.

    A name may answer differently minutes later (DNS rebinding).
    """

    def test_every_call_is_dialled_at_the_addresses_that_were_judged(self):
        with resolving_to("93.184.216.34", "93.184.216.35"):
            connector = JellyfinConnector("https://jellyfin.example.org", "a-key")

        self.assertEqual(connector.addresses, ["93.184.216.34", "93.184.216.35"])
        refused = requests.RequestException("nobody home")
        with (
            patch.object(media_server.dialling, "request", side_effect=refused) as dialled,
            self.assertRaises(UnreachableServer),
        ):
            connector.whoami()

        self.assertEqual(dialled.call_args.kwargs["addresses"], connector.addresses)

    def test_a_name_nobody_judged_is_never_dialled(self):
        with resolving_to("127.0.0.1"), self.assertRaises(UnreachableServer):
            JellyfinConnector("https://jellyfin.example.org", "a-key")
