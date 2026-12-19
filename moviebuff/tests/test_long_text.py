"""A long text folds behind Read more on cards and review rows, never on its own page."""

from django.template import Context, Template
from django.test import SimpleTestCase
from django.utils import translation
from django.utils.safestring import mark_safe

LONG = " ".join(f"w{number}" for number in range(200))


def drawn(text="", markup=None, **extra) -> str:
    body = "markup" if markup is not None else "text|linebreaksbr"
    with_ = " ".join(f"{name}={name}" for name in extra)
    template = Template(
        f"{{% include 'moviebuff/components/long_text.html' with body={body} "
        f'classes="review" {with_} %}}'
    )
    context = {"text": text, "markup": mark_safe(markup or ""), **extra}  # noqa: S308
    with translation.override("en"):
        return template.render(Context(context))


def head_of(body: str) -> str:
    return body[body.index("long-text-head") : body.index("<details")]


class LongTextTests(SimpleTestCase):
    def test_a_long_text_opens_on_a_head_cut_after_a_word_and_keeps_the_whole(self):
        body = drawn(LONG)

        head = head_of(body)
        self.assertLessEqual(len(head), 560)
        # The ellipsis is glued to the last word: it never wraps onto a line of its own.
        self.assertRegex(head, r"w\d+…</div>")
        whole = body[body.index("long-text-whole") :]
        self.assertIn("w0 w1", whole)
        self.assertIn("w199", whole)
        self.assertIn("Read more", body)

    def test_whatever_makes_it_long_folds_it(self):
        cases = {
            "many short lines": "\n".join(["good acting here"] * 40),
            "no spaces": "电影" * 1440,
            "one paragraph": LONG,
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.assertIn("long-text-fold", drawn(text))

    def test_a_short_text_or_one_on_its_own_page_is_drawn_whole(self):
        for text, extra in (("One.\nTwo.", {}), (LONG, {"whole": True})):
            with self.subTest(whole=bool(extra)):
                body = drawn(text, **extra)

                self.assertNotIn("<details", body)
                self.assertIn('class="review"', body)

    def test_a_length_of_its_own_folds_sooner(self):
        self.assertNotIn("long-text-fold", drawn(" ".join(["word"] * 60)))
        self.assertIn("long-text-fold", drawn(" ".join(["word"] * 60), length=200))

    def test_line_breaks_survive_in_the_head_and_the_whole(self):
        body = drawn("First line.\n" + LONG)

        self.assertIn("First line.<br>w0", head_of(body))
        self.assertIn("First line.<br>w0", body[body.index("long-text-whole") :])

    def test_markup_cut_in_the_head_stays_whole_and_escaped(self):
        paragraph = "<p>&lt;script&gt; " + " ".join(["word"] * 30) + "</p>"

        head = head_of(drawn(markup=paragraph * 10))

        self.assertEqual(head.count("<p>"), head.count("</p>"))
        self.assertIn("word…</p>", head)
        self.assertIn("&lt;script&gt;", head)
        self.assertNotIn("<script>", head)
