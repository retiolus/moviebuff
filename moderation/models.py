"""Who on this server may moderate it, and the record of what they did.

Roles are Mastodon's: named, ranked by position, each granting a set of
capabilities. Whoever holds one can only manage the roles ranked below it, and
only hand out the capabilities it holds, so nobody can raise themselves or
anybody else above their own station. Superusers stand above every role.
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from fedi.models import FediReport, FediServer

ROLE_NAME_MAX_LENGTH = 64
LOWEST_POSITION = 1
HIGHEST_POSITION = 999


class Capability(models.TextChoices):
    """What a role lets its holders do; ``ADMINISTRATOR`` stands for all of it."""

    ADMINISTRATOR = "administrator", _("Administrator")
    VIEW_DASHBOARD = "view_dashboard", _("See what is waiting")
    VIEW_AUDIT_LOG = "view_audit_log", _("Read the moderation log")
    MANAGE_REPORTS = "manage_reports", _("Handle reports")
    MANAGE_USERS = "manage_users", _("Warn, limit, freeze and suspend accounts")
    DELETE_USER_DATA = "delete_user_data", _("Erase an account and what it posted")
    MANAGE_APPEALS = "manage_appeals", _("Answer appeals")
    MANAGE_FEDERATION = "manage_federation", _("Moderate other servers and their accounts")
    MANAGE_SIGN_UPS = "manage_sign_ups", _("Answer sign-up requests")
    INVITE_USERS = "invite_users", _("Invite people")
    MANAGE_RULES = "manage_rules", _("Edit the rules and the About page")
    MANAGE_ANNOUNCEMENTS = "manage_announcements", _("Publish announcements")
    MANAGE_TAXONOMIES = "manage_taxonomies", _("Hide hashtags")
    MANAGE_SETTINGS = "manage_settings", _("Change this server's settings")
    MANAGE_ROLES = "manage_roles", _("Manage roles and who holds them")
    VIEW_DEVOPS = "view_devops", _("See this server's health")


class Role(models.Model):
    name = models.CharField(max_length=ROLE_NAME_MAX_LENGTH)
    # Higher outranks lower. A holder manages only the roles strictly below
    # their own, which is what keeps two administrators from undoing each other.
    position = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(LOWEST_POSITION), MaxValueValidator(HIGHEST_POSITION)]
    )
    permissions = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-position", "name"]
        constraints = [
            models.UniqueConstraint(Lower("name"), name="moderation_role_unique_name"),
            models.CheckConstraint(
                condition=Q(position__gte=LOWEST_POSITION) & Q(position__lte=HIGHEST_POSITION),
                name="moderation_role_position_in_range",
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        unknown = set(self.permissions) - set(Capability.values)
        if unknown:
            raise ValidationError({"permissions": _("Unknown permission.")})
        self.permissions = sorted(set(self.permissions))
        self.name = self.name.strip()
        if Role.objects.filter(name__iexact=self.name).exclude(pk=self.pk).exists():
            raise ValidationError({"name": _("Another role already has that name.")})

    def capabilities(self) -> frozenset[str]:
        if Capability.ADMINISTRATOR in self.permissions:
            return frozenset(Capability.values)
        return frozenset(self.permissions)


class StaffMember(models.Model):
    """A member holding a role; at most one each, as on Mastodon."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="staff_membership"
    )
    role = models.ForeignKey(Role, on_delete=models.CASCADE, related_name="holders")
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="staff_roles_granted",
    )
    granted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["user__username"]

    def __str__(self):
        return f"{self.user} ({self.role})"


class ServerRule(models.Model):
    """One of this server's rules, shown on the About page, which sign-up links to.

    Retired rather than deleted, so that the log's account of it still reads.
    """

    position = models.PositiveSmallIntegerField(default=0)
    text = models.CharField(max_length=300)
    hint = models.TextField(max_length=1000, blank=True)
    retired_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "pk"]
        constraints = [
            models.CheckConstraint(condition=~Q(text=""), name="moderation_rule_has_a_text"),
        ]

    def __str__(self):
        return self.text or f"#{self.pk}"


