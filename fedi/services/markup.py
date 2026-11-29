"""What a member typed, as the markup a note carries and the tags that give it meaning.

Links, @mentions and #hashtags are found in the raw text and each piece escaped, as Mastodon does.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import quote, urlparse

from bleach.linkifier import Linker
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe

from fedi.audience import Visibility
from fedi.hashtags import hashtag_key
from fedi.models import FediFollower, FediRemoteActor
from fedi.services.blocks import kept_apart
from fedi.services.domains import is_suspended, published_as
from fedi.utils import absolute_url
from fedi.utils_remote import peer_link, remote_profile_url
from users.models import HIDDEN_RESTRICTIONS

_NAME = r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?"
_USERNAME = re.compile(_NAME)
# Mastodon's own edges: no mention after a word or a slash (an e-mail address, a path), a hashtag
# only after a space and holding a letter, and a link swallowing whatever it contains.
_PIECES = re.compile(
    r"(?P<url>https?://[^\s<>\"]+)"
    rf"|(?<![=/\w])@(?P<user>{_NAME})(?:@(?P<host>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+))?"
    r"|(?<!\S)#(?P<tag>\w*[^\W\d_]\w*)"
)
# Closing a sentence, not the address: dropped from a link's end, as twitter-text drops them.
_TRAILING = ".,:;!?'\""
_HIDDEN_PREFIX = re.compile(r"^https?://(?:www\.)?")
SHOWN_URL_CHARS = 30
HASHTAG_MAX = 100
# Accounts looked up for one text; past it a name stays words, as a spam wave would want otherwise.
MENTIONS_MAX = 20
# Hashtags one text files under; with an entry's own three, under the 32 Misskey keeps.
HASHTAGS_MAX = 20
# Accounts this server has never seen, looked up after a post for the next time they are named.
LEARNED_MAX = 5
LEARN_AGAIN_AFTER = 24 * 3600


# Where this server shows what it filed under a word; a reader's server rewrites the hashtag
# link to its local timeline, and one that does not still has somewhere to send the click.
HASHTAG_PATH = "/tags/"


def hashtag_href(name: str) -> str:
    """Return the address a hashtag names, in the shape every server spells it."""
    return absolute_url(f"{HASHTAG_PATH}{quote(hashtag_key(name), safe='')}")


def hashtag_link(name: str) -> str:
    """Return a hashtag as the link a note's words carry."""
    href = escape(hashtag_href(name))
    return f'<a href="{href}" class="mention hashtag" rel="tag">#{escape(name)}</a>'


def hashtag_tags(names) -> list[dict]:
    """Return the ``tag`` entries that make a note's words real hashtags.

    A ``#Movie`` in a sentence is only text; servers file by what the post declares.
    """
    return [{"type": "Hashtag", "name": f"#{name}", "href": hashtag_href(name)} for name in names]


@dataclass(frozen=True)
class Account:
    """An account a text names: its address for the tag, its page for the link."""

    actor_id: str
    url: str
    username: str
    host: str

    @property
    def handle(self) -> str:
        return f"@{self.username}@{self.host}"


@dataclass(frozen=True)
class Written:
    """A typed text as markup, with the accounts and hashtags it names."""

    html: str
    mentioned: tuple[Account, ...] = ()
    hashtags: tuple[str, ...] = ()
    unknown: tuple[tuple[str, str], ...] = field(default=(), compare=False)

    def tags(self) -> list[dict]:
        """The ``Mention`` and ``Hashtag`` entries a note carrying this text declares."""
        mentions = [
            {"type": "Mention", "href": account.actor_id, "name": account.handle}
            for account in self.mentioned
        ]
        return mentions + hashtag_tags(self.hashtags)


def here() -> str:
    return (urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or "").lower()


def _trimmed(url: str) -> str:
    unclosed = url.count(")") - url.count("(")
    end = len(url)
    while end and (url[end - 1] in _TRAILING or (url[end - 1] == ")" and unclosed > 0)):
        unclosed -= url[end - 1] == ")"
        end -= 1
    return url[:end]


def _host(url: str) -> str:
    """The host an address names, ``""`` for one Python cannot read (``http://a]b``)."""
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def url_link(url: str) -> str:
    """A link to an address, shortened as Mastodon shortens it: no scheme, thirty characters."""
    prefix = _HIDDEN_PREFIX.match(url).group(0)
    rest = url[len(prefix) :]
    shown, hidden = rest[:SHOWN_URL_CHARS], rest[SHOWN_URL_CHARS:]
    return (
        f'<a href="{escape(url)}" target="_blank" rel="nofollow noopener" translate="no">'
        f'<span class="invisible">{escape(prefix)}</span>'
        f'<span class="{"ellipsis" if hidden else ""}">{escape(shown)}</span>'
        f'<span class="invisible">{escape(hidden)}</span></a>'
    )


