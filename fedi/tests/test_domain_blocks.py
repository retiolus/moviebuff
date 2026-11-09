"""A server suspended or limited by this one's moderators, and what that keeps away."""

import json
import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.actors.services import accept_every_request
from fedi.forms import DomainBlockForm
from fedi.models import (
    DOMAIN_BLOCKS_TTL,
    FediDomainBlock,
    FediFollower,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteReview,
    FediReply,
    FediReport,
    domain_blocks,
    off_the_blocked_domains,
    refuses_reports_from,
)
from fedi.selectors import audiences_readable_by, posts_held
from fedi.services.domains import LIMIT, SUSPEND, block_domain, is_suspended, unblock_domain
from fedi.services.reports import take_report
from fedi.tasks import asks_first
from fedi.tests.fakes import A_SIGNATURE, resolving_publicly
from fedi.utils import checked_addresses
from fedi.views import inbox
from movies.selectors import federated_rating
from movies.tests.test_logging import complete_movie
from notifications import services as notify
from notifications.models import Notification
from notifications.selectors import group_stream, unread_count
from notifications.tests.harness import AP_CT, a_member, a_peer, a_post, deliver
from tv.models import FediRemoteTvReview, TvShow
from tv.selectors import remote_rating

BAD = "https://bad.example/users/eve"
UNDER = "https://social.bad.example/users/mallory"
DISTANT = "https://far.example/users/frank"
FINE = "https://fine.example/users/grace"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


