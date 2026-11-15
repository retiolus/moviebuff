"""The properties a profile travels with, and the context that declares them."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.actors.document import actor_document, summary_html


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    ALLOWED_HOSTS=["example.com"],
)
class ActorDocumentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.profile = cls.user.userprofile

    def terms(self, document):
        """Return the terms the document's context defines itself."""
        return next(part for part in document["@context"] if isinstance(part, dict))

    def test_a_chosen_name_is_what_travels_as_the_name(self):
        self.profile.display_name = "Alice B."
        self.profile.save()

        self.assertEqual(actor_document(self.user)["name"], "Alice B.")

    def test_without_a_chosen_name_the_handle_travels(self):
        self.assertEqual(actor_document(self.user)["name"], "alice")

    def test_a_bio_travels_as_escaped_html(self):
        self.profile.summary = "Noir & <b>westerns</b>"
        self.profile.save()

        summary = actor_document(self.user)["summary"]

        self.assertEqual(summary, "<p>Noir &amp; &lt;b&gt;westerns&lt;/b&gt;</p>")

    def test_a_bio_keeps_the_lines_it_was_written_on(self):
        self.assertEqual(summary_html("one\ntwo"), "<p>one<br>two</p>")

    def test_no_bio_is_an_empty_summary_not_a_missing_one(self):
        self.assertEqual(actor_document(self.user)["summary"], "")

    def test_a_link_travels_as_a_property_value_that_can_be_verified(self):
        self.profile.website = "https://alice.example"
        self.profile.save()

        attachment = actor_document(self.user)["attachment"]

        self.assertEqual(len(attachment), 1)
        self.assertEqual(attachment[0]["type"], "PropertyValue")
        self.assertEqual(attachment[0]["name"], "Website")
        self.assertIn('rel="me nofollow noopener"', attachment[0]["value"])
        self.assertIn("https://alice.example", attachment[0]["value"])

    def test_no_link_leaves_the_attachment_out_rather_than_empty(self):
        self.assertNotIn("attachment", actor_document(self.user))

    def test_the_context_declares_every_term_outside_activitystreams(self):
        self.profile.website = "https://alice.example"
        self.profile.save()

        document = actor_document(self.user)
        terms = self.terms(document)

        # Undeclared, each of these is dropped by a reader that expands the
        # document before reading it.
        for used in ("discoverable", "indexable", "PropertyValue", "value"):
            self.assertIn(used, terms)
        self.assertEqual(terms["discoverable"], "toot:discoverable")
        self.assertIn("toot", terms)
        self.assertIn("schema", terms)
        # The software hint kept the namespace it always had.
        self.assertEqual(terms["mb"], "https://example.com/ns#")
        self.assertEqual(document["mb:software"], "moviebuff")

    def test_the_day_the_account_opened_travels_with_it(self):
        self.assertEqual(actor_document(self.user)["published"], self.user.date_joined.isoformat())

    def test_search_indexing_follows_being_discoverable(self):
        actor = self.user.fediactor
        actor.discoverable = False
        actor.save(update_fields=["discoverable"])

        document = actor_document(self.user)

        self.assertFalse(document["discoverable"])
        self.assertFalse(document["indexable"])

    def test_without_a_picture_the_mark_of_moviebuff_travels_as_one(self):
        # Left out, every server shows its own default, and the account reads as
        # one nobody finished setting up.
        self.assertEqual(
            actor_document(self.user)["icon"],
            {
                "type": "Image",
                "url": "https://example.com/static/img/avatar-default.png",
                "mediaType": "image/png",
            },
        )

    @override_settings(STATIC_URL="//cdn.example/static/")
    def test_the_mark_served_from_elsewhere_is_named_where_it_is(self):
        self.assertEqual(
            actor_document(self.user)["icon"]["url"],
            "https://cdn.example/static/img/avatar-default.png",
        )

    def test_a_picture_whose_address_names_its_kind_says_which_kind(self):
        self.profile.avatar_url = "https://example.com/avatar.png"
        self.profile.save()

        self.assertEqual(actor_document(self.user)["icon"]["mediaType"], "image/png")

    def test_a_picture_whose_address_says_nothing_claims_nothing(self):
        # A Gravatar address carries no extension and serves whatever was
        # uploaded, so a guess here would be a confident wrong answer.
        self.profile.avatar_url = "https://gravatar.com/avatar/abc123?s=400"
        self.profile.save()

        icon = actor_document(self.user)["icon"]

        self.assertEqual(icon["url"], self.profile.avatar_url)
        self.assertNotIn("mediaType", icon)

    def test_the_served_document_is_the_one_built_here(self):
        self.profile.display_name = "Alice B."
        self.profile.summary = "Noir."
        self.profile.website = "https://alice.example"
        self.profile.fedi_enabled = True
        self.profile.save()

        response = self.client.get(
            "/users/alice",
            HTTP_ACCEPT="application/activity+json",
            HTTP_HOST="example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )

        self.assertEqual(response.json(), actor_document(self.user))