def mention_link(href: str, username: str) -> str:
    """A link to an account, drawn ``@name`` as Mastodon draws it."""
    return (
        f'<span class="h-card" translate="no"><a href="{escape(href)}" class="u-url mention">'
        f"@<span>{escape(username)}</span></a></span>"
    )


def _rendered(
    text: str,
    *,
    mention: Callable[[str, str], str | None],
    hashtag: Callable[[str], str | None],
) -> str:
    """Return ``text`` as paragraphs, each piece the callbacks link marked up, the rest escaped.

    A blank line parts paragraphs, a line break stays one; a callback's ``None`` leaves words.
    """
    paragraphs = re.split(r"\n\s*\n", (text or "").replace("\r\n", "\n").strip())
    return "".join(
        f"<p>{_inline(paragraph.strip(), mention, hashtag).replace(chr(10), '<br>')}</p>"
        for paragraph in paragraphs
        if paragraph.strip()
    )


def _inline(text: str, mention, hashtag) -> str:
    out, at = [], 0
    for match in _PIECES.finditer(text):
        piece, linked, after = match.group(0), None, ""
        if match.group("url"):
            url = _trimmed(piece)
            after = piece[len(url) :]
            if _host(url):
                linked = url_link(url)
            piece = url
        elif match.group("user"):
            linked = mention(match.group("user"), (match.group("host") or "").lower())
        elif len(match.group("tag")) <= HASHTAG_MAX:
            linked = hashtag(match.group("tag"))
        out.append(escape(text[at : match.start()]))
        out.append(linked if linked is not None else escape(piece))
        out.append(escape(after))
        at = match.end()
    out.append(escape(text[at:]))
    return "".join(out)


def handles_in(text: str) -> list[tuple[str, str]]:
    """The accounts a text names, as ``(username, host)``, ``host`` empty when none is given."""
    found = []
    for match in _PIECES.finditer(text or ""):
        if match.group("user"):
            pair = (match.group("user"), (match.group("host") or "").lower())
            if pair not in found:
                found.append(pair)
    return found


def _members(names: set[str], host: str) -> dict[tuple[str, str], Account]:
    """This server's federated members by lowercased name, never a suspended or leaving one."""
    if not names:
        return {}
    wanted = Q()
    for name in names:
        wanted |= Q(username__iexact=name)
    members = (
        get_user_model()
        .objects.filter(wanted, is_active=True, userprofile__fedi_enabled=True)
        .exclude(userprofile__restriction__in=HIDDEN_RESTRICTIONS)
        .select_related("fediactor")
    )
    found = {}
    for member in members:
        actor = getattr(member, "fediactor", None)
        if actor is not None:
            account = Account(actor.actor_id, actor.actor_id, member.username, host)
            found[(member.username.lower(), host)] = account
    return found


def _peers(pairs: set[tuple[str, str]]) -> dict[tuple[str, str], Account]:
    """Accounts elsewhere this server already keeps, by lowercased name and host."""
    if not pairs:
        return {}
    wanted = Q()
    for name, host in pairs:
        wanted |= Q(username__iexact=name, host__iexact=host)
    found = {}
    for actor in FediRemoteActor.objects.filter(wanted):
        if is_suspended(actor.id):
            continue
        url = peer_link(actor.profile_url) or actor.id
        found[(actor.username.lower(), actor.host.lower())] = Account(
            actor.id, url, actor.username, actor.host.lower()
        )
    return found


def accounts_named(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], Account]:
    """The accounts those names stand for, read here and nowhere else."""
    ours = here()
    keys = {(name.lower(), host or ours) for name, host in pairs[:MENTIONS_MAX]}
    found = _members({name for name, host in keys if host == ours}, ours)
    found.update(_peers({key for key in keys if key[1] != ours}))
    return found


def _may_be_named(author, accounts: dict) -> dict:
    """The accounts ``author`` may name: not themself, nobody kept apart from them, and only
    their followers while the moderators limit them, as Mastodon addresses a silenced account.
    """
    if author is None:
        return accounts
    limited = published_as(author, Visibility.PUBLIC) != Visibility.PUBLIC
    followers = (
        set(
            author.followers.filter(state=FediFollower.ACCEPTED).values_list(
                "remote_actor_id", flat=True
            )
        )
        if limited
        else set()
    )
    return {
        key: account
        for key, account in accounts.items()
        if account.actor_id != author.actor_id
        and not kept_apart(author, account.actor_id)
        and (not limited or account.actor_id in followers)
    }


