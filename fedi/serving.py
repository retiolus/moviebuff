"""Serving what is ours to another server: who signed a read, and what that lets them have."""

from collections.abc import Callable, Iterable
from functools import wraps
from math import ceil

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db.models import Model, QuerySet
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotFound, JsonResponse
from django.urls import get_resolver
from django.utils.cache import patch_cache_control, patch_vary_headers

from fedi.audience import OPEN_VISIBILITIES
from fedi.keys import claimed_signer, signer_of
from fedi.models import FediActor
from fedi.services.blocks import reads_nothing_of
from fedi.services.domains import is_suspended
from moviebuff.throttle import WINDOW, client_address, within_budget
from moviebuff.visibility import may_fetch_ours

# Beyond this a page offset overflows the database's 64-bit row counter and the query fails.
LAST_PAGE = 2**31

# Items on one page of an outbox or a follow collection.
PAGE_SIZE = 10

# Seconds a shared cache may keep an answer that is the same for every reader: long enough
# to serve the servers a boost sends all at once from one copy.
SHARED_FOR = 60


def page_number(asked: str) -> int:
    """Return the collection page asked for, or answer that there is no such page."""
    try:
        page = int(asked)
    except ValueError:
        raise Http404 from None
    if not 1 <= page <= LAST_PAGE:
        raise Http404
    return page


def paged_collection(
    url: str, rows: QuerySet, asked: str | None, items: Callable[[list[Model]], list]
) -> dict:
    """Return the ``OrderedCollection`` of ``rows`` at ``url``, newest first, or its page ``asked``.

    Rows written in the same instant are told apart by key, or a page boundary repeats or skips one.
    """
    rows = rows.order_by("-created_at", "-pk")
    total = rows.count()
    last_page = max(1, ceil(total / PAGE_SIZE))
    context = ["https://www.w3.org/ns/activitystreams"]
    if not asked:
        return {
            "@context": context,
            "id": url,
            "type": "OrderedCollection",
            "totalItems": total,
            "first": f"{url}?page=1",
            "last": f"{url}?page={last_page}",
        }
    page = page_number(asked)
    start = (page - 1) * PAGE_SIZE
    data = {
        "@context": context,
        "id": f"{url}?page={page}",
        "type": "OrderedCollectionPage",
        "partOf": url,
        "orderedItems": items(list(rows[start : start + PAGE_SIZE])),
    }
    if page < last_page:
        data["next"] = f"{url}?page={page + 1}"
    if page > 1:
        data["prev"] = f"{url}?page={page - 1}"
    return data


def shared(response):
    """Let a shared cache keep an answer that is the same for every reader, for a minute.

    A minute more while it asks again, and never beyond: what is deleted stops being served.
    """
    patch_cache_control(
        response, public=True, max_age=SHARED_FOR, stale_while_revalidate=SHARED_FOR
    )
    return response


def open_to_browsers(view):
    """Let a page on any site read the answer, a 404 too, as WebFinger owes (RFC 7033 §5)."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method == "OPTIONS":
            response = HttpResponse(status=204)
        else:
            try:
                response = view(request, *args, **kwargs)
            except Http404:
                response = HttpResponseNotFound()
        response["Access-Control-Allow-Origin"] = "*"
        response["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS"
        response["Access-Control-Max-Age"] = "86400"
        return response

    return wrapper


def as2(data, *, signer) -> JsonResponse:
    """Answer in ActivityStreams, saying that who signed the request shapes the answer.

    Read for one account, no cache on the way may hand it to the next asker.
    """
    response = JsonResponse(data, content_type="application/activity+json")
    patch_vary_headers(response, ["Accept", "Signature"])
    if signer:
        response["Cache-Control"] = "private, no-store"
        return response
    return shared(response)


def shaped_by_signer(response, *, refused: bool):
    """Say the answer turns on who signed, and keep a refusal out of every cache."""
    patch_vary_headers(response, ["Accept", "Signature"])
    if refused:
        response["Cache-Control"] = "private, no-store"
        return response
    return shared(response)


def refused(request: HttpRequest, actor: FediActor) -> bool:
    """Whether the request is signed, verifiably, by an account kept from ``actor``.

    Believed only once the signature holds, and not budgeted: either would reveal a block.
    """
    claimed = claimed_signer(request)
    if not claimed or not reads_nothing_of(actor, claimed):
        return False
    return reads_nothing_of(actor, signer_of(request))


class BudgetSpent(Exception):
    """A reader signing its GETs has asked for more than its budget this minute."""


class AuthorSuspended(PermissionDenied):
    """Something open of a member suspended or awaiting erasure: ``403``, as Mastodon answers."""


def kept_back(actor: FediActor, visibility: str) -> None:
    """Refuse what is ``actor``'s while they are suspended; what is closed reads as absent."""
    if is_suspended(actor.actor_id):
        raise AuthorSuspended if visibility in OPEN_VISIBILITIES else Http404


class ReaderRefused(Http404):
    """An open post asked for by an account kept from its author, signing as itself.

    Answered as a missing page, never cached.
    """


def signed_reads_budgeted(view):
    """Answer ``429`` to a reader that signs past its budget, the way the inbox does."""

    @wraps(view)
    def budgeted(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except BudgetSpent:
            response = HttpResponse(status=429)
            response["Retry-After"] = str(WINDOW)
            return response
        except ReaderRefused as refusal:
            not_found = get_resolver(getattr(request, "urlconf", None)).resolve_error_handler(404)
            return shaped_by_signer(not_found(request, refusal), refused=True)

    return budgeted


def signer_for(request: HttpRequest) -> str | None:
    """Return who signed the request, out of their budget.

    Only signed reads are counted: they cost a lookup and a check, an unsigned GET costs neither.
    """
    if "Signature" in request.headers and not within_budget(
        "fedi:signed-get", client_address(request), settings.FEDI_SIGNED_GET_RATELIMIT
    ):
        raise BudgetSpent
    return signer_of(request)


def reader_for(
    request: HttpRequest, *, actor: FediActor, visibility: str, named: Iterable[str] = ()
) -> str | None:
    """Return who something of ``actor``'s is read for, reading the signature only when it decides.

    What is open takes no signer; what is closed answers as though absent.
    """
    kept_back(actor, visibility)
    if visibility in OPEN_VISIBILITIES:
        if refused(request, actor):
            raise ReaderRefused
        return None
    return reader_given(signer_for(request), actor=actor, visibility=visibility, named=named)


def reader_given(
    signer: str | None, *, actor: FediActor, visibility: str, named: Iterable[str] = ()
) -> str | None:
    """Return who something of ``actor``'s is read for, its signature already read and counted.

    For a view that reads the signature before it knows what is asked.
    """
    kept_back(actor, visibility)
    if visibility in OPEN_VISIBILITIES:
        if reads_nothing_of(actor, signer):
            raise ReaderRefused
        return None
    if not may_fetch_ours(
        signer, actor=actor, visibility=visibility, named=named
    ) or reads_nothing_of(actor, signer):
        raise Http404
    return signer
