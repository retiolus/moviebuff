"""E-mail through the operator's mail server: sent after the commit, never required."""

import smtplib
from unittest.mock import patch

from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings

from moviebuff.mail import can_send, send_later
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