def written(text: str, *, mentions: bool = True, author=None) -> Written:
    """Return a member's text as a note carries it: linked, and with the accounts it names.

    ``mentions`` off, every @name stays words: text imported from elsewhere names nobody here. On,
    names nobody here has seen are looked up once the transaction commits, for the next time.
    """
    known = accounts_named(handles_in(text)) if mentions else {}
    accounts = _may_be_named(author, known)
    ours = here()
    named: dict[str, Account] = {}
    unknown: list[tuple[str, str]] = []
    hashtags: dict[str, str] = {}

    def mention(user: str, host: str) -> str | None:
        key = (user.lower(), host or ours)
        account = accounts.get(key)
        if account is None:
            if (
                mentions
                and host
                and host != ours
                and key not in known
                and (user, host) not in unknown
            ):
                unknown.append((user, host))
            return None
        named.setdefault(account.actor_id, account)
        return mention_link(account.url, account.username)

    html = _rendered(text, mention=mention, hashtag=_filing(hashtags))
    _learn_after_commit(unknown[:LEARNED_MAX])
    return Written(html, tuple(named.values()), tuple(hashtags.values()), tuple(unknown))


def _filing(hashtags: dict[str, str]) -> Callable[[str], str | None]:
    """Link a hashtag, kept in ``hashtags``; past :data:`HASHTAGS_MAX` a new one stays words."""

    def hashtag(name: str) -> str | None:
        key = hashtag_key(name)
        if key not in hashtags and len(hashtags) >= HASHTAGS_MAX:
            return None
        hashtags.setdefault(key, name)
        return hashtag_link(name)

    return hashtag


def _learn_after_commit(pairs: list[tuple[str, str]]) -> None:
    """Look up, once the post is out, the accounts it named that nobody here had seen."""
    if not pairs:
        return
    from fedi.tasks import _queue, learn_accounts

    transaction.on_commit(lambda: _queue(learn_accounts, pairs))


def with_words(tags: list[dict], words: Written) -> list[dict]:
    """``tags``, then what ``words`` adds: a hashtag already declared is declared once."""
    declared = {hashtag_key(tag["name"]) for tag in tags if tag.get("type") == "Hashtag"}
    return tags + [
        tag
        for tag in words.tags()
        if tag["type"] != "Hashtag" or hashtag_key(tag["name"]) not in declared
    ]


def mentioned_names(note) -> frozenset[str]:
    """The accounts a note's ``Mention`` tags name, as lowercased ``name@server``."""
    tags = note.get("tag") if isinstance(note, dict) else None
    if isinstance(tags, dict):
        tags = [tags]
    names = set()
    for tag in tags if isinstance(tags, list) else []:
        name = tag.get("name") if isinstance(tag, dict) and tag.get("type") == "Mention" else None
        if isinstance(name, str):
            names.add(name.lstrip("@").lower())
    return frozenset(names)


def shown(text: str, *, author_host: str = "", mentioned=frozenset()) -> SafeString:
    """Return text a member wrote, linked for reading here: accounts and hashtags open our pages.

    Only the accounts its note declares are linked (``mentioned``, from :func:`mentioned_names`);
    a bare @name is an account of the author's server, as on Mastodon. Nothing is looked up.
    """
    author_host = (author_host or here()).lower()

    def mention(user: str, host: str) -> str | None:
        host = host or author_host
        if f"{user}@{host}".lower() not in mentioned:
            return None
        page = _account_page(user, host)
        return mention_link(page, user) if page else None

    return mark_safe(_rendered(text, mention=mention, hashtag=hashtag_link))


_NO_ADDRESS = re.compile(r"(?!)")


def _account_page(username: str, host: str) -> str:
    if not _USERNAME.fullmatch(username) or not host:
        return ""
    if host == here():
        return reverse("actor", args=[username])
    return remote_profile_url(host, username)


def links_here(html: str, tags) -> str:
    """Point the account and hashtag links of a post's sanitised markup at their pages here.

    Each account's server is read off the post's ``Mention`` tags, else off the link itself.
    """
    if not html or "mention" not in html:
        return html
    servers: dict[str, list[str]] = {}
    for name in mentioned_names({"tag": tags}):
        user, _, host = name.partition("@")
        servers.setdefault(user, []).append(host)

    def here_instead(attrs, new=False):
        classes = (attrs.get((None, "class")) or "").split()
        text = attrs.get("_text") or ""
        if "mention" not in classes:
            return attrs
        if "hashtag" in classes:
            page = hashtag_href(text[1:]) if text.startswith("#") and len(text) > 1 else ""
        else:
            user, _, host = text.lstrip("@").partition("@")
            href = attrs.get((None, "href")) or ""
            hosts = servers.get(user.lower(), [])
            own = _host(href)
            host = (host or (own if own in hosts else "") or next(iter(hosts), own)).lower()
            page = _account_page(user, host)
        if page:
            attrs[(None, "href")] = page
            attrs.pop((None, "target"), None)
        return attrs

    return Linker(callbacks=[here_instead], url_re=_NO_ADDRESS, parse_email=False).linkify(html)