def about_a_film():
    return [{"type": "Movie", "name": "Gladiator (2000)", "href": "https://example.com/movies/1"}]


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DomainBlockTests(TestCase):
    def setUp(self):
        cache.clear()
        self.alice = a_member("alice")
        self.actor = self.alice.fediactor
        for actor_id in (BAD, UNDER, DISTANT, FINE):
            host = actor_id.split("/")[2]
            FediRemoteActor.objects.create(
                id=actor_id, username=actor_id.rsplit("/", 1)[1], host=host, is_moviebuff=True
            )

    def kept(self, domain, severity):
        with self.captureOnCommitCallbacks(execute=True):
            return block_domain(domain=domain, severity=severity)

    def from_a_peer(self, actor_id):
        host = actor_id.split("/")[2]
        note_id = f"https://{host}/notes/{uuid.uuid4()}"
        activity_id = f"https://{host}/act/{uuid.uuid4()}"
        FediRemoteActivity.objects.create(
            remote_actor_id=actor_id,
            ap_id=activity_id,
            type="Create",
            object_id=note_id,
            payload={
                "id": activity_id,
                "type": "Create",
                "actor": actor_id,
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "content": "…",
                    "attributedTo": actor_id,
                    "to": [PUBLIC],
                    "tag": about_a_film(),
                },
            },
        )
        return f'data-item-key="{note_id}"'

    def test_nothing_is_fetched_from_or_sent_to_a_suspended_server_or_below_it(self):
        self.kept("bad.example", SUSPEND)
        self.kept("far.example", LIMIT)

        with resolving_publicly():
            self.assertEqual(checked_addresses(BAD), [])
            self.assertEqual(checked_addresses(UNDER), [])
            self.assertNotEqual(checked_addresses(DISTANT), [])
            self.assertNotEqual(checked_addresses("https://notbad.example/users/x"), [])

    def test_a_suspension_holds_however_the_server_spells_its_own_name(self):
        form = DomainBlockForm({"domain": "Bücher.example", "severity": SUSPEND})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["domain"], "xn--bcher-kva.example")
        for spelled in (
            "https://bücher.example/u/x",
            "https://x@bücher.example./u/y",
            "https://bücher\u3002example\uff0e/u/z",
        ):
            FediFollowing.objects.create(actor=self.actor, remote_actor_id=spelled)

        self.kept(form.cleaned_data["domain"], SUSPEND)

        self.assertTrue(is_suspended("https://bücher.example/u/x"))
        self.assertTrue(is_suspended("https://social.BÜCHER.example./u/x"))
        self.assertTrue(is_suspended("https://bücher.example\uff0e/u/x"))
        self.assertTrue(is_suspended("https://social\uff61bücher.example\u3002/u/x"))
        with resolving_publicly():
            self.assertEqual(checked_addresses("https://bücher.example/u/x"), [])
        self.assertFalse(FediFollowing.objects.exists())

    def test_a_name_is_spelled_by_idna_2008_as_its_server_spells_it(self):
        form = DomainBlockForm({"domain": "faß.example", "severity": SUSPEND})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["domain"], "xn--fa-hia.example")

        self.kept(form.cleaned_data["domain"], SUSPEND)

        self.assertTrue(is_suspended("https://faß.example/u/x"))
        self.assertFalse(is_suspended("https://fass.example/u/x"))

    def test_a_label_idna_refuses_does_not_hide_the_blocked_domain_above_it(self):
        self.kept("xn--bcher-kva.example", SUSPEND)
        under = "https://x_y.bücher.example/users/zed"

        self.assertTrue(is_suspended(under))
        self.assertTrue(is_suspended("https://ab--c.bücher.example/u"))
        actor = FediRemoteActor.objects.create(id=under, username="zed", host="x_y.bücher.example")
        self.assertEqual(actor.server, "x_y.xn--bcher-kva.example")

    def test_an_address_with_no_server_in_it_names_none_and_breaks_no_page(self):
        actor = FediRemoteActor.objects.create(id="https://[evil]/u", username="x", host="evil")
        self.kept("bad.example", SUSPEND)
        request = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps({"id": "https://a]/likes/1", "type": "Like", "actor": "https://a]/u"}),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE.replace("https://remote.example", "https://a]"),
        )

        self.assertEqual(actor.server, "")
        self.assertFalse(is_suspended("https://a]/u"))
        self.assertLess(inbox(request, "alice").status_code, 500)
        self.assertFalse(DomainBlockForm({"domain": "[zz]", "severity": SUSPEND}).is_valid())

    def test_a_name_idna_cannot_map_still_has_its_stops_read_as_dots(self):
        self.kept("xn--bcher-kva.example", SUSPEND)

        self.assertTrue(is_suspended("https://a\ue000b\u3002bücher\u3002example/u"))

    def test_an_account_first_seen_under_a_kept_domain_is_out_of_the_feeds_at_once(self):
        self.kept("far.example", LIMIT)
        self.client.force_login(self.alice)
        self.client.get(reverse("network_timeline"))
        newcomer = "https://new.far.example/users/zed"
        with self.captureOnCommitCallbacks(execute=True):
            FediRemoteActor.objects.create(
                id=newcomer, username="zed", host="new.far.example", is_moviebuff=True
            )
        theirs, fine = self.from_a_peer(newcomer), self.from_a_peer(FINE)

        shown = self.client.get(reverse("network_timeline")).content.decode()

        self.assertIn(fine, shown)
        self.assertNotIn(theirs, shown)

    def test_a_page_narrowed_by_an_address_no_server_column_names_is_refused(self):
        self.kept("bad.example", SUSPEND)

        with self.assertRaises(ValueError):
            off_the_blocked_domains(None, "remote_actor_id")

    def test_a_suspended_server_s_delivery_is_refused_before_it_is_kept(self):
        self.kept("bad.example", SUSPEND)
        request = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps({"id": f"{BAD}/likes/1", "type": "Like", "actor": BAD, "object": "x"}),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE.replace("https://remote.example", "https://bad.example"),
        )

        with patch("fedi.views.process_inbox_activity.delay") as queued:
            response = inbox(request, "alice")

        self.assertEqual(response.status_code, 403)
        queued.assert_not_called()

    def test_suspending_cuts_the_follows_across_and_leaves_the_others(self):
        for actor_id in (BAD, UNDER, FINE):
            FediFollower.objects.create(
                actor=self.actor, remote_actor_id=actor_id, inbox=f"{actor_id}/inbox"
            )
            FediFollowing.objects.create(actor=self.actor, remote_actor_id=actor_id)

        self.kept("bad.example", SUSPEND)

        self.assertEqual(
            list(FediFollower.objects.values_list("remote_actor_id", flat=True)), [FINE]
        )
        self.assertEqual(
            list(FediFollowing.objects.values_list("remote_actor_id", flat=True)), [FINE]
        )

    def test_lifting_a_suspension_lets_it_back_but_gives_no_follow_back(self):
        FediFollowing.objects.create(actor=self.actor, remote_actor_id=BAD)
        self.kept("bad.example", SUSPEND)

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(unblock_domain("bad.example"))

        with resolving_publicly():
            self.assertNotEqual(checked_addresses(BAD), [])
        self.assertFalse(FediFollowing.objects.exists())

    def test_a_suspended_server_is_on_no_feed_and_a_limited_one_off_the_wide_one(self):
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=DISTANT, state=FediFollowing.ACCEPTED
        )
        bad = self.from_a_peer(BAD)
        distant = self.from_a_peer(DISTANT)
        fine = self.from_a_peer(FINE)
        self.kept("bad.example", SUSPEND)
        self.kept("far.example", LIMIT)
        self.client.force_login(self.alice)

        network = self.client.get(reverse("network_timeline")).content.decode()
        subscribed = self.client.get(reverse("subscribed_timeline")).content.decode()

        self.assertNotIn(bad, network)
        self.assertNotIn(distant, network)
        self.assertIn(fine, network)
        self.assertIn(distant, subscribed)

    def test_answers_from_a_kept_server_are_not_read_unless_followed_on_a_limited_one(self):
        note_id = a_post(self.alice)
        for actor_id in (BAD, DISTANT):
            FediReply.objects.create(
                parent_note_id=note_id,
                ap_id=f"{actor_id}/notes/1",
                author_actor_id=actor_id,
                published=timezone.now(),
                audience="public",
            )
        self.kept("bad.example", SUSPEND)
        self.kept("far.example", LIMIT)

        self.assertFalse(FediReply.objects.readable_by(self.actor).exists())
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=DISTANT, state=FediFollowing.ACCEPTED
        )
        self.assertEqual(
            list(
                FediReply.objects.readable_by(self.actor).values_list("author_actor_id", flat=True)
            ),
            [DISTANT],
        )

    def test_a_follow_from_a_limited_server_is_a_request(self):
        self.kept("far.example", LIMIT)
        follower = FediFollower(actor=self.actor, remote_actor_id=DISTANT)

        self.assertTrue(asks_first(self.actor, follower))
        self.assertFalse(
            asks_first(self.actor, FediFollower(actor=self.actor, remote_actor_id=FINE))
        )

    def test_a_limited_server_notifies_only_who_follows_its_account(self):
        note_id = a_post(self.alice)
        self.kept("far.example", LIMIT)

        deliver(
            {"id": f"{DISTANT}/likes/1", "type": "Like", "actor": DISTANT, "object": note_id},
            to="alice",
            signed_by=a_peer(DISTANT),
        )

        self.assertFalse(Notification.objects.exists())

    def test_a_follow_request_from_a_limited_server_is_told_and_waits_for_an_answer(self):
        self.kept("far.example", LIMIT)
        FediRemoteActor.objects.filter(id=DISTANT).delete()

        with patch("fedi.tasks.fetch_actor", return_value=a_peer(DISTANT, "frank")):
            deliver(
                {
                    "id": f"{DISTANT}/follows/1",
                    "type": "Follow",
                    "actor": DISTANT,
                    "object": self.actor.actor_id,
                },
                to="alice",
                signed_by=a_peer(DISTANT, "frank"),
            )

        self.assertEqual(
            FediFollower.objects.get(remote_actor_id=DISTANT).state, FediFollower.PENDING
        )
        self.assertTrue(Notification.objects.filter(kind=Notification.REQUEST).exists())

    def test_a_request_from_a_suspended_server_raises_nothing(self):
        self.kept("bad.example", SUSPEND)

        notify.follow_requested(self.alice, notify.remote_brief(a_peer(BAD, "eve")))

        self.assertFalse(Notification.objects.exists())

    def test_letting_every_follower_in_leaves_a_kept_server_s_requests_waiting(self):
        self.kept("far.example", LIMIT)
        self.kept("bad.example", SUSPEND)
        for actor_id in (DISTANT, BAD, FINE):
            FediFollower.objects.create(
                actor=self.actor,
                remote_actor_id=actor_id,
                inbox=f"{actor_id}/inbox",
                state=FediFollower.PENDING,
            )

        with (
            patch("fedi.tasks.deliver_activity.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            accept_every_request(self.actor)

        states = dict(FediFollower.objects.values_list("remote_actor_id", "state"))
        self.assertEqual(
            states,
            {DISTANT: FediFollower.PENDING, BAD: FediFollower.PENDING, FINE: FediFollower.ACCEPTED},
        )

    def test_a_kept_server_s_grades_are_out_of_the_figures_and_its_posts_unread(self):
        movie = complete_movie()
        show = TvShow.objects.create(tmdb_id=2, title="Severance")
        for actor_id, grade in ((BAD, 1.0), (DISTANT, 1.0), (FINE, 5.0)):
            FediRemoteReview.objects.create(
                ap_id=f"{actor_id}/notes/film",
                remote_actor_id=actor_id,
                movie=movie,
                rating=grade,
                audience="public",
            )
            FediRemoteTvReview.objects.create(
                ap_id=f"{actor_id}/notes/tv",
                remote_actor_id=actor_id,
                show=show,
                rating=grade,
                audience="public",
            )
        self.from_a_peer(BAD)
        held = FediRemoteActivity.objects.get(remote_actor_id=BAD)
        self.kept("bad.example", SUSPEND)
        self.kept("far.example", LIMIT)

        self.assertEqual(federated_rating(movie), (5.0, 1))
        self.assertEqual(remote_rating(show)[0], 5.0)
        self.assertEqual(self.client.get(reverse("remote_note", args=[held.pk])).status_code, 404)

    def test_the_list_read_from_the_cache_is_not_kept_for_ever(self):
        cache.clear()
        with patch("fedi.models.cache.set") as kept:
            domain_blocks()

        self.assertEqual(kept.call_args.args[2], DOMAIN_BLOCKS_TTL)
        self.assertIsNotNone(DOMAIN_BLOCKS_TTL)

    def test_an_account_on_a_suspended_server_has_no_page(self):
        self.kept("bad.example", SUSPEND)

        response = self.client.get(reverse("remote_profile", args=["bad.example", "eve"]))

        self.assertEqual(response.status_code, 404)

    def test_an_account_whose_handle_names_another_domain_has_no_page_either(self):
        FediRemoteActor.objects.create(
            id="https://social.bad.example/users/ivy", username="ivy", host="handles.example"
        )
        self.kept("bad.example", SUSPEND)

        response = self.client.get(reverse("remote_profile", args=["handles.example", "ivy"]))

        self.assertEqual(response.status_code, 404)
        self.assertEqual(audiences_readable_by(None, "https://social.bad.example/users/ivy"), ())

    def test_what_a_server_raised_before_its_suspension_is_not_shown(self):
        note_id = a_post(self.alice)
        deliver(
            {"id": f"{BAD}/likes/1", "type": "Like", "actor": BAD, "object": note_id},
            to="alice",
            signed_by=a_peer(BAD),
        )
        self.assertEqual(unread_count(self.alice), 1)

        self.kept("bad.example", SUSPEND)

        self.assertFalse(group_stream(self.alice).exists())
        self.assertEqual(unread_count(self.alice), 0)

    def test_a_stranger_this_server_holds_no_account_of_is_not_heard_from_either(self):
        stranger = "https://other.bad.example/users/zed"
        deliver(
            {
                "id": f"{stranger}/likes/1",
                "type": "Like",
                "actor": stranger,
                "object": a_post(self.alice),
            },
            to="alice",
            signed_by=a_peer(stranger),
        )
        self.assertEqual(unread_count(self.alice), 1)
        self.assertFalse(FediRemoteActor.objects.filter(id=stranger).exists())

        self.kept("bad.example", SUSPEND)

        self.assertEqual(unread_count(self.alice), 0)

    def test_a_suspended_server_s_post_is_not_named_above_an_answer_to_it(self):
        self.from_a_peer(BAD)
        note_id = FediRemoteActivity.objects.get(remote_actor_id=BAD).object_id
        self.assertIn(note_id, posts_held([note_id], reader=None))

        self.kept("bad.example", SUSPEND)

        self.assertEqual(posts_held([note_id], reader=None), {})

    def test_a_suspended_server_s_accounts_are_not_found_by_a_search(self):
        self.client.force_login(self.alice)
        for actor_id in (BAD, FINE):
            FediReply.objects.create(
                parent_note_id="https://example.com/notes/1",
                ap_id=f"{actor_id}/notes/1",
                author_actor_id=actor_id,
                author_username=actor_id.rsplit("/", 1)[1],
                published=timezone.now(),
                audience="public",
            )
        self.kept("bad.example", SUSPEND)

        search = reverse("search")
        self.assertNotContains(self.client.get(search, {"q": "@eve"}), "@eve@bad.example")
        self.assertContains(self.client.get(search, {"q": "@grace"}), "@grace@fine.example")

    @override_settings(ACTIVITYPUB_DOMAIN="https://dev.example.com")
    def test_no_moderator_keeps_away_a_domain_this_server_is_under(self):
        for typed, allowed in (("example.com", False), ("other.example.com", True)):
            with self.subTest(typed=typed):
                form = DomainBlockForm({"domain": typed, "severity": SUSPEND})
                self.assertEqual(form.is_valid(), allowed)

    def test_a_moderator_may_paste_a_server_however_it_was_found(self):
        for typed in ("Bad.Example", "https://bad.example/@eve", "bad.example.", "*.bad.example"):
            with self.subTest(typed=typed):
                form = DomainBlockForm({"domain": typed, "severity": SUSPEND})
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data["domain"], "bad.example")
        for typed in (
            "localhost",
            "example.com",
            "bad.exa*ple",
            "a.example,b.example",
            "bad example.com",
        ):
            with self.subTest(typed=typed):
                self.assertFalse(DomainBlockForm({"domain": typed, "severity": SUSPEND}).is_valid())

    def test_the_admin_shows_blocks_and_changes_none(self):
        block_domain(domain="bad.example", severity=SUSPEND)
        admin = get_user_model().objects.create_superuser("root", password="pwd")
        self.client.force_login(admin)

        listed = self.client.get(reverse("admin:fedi_fedidomainblock_changelist"))
        added = self.client.get(reverse("admin:fedi_fedidomainblock_add"))

        self.assertEqual(listed.status_code, 200)
        self.assertEqual(added.status_code, 403)

    def test_a_block_that_only_refuses_reports_keeps_nothing_else_away(self):
        block_domain(
            domain="bad.example", severity=FediDomainBlock.Severity.NOOP, reject_reports=True
        )

        self.assertEqual(domain_blocks(), {})
        self.assertFalse(is_suspended(BAD))
        self.assertTrue(refuses_reports_from("social.bad.example"))
        self.assertFalse(refuses_reports_from("fine.example"))

    def test_a_flag_from_a_server_whose_reports_are_refused_is_dropped(self):
        block_domain(domain="bad.example", severity=LIMIT, reject_reports=True)
        member = a_member("ruth")

        take = take_report(
            {
                "id": "https://bad.example/flags/1",
                "type": "Flag",
                "object": [member.fediactor.actor_id],
            },
            "https://bad.example/actor",
        )

        self.assertIsNone(take)
        self.assertFalse(FediReport.objects.exists())

    def test_a_name_hidden_on_the_about_page_keeps_its_ends_and_its_dots(self):
        block = FediDomainBlock(domain="aamsterdam.tech", severity=SUSPEND, obfuscate=True)

        self.assertEqual(block.public_domain, "aams******.*ech")
        self.assertEqual(FediDomainBlock(domain="bad.example").public_domain, "bad.example")

    def test_neither_suspending_nor_limiting_needs_the_reports_refused(self):
        form = DomainBlockForm({"domain": "bad.example", "severity": "noop"})

        self.assertFalse(form.is_valid())
        self.assertIn("severity", form.errors)
