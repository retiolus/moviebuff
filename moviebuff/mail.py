"""E-mail from this server, when its operator gave it a mail server to send through.

Every message is optional. A server without ``EMAIL_HOST`` sends nothing and
says so in its log, and whoever it would have written to reads the same thing
on a page; nothing a person does is refused or held up for want of e-mail.
Sending happens out of band, once the change it tells of is committed, so a
slow or broken mail server costs a worker, never a page.
"""

from django.conf import settings
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import translation

from moviebuff.logs import log_evt


def can_send() -> bool:
    return bool(settings.EMAIL_HOST)


def send_later(
    *, to: str, template: str, context: dict, language: str, purpose: str, then=None
) -> bool:
    """Write ``template`` to ``to`` in ``language`` once the transaction commits.

    ``template`` names two files, ``<template>_subject.txt`` and
    ``<template>.txt``. ``purpose`` names the message in the log, which never
    holds the address. ``then`` is a task signature called with whether the
    mail server took the message, once it is done trying. Returns whether a
    message was queued.
    """
    if not to:
        return False
    if not can_send():
        log_evt("mail.not_configured", purpose=purpose)
        return False
    with translation.override(language or settings.LANGUAGE_CODE):
        subject = " ".join(render_to_string(f"{template}_subject.txt", context).split())
        body = render_to_string(f"{template}.txt", context).strip() + "\n"
    transaction.on_commit(lambda: _queue(to, subject, body, purpose, then))
    return True


def _queue(to: str, subject: str, body: str, purpose: str, then) -> None:
    from moviebuff.tasks import send_mail

    try:
        send_mail.apply_async(args=[to, subject, body, purpose], link=then)
    except Exception as exc:  # a broker that is down loses this one message
        log_evt("mail.enqueue.failed", level="WARNING", purpose=purpose, error=type(exc).__name__)
