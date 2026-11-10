"""Reading a name out of an actor's address, whichever way a server writes one.

Mastodon writes ``/users/alice``, BookWyrm ``/user/alice``, and Takahē — so every
NeoDB instance — writes ``/@alice@their.host/``, the whole handle in one path
segment. Read as a name, that last one gives ``alice@their.host``, and the link
this server builds from it asks for ``/remote/their.host/alice@their.host``,
which is nobody: searching for a NeoDB account found it, and clicking the result
answered Page not found.

No fediverse name may hold an ``@``, so what follows the first one is the host
saying itself a second time.
"""

from django.test import SimpleTestCase

from fedi.selectors import _handle_of
from users.views import _parse_actor_handle

ADDRESSES = [
    ("https://eggplant.place/@retiolus@eggplant.place/", "retiolus", "eggplant.place"),
    ("https://neodb.social/@ericj@neodb.social/", "ericj", "neodb.social"),
    ("https://mamot.fr/users/retiolus", "retiolus", "mamot.fr"),
    ("https://bookwyrm.social/user/thelazyreader", "thelazyreader", "bookwyrm.social"),
    ("https://mastodon.social/users/Gargron", "Gargron", "mastodon.social"),
    ("https://peer.example/@alice", "alice", "peer.example"),
]


class HandleFromAnAddressTests(SimpleTestCase):
    def test_the_search_reads_every_shape_the_same_way(self):
        for address, name, host in ADDRESSES:
            with self.subTest(address=address):
                self.assertEqual(_parse_actor_handle(address), (name, host))

    def test_the_cards_reader_reads_them_the_same_way(self):
        # Two readers, written apart, and only one of them had ever met a
        # Takahē address. They agree now.
        for address, name, host in ADDRESSES:
            with self.subTest(address=address):
                self.assertEqual(_handle_of(address), (name, host))

    def test_a_name_handed_in_is_trimmed_too(self):
        # Whatever stored the doubled form before today hands it back here.
        self.assertEqual(
            _parse_actor_handle("https://eggplant.place/@x/", "retiolus@eggplant.place"),
            ("retiolus", "eggplant.place"),
        )

    def test_an_address_with_no_name_in_it_yields_none(self):
        self.assertEqual(_parse_actor_handle("https://peer.example/"), ("", "peer.example"))
