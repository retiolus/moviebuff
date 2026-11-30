"""Which address a rate limit is counted against when a proxy stands in front.

The socket decides whether the header is read at all.
"""

import ast
from pathlib import Path

from django.test import RequestFactory, SimpleTestCase, override_settings

from moviebuff.throttle import client_address

LOOPBACK = ["127.0.0.1", "::1"]


class ClientAddressTests(SimpleTestCase):
    """What :func:`moviebuff.throttle.client_address` answers, and from what."""

    def setUp(self):
        self.factory = RequestFactory()

    def asking(self, remote="127.0.0.1", forwarded=None):
        extra = {"REMOTE_ADDR": remote}
        if forwarded is not None:
            extra["HTTP_X_FORWARDED_FOR"] = forwarded
        return client_address(self.factory.get("/", **extra))

    def test_with_no_proxy_named_the_socket_is_the_answer(self):
        self.assertEqual(self.asking(remote="198.51.100.9"), "198.51.100.9")

    def test_with_no_proxy_named_a_header_is_not_read(self):
        self.assertEqual(
            self.asking(remote="198.51.100.9", forwarded="203.0.113.7"),
            "198.51.100.9",
        )

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_the_address_the_proxy_wrote_down_is_the_caller(self):
        self.assertEqual(self.asking(forwarded="203.0.113.7"), "203.0.113.7")

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_what_the_caller_wrote_before_the_proxy_is_never_read(self):
        # nginx appends the address it saw: whatever the caller invented stays to the left.
        self.assertEqual(
            self.asking(forwarded="10.0.0.1, 192.0.2.5, 203.0.113.7"),
            "203.0.113.7",
        )

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_caller_naming_the_proxy_itself_buys_nothing(self):
        # Writing the proxy's own address last does not stop the walk: it finds the entry our proxy
        # appended.
        self.assertEqual(
            self.asking(forwarded="203.0.113.7, 127.0.0.1"),
            "203.0.113.7",
        )

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_chain_of_nothing_but_proxies_falls_back_to_the_socket(self):
        self.assertEqual(self.asking(forwarded="127.0.0.1, ::1"), "127.0.0.1")

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_request_that_did_not_come_through_the_proxy_is_counted_as_itself(self):
        # Without a named proxy the header is not read at all.
        self.assertEqual(
            self.asking(remote="198.51.100.9", forwarded="203.0.113.7"),
            "198.51.100.9",
        )

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_proxy_that_forwarded_no_header_leaves_the_socket_standing(self):
        self.assertEqual(self.asking(), "127.0.0.1")

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_an_entry_that_names_no_address_stops_the_walk(self):
        # RFC 7239 opaque token: our proxy declined to name the caller; further left is the caller's
        # own writing.
        self.assertEqual(self.asking(forwarded="203.0.113.7, unknown"), "127.0.0.1")

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_one_caller_is_one_counter_however_the_address_is_spelled(self):
        self.assertEqual(
            self.asking(forwarded="2001:0db8:0000:0000:0000:0000:0000:0001"),
            self.asking(forwarded="2001:db8::1"),
        )

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_port_is_not_part_of_who_is_asking(self):
        # Counted whole, host:port would hand one caller a fresh budget per connection.
        self.assertEqual(self.asking(forwarded="203.0.113.7:51830"), "203.0.113.7")
        self.assertEqual(self.asking(forwarded="[2001:db8::1]:51830"), "2001:db8::1")

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_bracket_never_closed_names_nobody(self):
        self.assertEqual(self.asking(forwarded="203.0.113.7, [2001:db8::1"), "127.0.0.1")

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_caller_written_the_other_way_round_is_the_same_caller(self):
        # A dual-stack socket reports one caller as ::ffff:a.b.c.d or as a.b.c.d.
        self.assertEqual(self.asking(forwarded="::ffff:203.0.113.7"), "203.0.113.7")

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_proxy_reached_over_the_other_loopback_is_still_the_proxy(self):
        self.assertEqual(self.asking(remote="::1", forwarded="203.0.113.7"), "203.0.113.7")

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_chain_longer_than_anybody_declares_is_not_walked_to_the_end(self):
        # Bounded: a header stuffed with thousands of entries costs one short walk.
        forwarded = ", ".join(["203.0.113.7"] + ["127.0.0.1"] * 40)
        self.assertEqual(self.asking(forwarded=forwarded), "127.0.0.1")

    @override_settings(TRUSTED_PROXIES=["10.0.0.0/8"])
    def test_a_network_may_be_named_instead_of_an_address(self):
        self.assertEqual(
            self.asking(remote="10.4.5.6", forwarded="203.0.113.7"),
            "203.0.113.7",
        )

    @override_settings(TRUSTED_PROXIES=["not-an-address"])
    def test_an_entry_nobody_can_read_narrows_what_is_trusted(self):
        # The settings refuse to start on one of these; written by hand, trust nothing rather than
        # raise mid-request.
        self.assertEqual(
            self.asking(remote="127.0.0.1", forwarded="203.0.113.7"),
            "127.0.0.1",
        )

    @override_settings(TRUSTED_PROXIES=["0.0.0.0/0"])
    def test_naming_every_address_there_is_names_none(self):
        self.assertEqual(
            self.asking(remote="198.51.100.9", forwarded="203.0.113.7"),
            "198.51.100.9",
        )

    @override_settings(TRUSTED_PROXIES=LOOPBACK)
    def test_a_request_carrying_no_address_at_all_is_still_not_counted(self):
        # A unix socket carries no address: an empty subject that reads a header would lift every
        # limit.
        self.assertEqual(self.asking(remote="", forwarded="203.0.113.7"), "")


class NobodyReadsTheSocketDirectlyTests(SimpleTestCase):
    """The six sites go through the helper, and no seventh grows back.

    Read off the source: the spelling must be absent outside the one module entitled to it.
    """

    def test_only_the_throttle_module_reads_remote_addr(self):
        root = Path(__file__).resolve().parent.parent.parent
        entitled = root / "moviebuff" / "throttle.py"
        # A virtualenv holds files that read this legitimately: found by its own marker, since docs
        # say venv and this machine .venv.
        environments = {marker.parent for marker in root.glob("*/pyvenv.cfg")}
        found = []
        for source in root.glob("**/*.py"):
            if source == entitled or "/tests/" in str(source):
                continue
            # A hidden directory is not ours, and may hold another copy of the whole tree.
            if any(part.startswith(".") for part in source.relative_to(root).parts):
                continue
            if any(environment in source.parents for environment in environments):
                continue
            tree = ast.parse(source.read_text(), filename=str(source))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and node.value == "REMOTE_ADDR":
                    found.append(f"{source.relative_to(root)}:{node.lineno}")
        self.assertEqual(found, [])
