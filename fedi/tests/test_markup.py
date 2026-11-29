"""What a member typed, as the markup a note carries and as it is read here."""

from unittest.mock import patch

from django.core.cache import cache
from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediBlocking, FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.markup import links_here, shown, written
from fedi.tasks import learn_accounts
from movies.models import Movie
from notifications.tests.harness import a_member
from tv.models import FediRemoteTvReview, TvShow
from users.models import Restriction
from users.services_restrictions import restrict

CAROL = "https://films.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class WrittenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bob = a_member("bob")
        FediRemoteActor.objects.create(
            id=CAROL,
            username="carol",
            host="films.example",
            profile_url="https://films.example/@carol",
        )

    def test_links_mentions_and_hashtags_as_mastodon_writes_them(self):
        words = written(
            "Ask @bob and @Carol@films.example.\n#Ghibli https://www.ghibli.jp/works/totoro/"
        )

        self.assertEqual(
            words.html,
            '<p>Ask <span class="h-card" translate="no"><a href="https://example.com/users/bob" '
            'class="u-url mention">@<span>bob</span></a></span> and <span class="h-card" '
            'translate="no"><a href="https://films.example/@carol" class="u-url mention">'
            "@<span>carol</span></a></span>.<br>"
            '<a href="https://example.com/tags/ghibli" class="mention hashtag" rel="tag">'
            "#Ghibli</a> "
            '<a href="https://www.ghibli.jp/works/totoro/" target="_blank" rel="nofollow noopener" '
            'translate="no"><span class="invisible">https://www.</span><span class="">'
            'ghibli.jp/works/totoro/</span><span class="invisible"></span></a></p>',
        )
        self.assertEqual(
            words.tags(),
            [
                {
                    "type": "Mention",
                    "href": "https://example.com/users/bob",
                    "name": "@bob@example.com",
                },
                {"type": "Mention", "href": CAROL, "name": "@carol@films.example"},
                {"type": "Hashtag", "name": "#Ghibli", "href": "https://example.com/tags/ghibli"},
            ],
        )

    def test_typed_markup_stays_words(self):
        for text, expected in (
            ("<script>alert(1)</script>", "<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>"),
            (
                '#a"><img src=x>',
                '<p><a href="https://example.com/tags/a" class="mention hashtag" '
                'rel="tag">#a</a>&quot;&gt;&lt;img src=x&gt;</p>',
            ),
            (
                'https://x.org/"onmouseover="alert(1)',
                '<p><a href="https://x.org/" target="_blank" '
                'rel="nofollow noopener" translate="no"><span class="invisible">https://</span>'
                '<span class="">x.org/</span><span class="invisible"></span></a>'
                "&quot;onmouseover=&quot;alert(1)</p>",
            ),
        ):
            with self.subTest(text=text):
                self.assertEqual(written(text).html, expected)

    def test_what_is_not_a_mention_or_a_hashtag_stays_words(self):
        for text in ("me@example.com", "foo#bar", "#2026", "https://a.example/#top", "http://a]b"):
            with self.subTest(text=text):
                words = written(text)
                self.assertEqual(words.tags(), [])
                self.assertNotIn("mention", words.html)

    def test_past_twenty_hashtags_a_new_one_stays_words(self):
        text = " ".join(f"#t{n}" for n in range(21)) + " #T0"

        words = written(text)

        self.assertEqual(len(words.hashtags), 20)
        self.assertEqual(words.html.count('class="mention hashtag"'), 21)
        self.assertIn(" #t20 ", words.html)
        self.assertIn(">#T0</a>", words.html)
        # Read here, a post from elsewhere keeps every hashtag its server filed it under.
        self.assertEqual(shown(text).count('class="mention hashtag"'), 22)

    @patch("fedi.tasks.discover_actor")
    def test_an_account_never_seen_stays_words_and_is_looked_up_for_next_time(self, discover):
        discover.return_value = (
            "https://new.example/users/dan",
            {"id": "https://new.example/users/dan", "preferredUsername": "dan", "type": "Person"},
            "Dan",
            "",
        )
        with self.captureOnCommitCallbacks(execute=True):
            words = written("Hi @dan@new.example")

        self.assertEqual(words.html, "<p>Hi @dan@new.example</p>")
        self.assertEqual(words.tags(), [])
        discover.assert_called_once_with("dan", "new.example")
        self.assertEqual(learn_accounts([("dan", "new.example")]), 0)
        self.assertIn("<a", written("Hi @dan@new.example").html)

    @patch("fedi.tasks.discover_actor", side_effect=Http404)
    def test_a_name_that_does_not_answer_is_looked_up_once_a_day(self, discover):
        cache.clear()

        for _ in range(3):
            learn_accounts([("nobody", "gone.example")])

        discover.assert_called_once_with("nobody", "gone.example")

    def test_an_author_names_nobody_kept_apart_and_only_followers_while_limited(self):
        alice = a_member("alice")
        FediBlocking.objects.create(
            actor=self.bob.fediactor, remote_actor_id=alice.fediactor.actor_id
        )
        text = "@alice @bob @carol@films.example"

        names = [tag["name"] for tag in written(text, author=alice.fediactor).tags()]
        self.assertEqual(names, ["@carol@films.example"])

        with self.captureOnCommitCallbacks(execute=True):
            restrict(alice, restriction=Restriction.LIMITED)
        self.assertEqual(written(text, author=alice.fediactor).tags(), [])

    def test_imported_words_name_nobody(self):
        words = written("Thanks @bob", mentions=False)

        self.assertEqual((words.html, words.tags()), ("<p>Thanks @bob</p>", []))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReadHereTests(TestCase):
    def test_a_members_words_open_pages_here_for_the_accounts_its_note_names(self):
        html = shown(
            "@bob met @carol@films.example and @dave #Ghibli",
            author_host="peer.example",
            mentioned=frozenset({"bob@peer.example", "carol@films.example"}),
        )

        self.assertIn('href="/remote/peer.example/bob"', html)
        self.assertIn('href="/remote/films.example/carol"', html)
        self.assertIn("and @dave", html)
        self.assertIn('href="https://example.com/tags/ghibli"', html)

    def test_a_peers_mentions_open_pages_here(self):
        html = (
            '<p><span class="h-card"><a href="https://films.example/@carol" class="u-url mention">'
            '@<span>carol</span></a></span> <a href="https://films.example/tags/Totoro" '
            'class="mention hashtag" rel="tag">#<span>Totoro</span></a> '
            '<a href="https://films.example/about">elsewhere</a></p>'
        )
        tags = [
            {
                "type": "Mention",
                "href": "https://a.example/users/carol",
                "name": "@carol@a.example",
            },
            {"type": "Mention", "href": CAROL, "name": "@carol@films.example"},
        ]

        here = links_here(html, tags)

        self.assertIn('href="/remote/films.example/carol"', here)
        self.assertIn('href="https://example.com/tags/totoro"', here)
        self.assertIn('href="https://films.example/about"', here)
        odd = '<a href="http://[abc]/" class="mention">@x</a>'
        self.assertEqual(links_here(odd, []), odd)

    def test_a_peers_review_opens_here_the_accounts_its_own_note_names(self):
        carol = FediRemoteActor.objects.create(id=CAROL, username="carol", host="films.example")
        stranger = FediRemoteActor.objects.create(
            id="https://else.example/users/m", username="m", host="else.example"
        )
        movie = Movie.objects.create(tmdb_id=1, title="Totoro", tmdb_poster_path="")
        show = TvShow.objects.create(tmdb_id=2, title="Mushishi")
        for kind, page, filed in (
            ("film", reverse("movie_details", args=[movie.id]), {"movie": movie}),
            ("series", reverse("tv_show", args=[show.id]), {"show": show}),
        ):
            with self.subTest(kind):
                # NeoDB spells a note with a closing slash; the table without.
                note = f"https://films.example/notes/{kind}/"
                model = FediRemoteReview if kind == "film" else FediRemoteTvReview
                model.objects.create(
                    audience="public",
                    ap_id=note,
                    remote_actor=carol,
                    review="Thanks @dan and @erin",
                    **filed,
                )
                # Only its author's note says whom it names.
                for author, name in (
                    (carol, "@dan@films.example"),
                    (stranger, "@erin@films.example"),
                ):
                    FediRemoteActivity.objects.create(
                        remote_actor=author,
                        ap_id=f"{author.id}/{kind}",
                        type="Create",
                        payload={
                            "object": {"id": note, "tag": [{"type": "Mention", "name": name}]}
                        },
                    )

                body = self.client.get(page).content.decode()

                self.assertIn('href="/remote/films.example/dan"', body)
                self.assertNotIn('href="/remote/films.example/erin"', body)