class InstanceInfo(models.Model):
    """What this server says about itself: who runs it, how to reach them, its terms.

    One row. Every field may stay empty: a page then says nothing, or says that
    nothing was published, and the server runs as it would anyway. Written once,
    in whatever language the server speaks: the catalogues translate the pages
    around it, never what the staff writes.
    """

    description = models.TextField(blank=True)
    contact_email = models.EmailField(blank=True)
    authorities_email = models.EmailField(blank=True)
    contact_username = models.CharField(max_length=150, blank=True)
    publisher = models.TextField(blank=True)
    publication_director = models.CharField(max_length=200, blank=True)
    host = models.TextField(blank=True)
    terms = models.TextField(blank=True)
    terms_updated_on = models.DateField(null=True, blank=True)
    privacy = models.TextField(blank=True)
    privacy_updated_on = models.DateField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(pk=1), name="moderation_instance_info_is_one"),
        ]

    def __str__(self):
        return "instance"


class Announcement(models.Model):
    """A word from the staff, shown at the top of every page while it runs."""

    text = models.TextField(max_length=1000)
    starts_at = models.DateTimeField(default=timezone.now)
    ends_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="announcements_made",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-starts_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=~Q(text=""), name="moderation_announcement_has_a_text"
            ),
            # Equal is an announcement ended before it began: shown to nobody.
            models.CheckConstraint(
                condition=Q(ends_at__isnull=True) | Q(ends_at__gte=F("starts_at")),
                name="moderation_announcement_ends_after_it_starts",
            ),
        ]

    def __str__(self):
        return self.text[:60]

    def is_over(self, now=None) -> bool:
        """Say whether it will never show again: its end has passed, or came before it began."""
        if self.ends_at is None:
            return False
        return self.ends_at <= (now or timezone.now()) or self.ends_at <= self.starts_at


class AnnouncementDismissal(models.Model):
    """A member who closed an announcement, so that none of their devices shows it again."""

    announcement = models.ForeignKey(
        Announcement, on_delete=models.CASCADE, related_name="dismissals"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="announcement_dismissals"
    )
    dismissed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-dismissed_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["announcement", "user"], name="moderation_dismissed_once"
            ),
        ]

    def __str__(self):
        return f"{self.user} closed #{self.announcement_id}"


