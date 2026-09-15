"""A signed fetch is signed for the host it is aimed at, and only where asked for.

The key this server signs its own fetches with is read from settings once and
then kept on the module (``fedi.utils._signed_fetch_actor``). Settings put
themselves back; that cache does not. So a test that makes one signed fetch has
to empty it again, or every later signed fetch in the run is signed with the key
generated here whatever the settings say, and a server with no key configured
can never again be caught refusing to sign.
"""

from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import SimpleTestCase, override_settings

from fedi import utils
from fedi.utils import signed_get

PEER = "https://example.com/x"


def _gen_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


@override_settings(
    FEDI_SIGNED_FETCH_ENABLED=True,
    FEDI_SIGNED_FETCH_HOSTS=["example.com"],
    FEDI_SIGNED_FETCH_KEY_ID="https://local/actor",
)
class SignedFetchTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # 2048 bits is slow enough that two tests should not each pay for it,
        # and a call at module level would charge it to every run in the
        # repository, whether this file was selected or not.
        cls.enterClassContext(override_settings(FEDI_SIGNED_FETCH_PRIVATE_KEY=_gen_key()))

    def setUp(self):
        utils._signed_fetch_actor = None
        self.addCleanup(setattr, utils, "_signed_fetch_actor", None)

    @patch("fedi.utils.requests.get")
    def test_signed_get_adds_signature(self, mock_get):
        signed_get(PEER, headers={"Accept": "application/json"})

        self.assertTrue(mock_get.called)
        headers = mock_get.call_args.kwargs["headers"]
        # The host is signed over, so it is sent rather than left to whatever
        # the connection happens to be opened against.
        self.assertEqual(headers["Host"], "example.com")
        self.assertIn("Signature", headers)

    @override_settings(FEDI_SIGNED_FETCH_ENABLED=False)
    @patch("fedi.utils.requests.get")
    def test_signed_get_disabled(self, mock_get):
        signed_get(PEER)

        headers = mock_get.call_args.kwargs["headers"]
        self.assertNotIn("Signature", headers)
