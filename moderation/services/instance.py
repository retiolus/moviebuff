"""What the staff says on the server's behalf: its rules, its About page, its announcements."""

import uuid

from django.core.cache import cache
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from ..models import Announcement, AnnouncementDismissal, InstanceInfo, ModerationAction, ServerRule
from ..selectors import ANNOUNCEMENTS_GENERATION
from .log import record

INSTANCE_FIELDS = (
    "description",
    "contact_email",
    "authorities_email",
    "contact_username",
    "publisher",
    "publication_director",
    "host",
    "terms",
    "privacy",
)


@transaction.atomic
def rule_create(*, by, text: str, hint: str = "") -> ServerRule:
    last = ServerRule.objects.filter(retired_at__isnull=True).aggregate(last=Max("position"))
    rule = ServerRule(
        position=(last["last"] or 0) + 1,
        text=text.strip(),
        hint=hint.strip(),
    )
    rule.full_clean()
    rule.save()
    record(
        by=by,
        kind=ModerationAction.Kind.RULE_CREATED,
        target_label=rule.text,
        target_ref=f"rule:{rule.pk}",
    )
    return rule


@transaction.atomic
def rule_update(*, by, rule: ServerRule, text: str, hint: str = "") -> ServerRule:
    """Reword a rule. Reports and decisions that cited it cite the new wording."""
    rule = ServerRule.objects.select_for_update().get(pk=rule.pk)
    before = (rule.text, rule.hint)
    rule.text, rule.hint = text.strip(), hint.strip()
    rule.full_clean()
    rule.save()
    if before != (rule.text, rule.hint):
        record(
            by=by,
            kind=ModerationAction.Kind.RULE_CHANGED,
            target_label=rule.text,
            target_ref=f"rule:{rule.pk}",
            data={"before": before[0]} if before[0] != rule.text else {},
        )
    return rule


@transaction.atomic
def rule_move(*, by, rule: ServerRule, up: bool) -> bool:
    """Swap ``rule`` with the one above or below it. Returns whether it moved."""
    rules = list(ServerRule.objects.select_for_update().filter(retired_at__isnull=True))
    index = next((i for i, other in enumerate(rules) if other.pk == rule.pk), None)
    if index is None:
        return False
    neighbour = index - 1 if up else index + 1
    if not 0 <= neighbour < len(rules):
        return False
    rules[index], rules[neighbour] = rules[neighbour], rules[index]
    for position, each in enumerate(rules, start=1):
        if each.position != position:
            ServerRule.objects.filter(pk=each.pk).update(position=position)
    record(
        by=by,
        kind=ModerationAction.Kind.RULE_MOVED,
        target_label=rule.text,
        target_ref=f"rule:{rule.pk}",
        data={"to": neighbour + 1},
    )
    return True


@transaction.atomic
def rule_retire(*, by, rule: ServerRule) -> bool:
    """Take a rule off the list, keeping it for what already cites it."""
    updated = ServerRule.objects.filter(pk=rule.pk, retired_at__isnull=True).update(
        retired_at=timezone.now()
    )
    if updated:
        record(
            by=by,
            kind=ModerationAction.Kind.RULE_RETIRED,
            target_label=rule.text,
            target_ref=f"rule:{rule.pk}",
        )
    return bool(updated)


@transaction.atomic
def instance_update(*, by, **fields) -> InstanceInfo:
    """Change what the About page and its companions say; date the terms and policy that changed."""
    info, _created = InstanceInfo.objects.select_for_update().get_or_create(pk=1)
    if "contact_username" in fields:
        fields["contact_username"] = (fields["contact_username"] or "").strip().lstrip("@")
    changed = [
        name
        for name in INSTANCE_FIELDS
        if name in fields and getattr(info, name) != (fields[name] or "").strip()
    ]
    for name in changed:
        setattr(info, name, (fields[name] or "").strip())
    today = timezone.localdate()
    if "terms" in changed:
        info.terms_updated_on = today
    if "privacy" in changed:
        info.privacy_updated_on = today
    info.full_clean()
    info.save()
    if changed:
        record(
            by=by,
            kind=ModerationAction.Kind.INSTANCE_CHANGED,
            target_label="about",
            data={"fields": changed},
        )
    return info


def _forget_live_announcements() -> None:
    """Move every reader on to a fresh list once the change is committed.

    By a new generation rather than by deleting the list: a reader that read the
    table before the commit and writes its list after it writes it under the old
    generation, where nobody looks any more. A random token, set rather than
    counted, so that it neither expires nor loses a bump to a concurrent one.
    """
    transaction.on_commit(lambda: cache.set(ANNOUNCEMENTS_GENERATION, uuid.uuid4().hex, None))


@transaction.atomic
def announcement_publish(*, by, text: str, starts_at=None, ends_at=None):
    announcement = Announcement(
        text=text.strip(),
        starts_at=starts_at or timezone.now(),
        ends_at=ends_at,
        created_by=by,
    )
    announcement.full_clean()
    announcement.save()
    _forget_live_announcements()
    record(
        by=by,
        kind=ModerationAction.Kind.ANNOUNCEMENT_PUBLISHED,
        target_label=announcement.text[:255],
        target_ref=f"announcement:{announcement.pk}",
    )
    return announcement


@transaction.atomic
def announcement_update(*, by, announcement, text: str, starts_at, ends_at):
    announcement = Announcement.objects.select_for_update().get(pk=announcement.pk)
    announcement.text = text.strip()
    announcement.starts_at, announcement.ends_at = starts_at, ends_at
    announcement.full_clean()
    announcement.save()
    _forget_live_announcements()
    record(
        by=by,
        kind=ModerationAction.Kind.ANNOUNCEMENT_CHANGED,
        target_label=announcement.text[:255],
        target_ref=f"announcement:{announcement.pk}",
    )
    return announcement


@transaction.atomic
def announcement_end(*, by, announcement) -> bool:
    """Take an announcement down now; one that has not begun never shows. Returns whether it ran."""
    announcement = Announcement.objects.select_for_update().get(pk=announcement.pk)
    now = timezone.now()
    if announcement.is_over(now):
        return False
    announcement.ends_at = max(now, announcement.starts_at)
    announcement.save(update_fields=["ends_at", "updated_at"])
    _forget_live_announcements()
    record(
        by=by,
        kind=ModerationAction.Kind.ANNOUNCEMENT_ENDED,
        target_label=announcement.text[:255],
        target_ref=f"announcement:{announcement.pk}",
    )
    return True


def announcement_dismiss(*, user, announcement_ids) -> None:
    """Keep on ``user``'s account that they closed these, so no device of theirs shows them."""
    known = AnnouncementDismissal.objects.filter(user=user, announcement_id__in=announcement_ids)
    have = set(known.values_list("announcement_id", flat=True))
    AnnouncementDismissal.objects.bulk_create(
        (
            AnnouncementDismissal(user=user, announcement_id=pk)
            for pk in set(announcement_ids) - have
        ),
        # Two closings from one member crossing each other, a form sent twice.
        ignore_conflicts=True,
    )