class ActionKind(models.TextChoices):
    ROLE_CREATED = "role.created", _("Role created")
    ROLE_CHANGED = "role.changed", _("Role changed")
    ROLE_DELETED = "role.deleted", _("Role deleted")
    ROLE_GRANTED = "role.granted", _("Role given")
    ROLE_REVOKED = "role.revoked", _("Role taken away")
    TWO_FACTOR_OFF = "account.two_factor_off", _("Two-step sign-in turned off")
    RULE_CREATED = "rule.created", _("Rule added")
    RULE_CHANGED = "rule.changed", _("Rule changed")
    RULE_MOVED = "rule.moved", _("Rule moved")
    RULE_RETIRED = "rule.retired", _("Rule retired")
    INSTANCE_CHANGED = "instance.changed", _("About page changed")
    ANNOUNCEMENT_PUBLISHED = "announcement.published", _("Announcement published")
    ANNOUNCEMENT_CHANGED = "announcement.changed", _("Announcement changed")
    ANNOUNCEMENT_ENDED = "announcement.ended", _("Announcement ended")
    REPORT_CLOSED = "report.closed", _("Report closed")
    REPORT_REOPENED = "report.reopened", _("Report reopened")
    REPORT_CHANGED = "report.changed", _("Report recategorised")
    REPORT_FORWARDED = "report.forwarded", _("Report sent on")
    DOMAIN_BLOCKED = "domain.blocked", _("Server blocked")
    DOMAIN_CHANGED = "domain.changed", _("Server block changed")
    DOMAIN_UNBLOCKED = "domain.unblocked", _("Server unblocked")
    DOMAIN_PURGED = "domain.purged", _("Server purged")
    DELIVERY_STOPPED = "server.delivery_stopped", _("Deliveries stopped")
    DELIVERY_RESTARTED = "server.delivery_restarted", _("Deliveries restarted")
    SIGN_UP_ACCEPTED = "sign_up.accepted", _("Sign-up accepted")
    SIGN_UP_REFUSED = "sign_up.refused", _("Sign-up turned down")
    SIGN_UP_DROPPED = "sign_up.dropped", _("Sign-up deleted")
    SIGN_UP_SETTINGS_CHANGED = "sign_up.settings_changed", _("Sign-up settings changed")
    EMAIL_DOMAIN_BLOCKED = "sign_up.email_domain_blocked", _("E-mail provider blocked")
    EMAIL_DOMAIN_UNBLOCKED = "sign_up.email_domain_unblocked", _("E-mail provider unblocked")
    INVITE_CREATED = "invite.created", _("Invitation made")
    INVITE_REVOKED = "invite.revoked", _("Invitation withdrawn")
    ACCOUNT_LIMITED = "account.limited", _("Account limited")
    ACCOUNT_SUSPENDED = "account.suspended", _("Account suspended")
    ACCOUNT_UNBLOCKED = "account.unblocked", _("Account let back")
    ACCOUNT_PURGED = "account.purged", _("Account purged")
    POST_REMOVED = "post.removed", _("Post removed")
    POST_RESTORED = "post.restored", _("Post restored")
    ACCOUNT_WARNED = "account.warned", _("Member warned")
    ACCOUNT_FROZEN = "account.frozen", _("Account frozen")
    ACCOUNT_ERASED = "account.erased", _("Account erased")
    ENTRY_REMOVED = "entry.removed", _("Entry removed")
    REVIEW_REMOVED = "review.removed", _("Review removed")
    APPEAL_ACCEPTED = "appeal.accepted", _("Appeal accepted")
    APPEAL_REJECTED = "appeal.rejected", _("Appeal turned down")
    HASHTAG_HIDDEN = "hashtag.hidden", _("Hashtag hidden")
    HASHTAG_SHOWN = "hashtag.shown", _("Hashtag shown again")
    MENTION_RELEASED = "mention.released", _("Held mention released")
    MENTION_REJECTED = "mention.rejected", _("Held mention rejected")
    SPAM_SETTINGS_CHANGED = "mention.filter_changed", _("Mention filter changed")


class ModerationAction(models.Model):
    """One thing a moderator did, written by the service that did it.

    Rows are added and never changed, except by the retention sweep that strips
    who and what from the old ones. The labels are copies taken at the time, so
    an entry still reads after its target or its author is gone.
    """

    Kind = ActionKind

    by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="moderation_actions",
    )
    by_label = models.CharField(max_length=150, blank=True)
    kind = models.CharField(max_length=40, choices=ActionKind.choices)
    target_label = models.CharField(max_length=255, blank=True)
    target_ref = models.CharField(max_length=500, blank=True)
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["kind", "-created_at"])]
        constraints = [
            models.CheckConstraint(
                condition=Q(kind__in=ActionKind.values),
                name="moderation_action_known_kind",
            ),
        ]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.by_label} {self.kind} {self.target_label}"


# How long a moderator's note on a report may run. Mastodon's.
REPORT_NOTE_MAX = 2000


class ReportNote(models.Model):
    """What a moderator wrote on a report for the others: never shown to anybody else."""

    report = models.ForeignKey(FediReport, on_delete=models.CASCADE, related_name="notes")
    by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="report_notes",
    )
    # A copy, so the note still says who wrote it once they are gone.
    by_label = models.CharField(max_length=150, blank=True)
    text = models.TextField(max_length=REPORT_NOTE_MAX)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["created_at", "pk"]

    def __str__(self):
        return f"Note on #{self.report_id} by {self.by_label}"


