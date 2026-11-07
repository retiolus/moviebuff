"""Plain text the staff typed, drawn with the shape it was typed in.

A long legal page is read by its headings: a line on its own at the head of a
block becomes one, lines starting with "- " a list, the rest paragraphs. Every
piece is escaped before it is wrapped, so nothing typed becomes markup but the
links ``urlize`` finds.
"""

import re

from django import template
from django.utils.html import format_html, format_html_join, urlize
from django.utils.safestring import SafeString, mark_safe

from fedi.utils import sanitize_remote_html

register = template.Library()

BLOCKS = re.compile(r"\n\s*\n")
# A heading is short and reads as a title, not as a sentence that ended.
HEADING_MAX = 80
SENTENCE_ENDS = (".", "!", "?", ":", ";", "…", ",")


def _linked(text: str) -> SafeString:
    return mark_safe(urlize(text, nofollow=True, autoescape=True))


def _is_heading(line: str, following: list[str]) -> bool:
    stripped = line.strip()
    return (
        bool(following)
        and len(stripped) <= HEADING_MAX
        and not stripped.startswith("- ")
        and not stripped.endswith(SENTENCE_ENDS)
    )


def _block(lines: list[str]) -> list[SafeString]:
    drawn: list[SafeString] = []
    if _is_heading(lines[0], lines[1:]):
        drawn.append(format_html('<h2 class="h5 mt-4">{}</h2>', _linked(lines[0].strip())))
        lines = lines[1:]
    run: list[str] = []
    in_list = False

    def flush():
        if not run:
            return
        if in_list:
            items = format_html_join("", "<li>{}</li>", ((_linked(item),) for item in run))
            drawn.append(format_html("<ul>{}</ul>", items))
        else:
            joined = mark_safe("<br>".join(_linked(line) for line in run))
            drawn.append(format_html("<p>{}</p>", joined))
        run.clear()

    for line in lines:
        stripped = line.strip()
        is_item = stripped.startswith("- ")
        if is_item != in_list:
            flush()
            in_list = is_item
        run.append(stripped[2:] if is_item else stripped)
    flush()
    return drawn


@register.filter
def structured(text: str) -> SafeString:
    if not text:
        return mark_safe("")
    pieces: list[SafeString] = []
    for block in BLOCKS.split(text.replace("\r\n", "\n").strip()):
        lines = [line for line in block.split("\n") if line.strip()]
        if lines:
            pieces.extend(_block(lines))
    return mark_safe("".join(pieces))


@register.filter
def sanitised(html: str) -> SafeString:
    """Another server's HTML, kept to the tags a post is drawn with, whatever it holds."""
    return mark_safe(sanitize_remote_html(html or ""))
