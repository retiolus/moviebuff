"""Stand-ins for what a peer answers, so no test reaches the network.

`fetch_actor` checks the address it is about to dial and reads the answer as a
bounded stream, so a mock that only knows how to `.json()` is not enough.
"""

import base64
import datetime
import hashlib
import io
import json
import os
import socket
import ssl
import tempfile
import threading
import time
from email.utils import formatdate
from functools import cache
from unittest.mock import Mock, patch

import requests
import urllib3
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

# Any address that is neither private nor loopback will do.
A_PUBLIC_ADDRESS = "93.184.216.34"

# What a delivery carries when the test stands in for its verification: shaped
# like a signature, since the inbox turns away one it cannot read at all.
A_SIGNATURE = 'keyId="https://remote.example/users/bob#main-key",signature="c2ln"'


class ServedBody:
    """A body streamed the way :func:`fedi.utils.read_capped` reads one."""

    def __init__(self, body: bytes):
        self._body = io.BytesIO(body)

    def read1(self, amt: int = -1, decode_content: bool | None = None) -> bytes:
        return self._body.read1(amt)


def streamed_answer(raw: bytes, *, encoding: str | None = None) -> requests.Response:
    """Return a 200 a peer streams, ``raw`` as sent and decoded as ``encoding`` says."""
    answer = requests.Response()
    answer.status_code = 200
    answer.headers["Content-Type"] = "application/activity+json"
    answer.raw = urllib3.HTTPResponse(
        body=io.BytesIO(raw),
        headers={"Content-Encoding": encoding} if encoding else {},
        status=200,
        preload_content=False,
    )
    answer.signed_by = None
    return answer


class Dripping:
    """A body sent a byte at a time, each one ``STEP`` seconds after the last."""

    STEP = 5.0

    def __init__(self, served, clock):
        self._served = served
        self._clock = clock

    @staticmethod
    def clock():
        now = [0.0]

        def monotonic():
            return now[0]

        monotonic.now = now
        return monotonic

    def read1(self, amt=-1, decode_content=None):
        self._clock.now[0] += self.STEP
        return self._served.read1(1)

    def read(self, amt=None, decode_content=None):
        """All of it, which is what a read of a given length waits for."""
        body = b""
        while chunk := self.read1():
            body += chunk
        return body


def actor_response(document):
    """Return a response shaped the way `fetch_actor` reads one."""
    response = Mock()
    response.status_code = 200
    response.headers = {"Content-Type": "application/activity+json; charset=utf-8"}
    response.raise_for_status.return_value = None
    response.raw = ServedBody(json.dumps(document).encode())
    response.json.return_value = document
    return response


def a_redirect_to(location, status=301):
    """Return the answer a server gives when the thing is one door along."""
    response = Mock()
    response.status_code = status
    response.headers = {"Location": location}
    response.raise_for_status.return_value = None
    return response


def resolving_publicly():
    """Make the names a test dials look like hosts on the public internet."""
    return patch(
        "fedi.utils.socket.getaddrinfo",
        return_value=[(socket.AF_INET, None, None, "", (A_PUBLIC_ADDRESS, 443))],
    )