class Notice(models.Model):
    """A notice sent through the public form, by somebody who may have no account here.

    What the Digital Services Act (art. 16) asks a notice to carry: where the
    content is, why it is reported, who sends it and that they believe it
    accurate. The name and address may be left out for the sexual abuse of a
    child, where the law does not ask for them. Whoever sent it reads where it
    stands at a private address, and is written to as well when the server can
    send e-mail.
    """

    report = models.OneToOneField(FediReport, on_delete=models.CASCADE, related_name="notice")
    name = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    # What the sender read the form in, which is what they are written to in.
    language = models.CharField(max_length=10, blank=True)
    child_abuse = models.BooleanField(default=False)
    # Each address as it was pasted.
    locations = models.JSONField(default=list, blank=True)
    # The private address's key. Empty once the notice is old enough to be
    # kept without whom it came from.
    token = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    receipt_sent_at = models.DateTimeField(null=True, blank=True)
    decision_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["token"], condition=~Q(token=""), name="moderation_notice_token_unique"
            ),
            models.CheckConstraint(
                condition=Q(child_abuse=True) | ~Q(name="") & ~Q(email="") | Q(token=""),
                name="moderation_notice_names_its_sender",
            ),
        ]

    def __str__(self):
        return f"Notice #{self.report_id}"


class ServerNote(models.Model):
    """What a moderator wrote about another server for the others: never shown to anybody else."""

    server = models.ForeignKey(FediServer, on_delete=models.CASCADE, related_name="notes")
    by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="server_notes",
    )
    by_label = models.CharField(max_length=150, blank=True)
    text = models.TextField(max_length=REPORT_NOTE_MAX)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["created_at", "pk"]

    def __str__(self):
        return f"Note on {self.server_id} by {self.by_label}"


class AccountNote(models.Model):
    """What a moderator wrote about an account for the others: never shown to anybody else.

    Keyed by the account's address, bare, not by its row: a purge deletes that row
    and the note stays.
    """

    # A text field: a host such as ``my_host.example``, which other servers use and
    # Django's URL check refuses, is still an account somebody may write about.
    actor_id = models.CharField(max_length=500, db_index=True)
    by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="account_notes",
    )
    by_label = models.CharField(max_length=150, blank=True)
    text = models.TextField(max_length=REPORT_NOTE_MAX)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["created_at", "pk"]

    def __str__(self):
        return f"Note on {self.actor_id} by {self.by_label}"


class DecisionKind(models.TextChoices):
    WARN = "warn", _("Warning")
    LIMIT = "limit", _("Limited")
    FREEZE = "freeze", _("Frozen")
    SUSPEND = "suspend", _("Suspended")
    LIFT = "lift", _("Restriction lifted")
    REMOVE = "remove", _("Post removed")
    REVIEW = "review", _("Review removed")


# How long a moderator's reason to a member may run.
DECISION_REASON_MAX = 2000


class AccountDecision(models.Model):
    """What the moderators decided about a member of this server, as the member is told it.

    One row per decision, never changed but for when the member saw it and when
    it was mailed: the restriction it sets lives on the member's profile
    (``users.models.UserProfile.restriction``); this is the account of it. Copies
    of the names keep it readable once the member or the moderator is gone.
    """

    member = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="moderation_decisions",
    )
    username = models.CharField(max_length=150)
    kind = models.CharField(max_length=10, choices=DecisionKind.choices)
    reason = models.TextField(max_length=DECISION_REASON_MAX, blank=True)
    # The rules cited, as they read then: ``[{"id", "text"}]``.
    rules = models.JSONField(default=list, blank=True)
    # When a limit or freeze ends on its own; when a suspended account is erased.
    ends_at = models.DateTimeField(null=True, blank=True)
    # What a removal took away, as it read then: ``{"kind", "title", "url"}``.
    entry = models.JSONField(default=dict, blank=True)
    report = models.ForeignKey(
        FediReport, null=True, blank=True, on_delete=models.SET_NULL, related_name="decisions"
    )
    by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="decisions_taken",
    )
    by_label = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    seen_at = models.DateTimeField(null=True, blank=True)
    mailed_at = models.DateTimeField(null=True, blank=True)
    # When an appeal against it was accepted: it no longer counts against the member.
    overturned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["member", "-created_at"])]

    def __str__(self):
        return f"{self.kind} for {self.username} on {self.created_at:%Y-%m-%d}"


