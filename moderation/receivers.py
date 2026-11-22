"""Alerts the staff for what other apps signal (reports, held mentions, sign-ups, worker start).

Signals, because none of those apps may import this one.
"""

from celery.signals import worker_ready
from django.dispatch import receiver
from django.urls import reverse

from fedi.services.reports import report_filed
from fedi.services.spam import mention_held
from notifications.models import Notification
from notifications.services import local_brief, remote_brief, user_behind
from users.services import joined_unapproved, sign_up_waiting

from .services.alerts import alert, held_key, report_key, sign_up_key


def _named(who: dict, address: str) -> dict:
    """Keep of a brief what an alert's line shows, never a link; an unread account is named by its
    address.
    """
    named = {key: who.get(key) or "" for key in ("name", "handle", "avatar")}
    if not named["name"] and not named["handle"]:
        named["name"] = address
    return named


@receiver(report_filed, dispatch_uid="moderation.alert_report")
def alert_report(sender, report, **kwargs):
    """A report came in: named by the account it is about, as it showed itself then."""
    # Whoever filed it knows; staff do not judge a report about themselves, nor an appeal against
    # their own decision.
    reported = user_behind(report.account)
    left_out = {report.reporter_id, reported.pk if reported else None}
    alert(
        Notification.ALERT_REPORT,
        key=report_key(report),
        url=reverse("moderation_report", args=[report.pk]),
        who=_named(report.account_shown, report.account),
        unless=lambda user: user.pk in left_out,
    )


@receiver(mention_held, dispatch_uid="moderation.alert_held")
def alert_held(sender, held, **kwargs):
    """A mention was held as possible spam, named by who sent it."""
    key = held_key(held.held_sender, held.held_note_id or f"#{held.pk}")
    alert(
        Notification.ALERT_HELD,
        key=key,
        # Held again once answered (an edit, a redelivery): news again.
        renew=True,
        url=reverse("moderation_held"),
        who=_named(remote_brief(held.held_actor), held.held_sender),
    )


@receiver(sign_up_waiting, dispatch_uid="moderation.alert_sign_up")
def alert_sign_up(sender, asked, **kwargs):
    """A sign-up waits for a moderator's answer."""
    alert(
        Notification.ALERT_SIGN_UP,
        key=sign_up_key(asked),
        url=reverse("moderation_sign_ups"),
        who={"name": asked.username, "handle": f"@{asked.username}"},
    )


@receiver(joined_unapproved, dispatch_uid="moderation.alert_joined")
def alert_joined(sender, member, **kwargs):
    """Somebody has an account here whom nobody on the staff let in."""
    alert(
        Notification.ALERT_JOINED,
        key=f"joined:{member.pk}",
        url=reverse("moderation_local_account", args=[member.get_username()]),
        who=_named(local_brief(member), member.get_username()),
    )


@worker_ready.connect(dispatch_uid="moderation.release_on_start")
def check_for_release_on_start(**kwargs):
    """Queue a look for a newer release as a worker starts: an upgrade makes it due.

    Queued, so a slow Codeberg never holds up a worker.
    """
    from .tasks import check_for_release

    check_for_release.delay()
