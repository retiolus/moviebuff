"""Serving what is ours to another server: who signed a read, and what that lets them have.

A GET another server signs is read for the account that signed it, and that
account alone: the answers say so to every cache on the way. Reading a
signature costs a lookup and a check, so signed reads are held to a budget,
and nothing about what is asked for is learnt before that budget is spent.
"""

from collections.abc import Iterable
from functools import wraps

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.urls import get_resolver
from django.utils.cache import patch_vary_headers

from fedi.audience import OPEN_VISIBILITIES
from fedi.keys import claimed_signer, signer_of
from fedi.models import FediActor
from fedi.services.blocks import reads_nothing_of
from fedi.services.domains import is_suspended
from moviebuff.throttle import WINDOW, client_address, within_budget
from moviebuff.visibility import may_fetch_ours

# Beyond it, a page's offset would overflow the 64-bit integer a database counts rows
# in, whatever a page holds below four billion items, and the query would fail.
LAST_PAGE = 2**31


def page_number(asked: str) -> int:
    """Return the collection page asked for, or answer that there is no such page."""
    try:
        page = int(asked)
    except ValueError:
        raise Http404 from None
    if not 1 <= page <= LAST_PAGE:
        raise Http404
    return page


def as2(data, *, signer) -> JsonResponse:
    """Answer in ActivityStreams, saying that who signed the request shapes the answer.

    Read for one account, it is that account's: no cache on the way may hand it
    to whoever asks next.
    """
    response = JsonResponse(data, content_type="application/activity+json")
    patch_vary_headers(response, ["Accept", "Signature"])
    if signer:
        response["Cache-Control"] = "private, no-store"
    return response


def shaped_by_signer(response, *, refused: bool):
    """Say the answer turns on who signed, and keep a refusal out of every cache."""
    patch_vary_headers(response, ["Accept", "Signature"])
    if refused:
        response["Cache-Control"] = "private, no-store"
    return response


def refused(request: HttpRequest, actor: FediActor) -> bool:
    """Whether the request is signed, verifiably, by an account kept from ``actor``.

    The key it names is looked at first, so a read signed by anybody else costs
    no check. A claim naming such an account is believed only once its signature
    holds: refusing on the claim alone would let anyone learn whom a member
    blocked, or who blocked them, by naming accounts until one was refused. A
    forged claim is answered as a read nobody signed. Never counted against the
    signed-read budget either, or a ``429`` would tell the same thing.
    """
    claimed = claimed_signer(request)
    if not claimed or not reads_nothing_of(actor, claimed):
        return False
    return reads_nothing_of(actor, signer_of(request))


class BudgetSpent(Exception):
    """A reader signing its GETs has asked for more than its budget this minute."""


class ReaderRefused(Http404):
    """An open post asked for by an account kept from its author, signing as itself.

    Answered as any missing page is, but never cached: anybody else asking for
    the same address reads the post.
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

    A signature costs a lookup and a check to read, and an unsigned GET costs
    neither, so it is the reads that take one which are counted.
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

    What is open takes no signer, so nothing is spent. It is refused only to an
    account kept from its author, signing as itself — see :func:`refused`.
    Anybody else asking for what is closed is answered as though it did not exist,
    and everybody asking for anything of a suspended member's.
    """
    if is_suspended(actor.actor_id):
        raise Http404
    if visibility in OPEN_VISIBILITIES:
        if refused(request, actor):
            raise ReaderRefused
        return None
    return reader_given(signer_for(request), actor=actor, visibility=visibility, named=named)


def reader_given(
    signer: str | None, *, actor: FediActor, visibility: str, named: Iterable[str] = ()
) -> str | None:
    """Return who something of ``actor``'s is read for, its signature already read and counted.

    For a view that reads the signature before it knows what is asked for, so
    that what it answers a reader past the budget says nothing about the thing.
    """
    if is_suspended(actor.actor_id):
        raise Http404
    if visibility in OPEN_VISIBILITIES:
        if reads_nothing_of(actor, signer):
            raise ReaderRefused
        return None
    if not may_fetch_ours(
        signer, actor=actor, visibility=visibility, named=named
    ) or reads_nothing_of(actor, signer):
        raise Http404
    return signer
