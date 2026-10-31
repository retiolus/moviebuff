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
from django.utils.cache import patch_vary_headers

from fedi.audience import OPEN_VISIBILITIES
from fedi.keys import signer_of
from fedi.models import FediActor
from moviebuff.throttle import WINDOW, client_address, within_budget
from moviebuff.visibility import may_fetch_ours


def page_number(asked: str) -> int:
    """Return the collection page asked for, or answer that there is no such page."""
    try:
        page = int(asked)
    except ValueError:
        raise Http404 from None
    if page < 1:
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


class BudgetSpent(Exception):
    """A reader signing its GETs has asked for more than its budget this minute."""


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

    What is open takes no signer, so no signature is read and nothing is spent:
    it is never refused for the signature it came with.
    Anybody else asking for what is closed is answered as though it did not exist.
    """
    if visibility in OPEN_VISIBILITIES:
        return None
    return reader_given(signer_for(request), actor=actor, visibility=visibility, named=named)


def reader_given(
    signer: str | None, *, actor: FediActor, visibility: str, named: Iterable[str] = ()
) -> str | None:
    """Return who something of ``actor``'s is read for, its signature already read and counted.

    For a view that reads the signature before it knows what is asked for, so
    that what it answers a reader past the budget says nothing about the thing.
    """
    if visibility in OPEN_VISIBILITIES:
        return None
    if not may_fetch_ours(signer, actor=actor, visibility=visibility, named=named):
        raise Http404
    return signer
