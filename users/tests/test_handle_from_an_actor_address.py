"""Reading a name out of an actor's address: Takahē (so NeoDB) writes ``/@alice@their.host/``.

No fediverse name holds an ``@``: what follows the first one is the host saying itself again.
"""

from django.test import SimpleTestCase

from fedi.selectors import _handle_of

ADDRESSES = [
    ("https://eggplant.place/@retiolus@eggplant.place/", "retiolus", "eggplant.place"),
    ("https://neodb.social/@ericj@neodb.social/", "ericj", "neodb.social"),
    ("https://mamot.fr/users/retiolus", "retiolus", "mamot.fr"),
    ("https://bookwyrm.social/user/thelazyreader", "thelazyreader", "bookwyrm.social"),
    ("https://mastodon.social/users/Gargron", "Gargron", "mastodon.social"),
    ("https://peer.example/@alice", "alice", "peer.example"),
]


class HandleFromAnAddressTests(SimpleTestCase):
    def test_the_cards_reader_reads_every_shape_the_same_way(self):
        for address, name, host in ADDRESSES:
            with self.subTest(address=address):
                self.assertEqual(_handle_of(address), (name, host))
