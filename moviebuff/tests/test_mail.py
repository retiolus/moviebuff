"""E-mail through the operator's mail server: sent after the commit, never required."""

import smtplib
import socket
import ssl
from unittest.mock import patch

from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings

from moviebuff.mail import EmailBackend, can_send, send_later
from moviebuff.tasks import send_mail

ONE_MESSAGE = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "OPTIONS": {
            "loaders": [
                (
                    "django.template.loaders.locmem.Loader",
                    {
                        "hello_subject.txt": "{% load i18n %}{% translate 'Settings' %}\n",
                        "hello.txt": "Hello {{ name }}\n\n",
                    },
                )
            ]
        },
    }
]


@override_settings(TEMPLATES=ONE_MESSAGE)
class SendingTests(TestCase):
    def send(self, **extra):
        arguments = {
            "to": "ann@example.org",
            "template": "hello",
            "context": {"name": "Ann"},
            "language": "fr",
            "purpose": "test",
        }
        return send_later(**(arguments | extra))

    @override_settings(EMAIL_HOST="")
    def test_a_server_without_a_mail_server_sends_nothing_and_says_so(self):
        with self.assertLogs("fedi", "INFO") as said, self.captureOnCommitCallbacks(execute=True):
            queued = self.send()

        self.assertFalse(can_send())
        self.assertFalse(queued)
        self.assertEqual(mail.outbox, [])
        self.assertIn("mail.not_configured", said.output[0])
        self.assertNotIn("ann@example.org", said.output[0])

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_the_message_leaves_once_the_change_is_committed_in_the_reader_s_language(self):
        with self.captureOnCommitCallbacks() as waiting:
            self.assertTrue(self.send())
            self.assertEqual(mail.outbox, [])

        for callback in waiting:
            callback()

        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(
            (sent.to, sent.subject, sent.body), (["ann@example.org"], "Paramètres", "Hello Ann\n")
        )

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_nobody_to_write_to_is_nothing_to_send(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.assertFalse(self.send(to=""))

        self.assertEqual(mail.outbox, [])


class DeliveryTests(SimpleTestCase):
    def test_an_address_the_server_refuses_is_not_tried_again(self):
        refused = smtplib.SMTPRecipientsRefused({"ann@example.org": (550, b"no")})

        with (
            patch("moviebuff.tasks.mail.send_mail", side_effect=refused) as sending,
            self.assertLogs("fedi", "WARNING") as said,
        ):
            self.assertFalse(send_mail.apply(args=["ann@example.org", "S", "B", "test"]).get())

        self.assertEqual(sending.call_count, 1)
        self.assertIn("mail.refused", said.output[0])
        self.assertNotIn("ann@example.org", "".join(said.output))

    def test_a_mail_server_that_does_not_answer_is_tried_again_then_given_up(self):
        with (
            patch("moviebuff.tasks.mail.send_mail", side_effect=TimeoutError) as sending,
            self.assertLogs("fedi", "WARNING") as said,
        ):
            outcome = send_mail.apply(args=["ann@example.org", "S", "B", "test"])

        self.assertEqual(sending.call_count, 4)
        self.assertFalse(outcome.get(propagate=False))
        self.assertIn("mail.failed", said.output[-1])


class CertificateNameTests(SimpleTestCase):
    """The name a mail server's certificate is checked against, on each way in."""

    def checked_name(self, host: str, *, use_ssl: bool = False) -> ssl.SSLSocket:
        """Open a connection to ``host`` and wrap a socket as smtplib would.

        Nothing is dialled: the SMTP class is replaced, and the context it is
        handed wraps an unconnected socket, which keeps the name it was told to
        check without shaking hands.
        """
        backend = EmailBackend(
            host=host, port=465 if use_ssl else 587, use_tls=not use_ssl, use_ssl=use_ssl
        )
        dialled = "SMTP_SSL" if use_ssl else "SMTP"
        with patch(f"django.core.mail.backends.smtp.smtplib.{dialled}") as server:
            backend.open()
        if use_ssl:
            context = server.call_args.kwargs["context"]
        else:
            context = server.return_value.starttls.call_args.kwargs["context"]
        unconnected = socket.socket()
        self.addCleanup(unconnected.close)
        wrapped = context.wrap_socket(unconnected, server_hostname=host)
        self.addCleanup(wrapped.close)
        return wrapped

    def assertVerified(self, wrapped: ssl.SSLSocket) -> None:
        self.assertEqual(wrapped.context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(wrapped.context.check_hostname)

    @override_settings(EMAIL_HOST="127.0.0.1", EMAIL_TLS_SERVER_NAME="mail.example.org")
    def test_a_mail_server_on_this_machine_is_checked_against_the_name_given(self):
        for use_ssl in (False, True):
            with self.subTest(use_ssl=use_ssl):
                wrapped = self.checked_name("127.0.0.1", use_ssl=use_ssl)

                self.assertEqual(wrapped.server_hostname, "mail.example.org")
                self.assertVerified(wrapped)

    @override_settings(EMAIL_HOST="127.0.0.1", EMAIL_TLS_SERVER_NAME="mail.example.org")
    def test_any_other_mail_server_is_checked_against_its_own_name(self):
        for use_ssl in (False, True):
            with self.subTest(use_ssl=use_ssl):
                wrapped = self.checked_name("smtp.example.org", use_ssl=use_ssl)

                self.assertEqual(wrapped.server_hostname, "smtp.example.org")
                self.assertVerified(wrapped)

    @override_settings(EMAIL_HOST="127.0.0.1", EMAIL_TLS_SERVER_NAME="")
    def test_without_a_name_the_host_dialled_is_the_one_checked(self):
        for use_ssl in (False, True):
            with self.subTest(use_ssl=use_ssl):
                wrapped = self.checked_name("127.0.0.1", use_ssl=use_ssl)

                self.assertEqual(wrapped.server_hostname, "127.0.0.1")
                self.assertVerified(wrapped)