@cache
def _a_key():
    """Return one key pair for every peer a test invents: minting one costs time."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class APeer:
    """An account on another server, holding a key of its own and signing GETs to us."""

    def __init__(self, actor_id):
        self.actor_id = actor_id
        self.key_id = f"{actor_id}#main-key"
        public = _a_key().public_key()
        self.public_key_pem = public.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode()

    def document(self):
        """Return the actor document its server serves, key included."""
        return {
            "id": self.actor_id,
            "type": "Person",
            "inbox": f"{self.actor_id}/inbox",
            "publicKey": {
                "id": self.key_id,
                "owner": self.actor_id,
                "publicKeyPem": self.public_key_pem,
            },
        }

    def signs(self, target, *, covered="(request-target) host date", host="example.com", **sent):
        """Return what a GET to ``target`` carries, signed over ``covered``.

        ``sent`` overrides a header as sent — a stale ``date``, say — and
        ``signature`` replaces the signature itself.
        """
        values = {"host": host, "date": formatdate(usegmt=True), **sent}
        return {
            "HTTP_ACCEPT": "application/activity+json",
            "HTTP_DATE": values["date"],
            "HTTP_SIGNATURE": self._signature(f"get {target}", covered, values),
        }

    def delivers(
        self, path, body, *, covered="(request-target) host date digest", key_id=None, **sent
    ):
        """Return the headers a delivery of ``body`` to ``path`` carries, signed as asked."""
        digest = "SHA-256=" + base64.b64encode(hashlib.sha256(body).digest()).decode()
        values = {"host": "example.com", "date": formatdate(usegmt=True), "digest": digest, **sent}
        return {
            "Host": values["host"],
            "Date": values["date"],
            "Digest": digest,
            "Content-Type": "application/activity+json",
            "Signature": self._signature(f"post {path}", covered, values, key_id=key_id),
        }

    def _signature(self, request_target, covered, values, *, key_id=None):
        """Return the ``Signature`` header over ``covered``, or the one ``values`` stands in."""
        lines = [
            f"{name}: {request_target if name == '(request-target)' else values[name]}"
            for name in covered.split()
        ]
        signature = (
            values.get("signature")
            or base64.b64encode(
                _a_key().sign("\n".join(lines).encode(), padding.PKCS1v15(), hashes.SHA256())
            ).decode()
        )
        return (
            f'keyId="{key_id or self.key_id}",algorithm="rsa-sha256",'
            f'headers="{covered}",signature="{signature}"'
        )


class HeaderDrip:
    """A TLS server on this machine that answers, then sends its headers a byte at a time.

    Each byte comes well inside any read timeout, so only a bound on the whole
    exchange stops a fetch before the headers end, ``seconds`` after they begin.
    The server is trusted through ``REQUESTS_CA_BUNDLE`` while the context is
    held; dial it as ``https://drip.test:<port>/...`` at ``127.0.0.1``.
    """

    STEP = 0.05

    def __init__(self, seconds: float, body: bytes = b"{}"):
        self.seconds = seconds
        self.body = body

    def __enter__(self):
        self._dir = tempfile.TemporaryDirectory()
        cert, key = _a_certificate(self._dir.name)
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(cert, key)
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._serve, args=(context,), daemon=True).start()
        self._trust = patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": cert})
        self._trust.start()
        return self

    def __exit__(self, *exc):
        self._trust.stop()
        self._listener.close()
        self._dir.cleanup()

    def url(self, path: str) -> str:
        return f"https://drip.test:{self.port}{path}"

    def _serve(self, context):
        while True:
            try:
                raw, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(context, raw), daemon=True).start()

    def _answer(self, context, raw):
        try:
            with context.wrap_socket(raw, server_side=True) as conn:
                asked = b""
                while b"\r\n\r\n" not in asked and (chunk := conn.recv(4096)):
                    asked += chunk
                conn.sendall(b"HTTP/1.1 200 OK\r\nX-Drip: ")
                ends = time.monotonic() + self.seconds
                while time.monotonic() < ends:
                    conn.sendall(b"a")
                    time.sleep(self.STEP)
                conn.sendall(
                    b"\r\nContent-Type: application/activity+json\r\nContent-Length: "
                    + str(len(self.body)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + self.body
                )
        except OSError:
            pass


def answer(status: bytes, body: bytes, *headers: bytes) -> bytes:
    """Return an HTTP answer as it goes down the wire, ``body`` as given."""
    return b"\r\n".join(
        [
            b"HTTP/1.1 " + status,
            b"Content-Length: " + str(len(body)).encode(),
            b"Connection: close",
            *headers,
            b"",
            body,
        ]
    )


class AnsweringPeer(HeaderDrip):
    """A TLS server on this machine that takes a request whole, then sends an answer as is.

    ``answer`` by default and what ``at`` holds for the path asked; the paths it was
    asked for pile up in ``asked``.
    """

    def __init__(self, answer: bytes, *, at: dict[str, bytes] | None = None):
        super().__init__(0)
        self.answer = answer
        self.at = at or {}
        self.asked: list[str] = []

    def _answer(self, context, raw):
        try:
            with context.wrap_socket(raw, server_side=True) as conn:
                asked = b""
                while b"\r\n\r\n" not in asked and (chunk := conn.recv(65536)):
                    asked += chunk
                head, _, rest = asked.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                while len(rest) < length and (chunk := conn.recv(65536)):
                    rest += chunk
                path = head.split(b" ", 2)[1].decode()
                self.asked.append(path)
                conn.sendall(self.at.get(path, self.answer))
        except OSError:
            pass


def _a_certificate(directory: str) -> tuple[str, str]:
    """Write a self-signed certificate for ``drip.test`` and its key; return their paths."""
    key = _a_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "drip.test")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("drip.test")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = os.path.join(directory, "cert.pem"), os.path.join(directory, "key.pem")
    with open(cert_path, "wb") as out:
        out.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as out:
        out.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
    return cert_path, key_path
