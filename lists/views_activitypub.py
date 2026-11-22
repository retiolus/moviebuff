"""A list as another server reads it: its ``Shelf`` at the list's address, and its titles.

Access follows the list's visibility for the request's signer; unreadable answers 404.
"""

from django.conf import settings
from django.http import Http404
from django.shortcuts import redirect
from django.utils.cache import patch_vary_headers

from fedi.services.list_notes import ITEMS_PAGE_SIZE, items_collection, items_page, list_document
from fedi.serving import as2, page_number, reader_given, signed_reads_budgeted, signer_for
from fedi.utils import wants_activitypub

from .models import List, Visibility
from .selectors import list_header, listed_works


def _list_read(request, list_id):
    """Return a list another server asks for, its author, and who it is read for.

    The signer is read first: with sequential ids, a 429 on some would reveal followers-only lists.
    """
    signer = signer_for(request)
    lst = (
        List.objects.select_related("owner__fediactor", "owner__userprofile")
        .filter(pk=list_id)
        .first()
    )
    actor = getattr(lst.owner, "fediactor", None) if lst else None
    profile = getattr(lst.owner, "userprofile", None) if lst else None
    if not (settings.ACTIVITYPUB_ENABLED and actor and profile and profile.fedi_enabled):
        raise Http404
    # Shared with accounts on this server only, so no signer elsewhere is one it is for.
    if lst.visibility == Visibility.PRIVATE:
        raise Http404
    return lst, actor, reader_given(signer, actor=actor, visibility=lst.visibility)


def list_as_activitystreams(request, list_id):
    """Answer the list's address with its ``Shelf``, its titles named by reference."""
    lst, actor, signer = _list_read(request, list_id)
    document = list_document(list_header(lst), author=actor.actor_id, total=lst.entries.count())
    return as2(document, signer=signer)


@signed_reads_budgeted
def list_items(request, list_id):
    """Answer the collection of a list's titles, or one page of a hundred of them."""
    if not wants_activitypub(request):
        # An address for servers. A reader goes to the list's page whatever stands at this number,
        # so nothing says which lists exist.
        response = redirect("list_detail", list_id=list_id)
        patch_vary_headers(response, ["Accept"])
        return response
    lst, actor, signer = _list_read(request, list_id)
    header, total = list_header(lst), lst.entries.count()
    asked = request.GET.get("page")
    if asked is None:
        return as2(items_collection(header, total=total), signer=signer)
    page = page_number(asked)
    start = (page - 1) * ITEMS_PAGE_SIZE
    works = listed_works(lst, start=start, stop=start + ITEMS_PAGE_SIZE)
    return as2(items_page(header, total=total, page=page, works=works), signer=signer)