# How long after a decision its member may appeal it, and how much they may say.
APPEAL_WITHIN_DAYS = 30
APPEAL_TEXT_MAX = 2000


class AppealState(models.TextChoices):
    # One appeal's state: "Turned down" is also a tab of refused sign-ups, which French
    # words in the plural and the feminine.
    PENDING = "pending", pgettext_lazy("appeal state", "Waiting")
    ACCEPTED = "accepted", pgettext_lazy("appeal state", "Accepted")
    REJECTED = "rejected", pgettext_lazy("appeal state", "Turned down")


class Appeal(models.Model):
    """A member's one appeal against one decision, and how the moderators answered it."""

    decision = models.OneToOneField(
        AccountDecision, on_delete=models.CASCADE, related_name="appeal"
    )
    text = models.TextField(max_length=APPEAL_TEXT_MAX)
    state = models.CharField(
        max_length=10, choices=AppealState.choices, default=AppealState.PENDING
    )
    created_at = models.DateTimeField(default=timezone.now)
    answered_at = models.DateTimeField(null=True, blank=True)
    answered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="appeals_answered",
    )
    answered_by_label = models.CharField(max_length=150, blank=True)
    # What the moderators say back, read by the member.
    answer = models.TextField(max_length=APPEAL_TEXT_MAX, blank=True)

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(state="pending") | models.Q(answered_at__isnull=False),
                name="moderation_appeal_answered_has_a_date",
            ),
        ]

    def __str__(self):
        return f"Appeal on decision {self.decision_id} ({self.state})"


HEALTH_PROBLEM_KEY_MAX = 150


class HealthProblem(models.Model):
    """Something the health watch found wrong, and has told the staff of once.

    One row per problem for as long as it lasts: a problem with a row is not
    told again, and its row goes the first time the watch finds it gone, so that
    it is told afresh if it comes back.
    """

    # ``deliveries:stalled``, ``check:security.W004``: what
    # ``notifications.alerts.problem_named`` reads back in the reader's language.
    key = models.CharField(max_length=HEALTH_PROBLEM_KEY_MAX, unique=True)
    since = models.DateTimeField()

    class Meta:
        ordering = ["since", "key"]

    def __str__(self):
        return self.key


class ReleaseCheck(models.Model):
    """What the official repository last said about this server's version: one row.

    Written by the check on a clock (``moderation.services.releases``) and
    read by the health page and the banner atop the administration, which
    never ask Codeberg themselves.
    """

    # When Codeberg was last asked, answered or not, and the version it was asked for:
    # another version is asked about again without waiting for the day to pass.
    asked_at = models.DateTimeField(null=True, blank=True)
    asked_for = models.CharField(max_length=80, blank=True)
    answered = models.BooleanField(default=False)
    # Whether that version's code is in the official repository; unknown until it answers.
    official = models.BooleanField(null=True, blank=True)
    # The newest release, and whether it or any release between this server's and
    # it carries a security fix or something to do before upgrading.
    latest = models.CharField(max_length=20, blank=True)
    security = models.BooleanField(default=False)
    upgrading = models.BooleanField(default=False)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.CheckConstraint(condition=Q(pk=1), name="moderation_release_check_one_row"),
        ]

    def __str__(self):
        return f"Release check for {self.asked_for or 'nothing yet'}: {self.latest or '-'}"


class AnnouncedRelease(models.Model):
    """A release the staff has been told of: told once, never again."""

    version = models.CharField(max_length=20, unique=True)
    security = models.BooleanField(default=False)
    announced_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-announced_at", "-pk"]

    def __str__(self):
        return self.version
