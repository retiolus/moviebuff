"""The pages of a list: reading it, changing it, sharing it, and putting a work on one.

A list somebody may not read answers 404 rather than 403, so its address does
not tell a stranger that it exists. One they may read but not change answers
403 to an attempt to change it.
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.utils.html import escape, format_html
from django.utils.safestring import SafeString, mark_safe
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.serving import signed_reads_budgeted
from fedi.utils import wants_activitypub
from moviebuff.pagination import page_of, paged_render
from moviebuff.shelves import LIST, POSITION, read_shelf
from movies.models import Movie
from tv.models import TvShow

from .forms import NEW_LIST, EditorListForm, ListForm, NoteForm, PickListForm, RoleForm, ShareForm
from .models import NOTE_MAX_LENGTH, List, ListEntry, ListMember, Visibility
from .selectors import (
    can_edit,
    can_manage,
    can_view,
    list_cards,
    lists_editable_by,
    lists_holding,
    post_address,
    role_of,
)
from .services import (
    ListError,
    entry_add,
    entry_move,
    entry_remove,
    entry_set_note,
    list_create,
    list_delete,
    list_update,
    member_remove,
    member_share,
)
from .views_activitypub import list_as_activitystreams

# Rows, not posters: a row is a line tall, and a list read in order is read
# best without being cut every dozen entries.
ENTRIES_PER_PAGE = 100

WORKS = {"movie": Movie, "show": TvShow}


def _linked(message: str, **parts: tuple[str, str]) -> SafeString:
    """Return a translated message whose names lead to what they name.

    Each part is ``(text, url)``. The sentence is the catalogue's and the names
    are whatever somebody typed into a list's title, so both are escaped; only
    the links around the names are markup.
    """
    links = {
        key: format_html('<a href="{}">{}</a>', url, text) for key, (text, url) in parts.items()
    }
    return mark_safe(escape(message) % links)


def _list_for(request, list_id, *, allowed=can_view) -> List:
    """Return the list if ``allowed`` lets the reader at it, else 404 or 403."""
    lst = get_object_or_404(
        List.objects.select_related("owner").prefetch_related("members__user"), pk=list_id
    )
    if not can_view(lst, request.user):
        raise Http404
    if not allowed(lst, request.user):
        raise PermissionDenied
    return lst


# What an address may ask a list to be read by, kept across an edit so the reader
# comes back to the reading they were in.
READING = ("sort", "order", "decade", "genre")


def _back_to_entry(request, entry: ListEntry):
    """Return to the list holding ``entry``, read as it was, scrolled to the entry.

    In the list's own order the entry's page is worked out; in any other reading
    the list opens on its first page, which a list of a hundred titles is.
    """
    url = reverse("list_detail", args=[entry.list_id])
    asked = QueryDict(request.POST.get("reading", ""))
    reading = QueryDict(mutable=True)
    for key in READING:
        if asked.get(key):
            reading[key] = asked[key]
    if reading:
        return redirect(f"{url}?{reading.urlencode()}#entry-{entry.pk}")
    before = ListEntry.objects.filter(list_id=entry.list_id, position__lt=entry.position).count()
    page = before // ENTRIES_PER_PAGE + 1
    query = f"?page={page}" if page > 1 else ""
    return redirect(f"{url}{query}#entry-{entry.pk}")


@signed_reads_budgeted
def list_detail(request, list_id):
    # Before _list_for, whose rule asks who is signed in here: another server is nobody here.
    if wants_activitypub(request):
        return list_as_activitystreams(request, list_id)
    lst = _list_for(request, list_id)
    cards, shelf = read_shelf(request, LIST, list_cards(lst, request.user))
    page_obj, next_page_url = page_of(request, cards, ENTRIES_PER_PAGE)
    editable = can_edit(lst, request.user)
    response = paged_render(
        request,
        "lists/detail.html",
        "lists/components/entry_rows.html",
        {
            "lst": lst,
            "role": role_of(lst, request.user),
            "can_edit": editable,
            "can_manage": can_manage(lst, request.user),
            # Moving a title up means up the order its editors chose, so the
            # arrows are there only while the list is read in that order, the
            # right way round and whole.
            "can_reorder": editable
            and shelf["sort"] == POSITION
            and not shelf["descending"]
            and not shelf["narrowed"],
            "shelf": shelf,
            "page_obj": page_obj,
            "next_page_url": next_page_url,
            "post_url": post_address(lst, request.user),
        },
    )
    # One address, two answers: no cache may hand a reader the one written for a server.
    patch_vary_headers(response, ["Accept"])
    # Unlisted promises to keep a list out of discovery, and the rest are not for
    # crawlers either: list ids are numbered in sequence, so counting through them
    # is easy.
    if lst.visibility != Visibility.PUBLIC:
        response["X-Robots-Tag"] = "noindex"
    return response


def _own_lists(request) -> str:
    """Return the reader's Lists tab: where they land once the list they were on is gone."""
    return f"{reverse('actor', args=[request.user.username])}?tab=lists"


def _gone(request, to: str):
    """Say the list was deleted while the page was open, and go where something is left."""
    messages.error(request, _("That list was deleted in the meantime."))
    return redirect(to)


@login_required
def list_edit(request, list_id):
    lst = _list_for(request, list_id, allowed=can_edit)
    form_class = ListForm if can_manage(lst, request.user) else EditorListForm
    form = form_class(request.POST or None, instance=lst)
    if request.method == "POST" and form.is_valid():
        try:
            list_update(
                lst=lst,
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                visibility=form.cleaned_data.get("visibility"),
            )
        except List.DoesNotExist:
            return _gone(request, _own_lists(request))
        messages.success(request, _("List saved."))
        return redirect(lst)
    return render(request, "lists/edit.html", {"lst": lst, "form": form})


@login_required
@require_POST
def list_remove(request, list_id):
    lst = _list_for(request, list_id, allowed=can_manage)
    title = lst.title
    list_delete(lst=lst)
    messages.success(request, _("“%(name)s” deleted.") % {"name": title})
    return redirect(_own_lists(request))


@login_required
def list_share(request, list_id):
    lst = _list_for(request, list_id, allowed=can_manage)
    form = ShareForm(request.POST or None, lst=lst)
    if request.method == "POST" and form.is_valid():
        try:
            member, created = member_share(
                lst=lst, user=form.cleaned_data["handle"], role=form.cleaned_data["role"]
            )
        except List.DoesNotExist:
            return _gone(request, _own_lists(request))
        name = member.user.username
        if created:
            messages.success(
                request,
                _linked(
                    _("Shared with @%(name)s."),
                    name=(name, reverse("actor", args=[name])),
                ),
            )
        else:
            messages.success(request, _("@%(name)s’s access changed.") % {"name": name})
        return redirect("list_share", list_id=lst.pk)
    return render(
        request,
        "lists/share.html",
        {"lst": lst, "form": form, "members": lst.members.all()},
    )


@login_required
@require_POST
def list_member_role(request, list_id, member_id):
    lst = _list_for(request, list_id, allowed=can_manage)
    member = get_object_or_404(ListMember, pk=member_id, list=lst)
    form = RoleForm(request.POST)
    if form.is_valid():
        try:
            member_share(lst=lst, user=member.user, role=form.cleaned_data["role"])
        except List.DoesNotExist:
            return _gone(request, _own_lists(request))
        except ListError:
            messages.error(request, _("That access could not be given."))
        else:
            messages.success(
                request, _("@%(name)s’s access changed.") % {"name": member.user.username}
            )
    return redirect("list_share", list_id=lst.pk)


@login_required
@require_POST
def list_member_remove(request, list_id, member_id):
    """Take an account off the list: the owner removing it, or the account leaving."""
    lst = _list_for(request, list_id)
    member = get_object_or_404(ListMember, pk=member_id, list=lst)
    leaving = member.user_id == request.user.pk
    if not leaving and not can_manage(lst, request.user):
        raise PermissionDenied
    member_remove(member=member)
    if leaving:
        messages.success(request, _("You left “%(name)s”.") % {"name": lst.title})
        return redirect(_own_lists(request))
    messages.success(request, _("@%(name)s removed.") % {"name": member.user.username})
    return redirect("list_share", list_id=lst.pk)


def _entry_for(request, list_id, entry_id) -> ListEntry:
    lst = _list_for(request, list_id, allowed=can_edit)
    return get_object_or_404(
        ListEntry.objects.select_related("movie", "show"), pk=entry_id, list=lst
    )


@login_required
@require_POST
def entry_delete(request, list_id, entry_id):
    entry = _entry_for(request, list_id, entry_id)
    title = entry.work.display_title
    nearest = entry.list.entries.filter(position__gte=entry.position).exclude(pk=entry.pk).first()
    entry_remove(entry=entry)
    messages.success(
        request,
        _linked(_("“%(title)s” taken off the list."), title=(title, entry.work.get_absolute_url())),
    )
    if nearest is not None:
        return _back_to_entry(request, nearest)
    return redirect("list_detail", list_id=list_id)


@login_required
@require_POST
def entry_reorder(request, list_id, entry_id):
    entry = _entry_for(request, list_id, entry_id)
    try:
        entry.position = entry_move(entry=entry, direction=request.POST.get("direction", ""))
    except List.DoesNotExist:
        return _gone(request, _own_lists(request))
    except ListEntry.DoesNotExist:
        messages.error(request, _("That title was taken off the list in the meantime."))
        return redirect("list_detail", list_id=list_id)
    return _back_to_entry(request, entry)


@login_required
@require_POST
def entry_note(request, list_id, entry_id):
    entry = _entry_for(request, list_id, entry_id)
    form = NoteForm(request.POST)
    if form.is_valid():
        entry_set_note(entry=entry, note=form.cleaned_data["note"])
    else:
        messages.error(
            request, _("A note is at most %(limit)d characters.") % {"limit": NOTE_MAX_LENGTH}
        )
    return _back_to_entry(request, entry)


@login_required
def list_add(request, kind, work_id):
    """Put a film or a series on one of the reader's lists, or on a new one."""
    model = WORKS.get(kind)
    if model is None:
        raise Http404
    work = get_object_or_404(model, pk=work_id)
    editable = list(lists_editable_by(request.user))
    holding = lists_holding(work, request.user)
    form = PickListForm(request.POST or None, lists=editable, holding=holding)
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data["list"] == NEW_LIST:
            lst = list_create(
                owner=request.user,
                title=form.cleaned_data["title"].strip(),
                description=form.cleaned_data["description"],
                visibility=form.cleaned_data["visibility"],
                first_work=work,
                by=request.user,
            )
            messages.success(
                request,
                _linked(
                    _("“%(name)s” created, with “%(title)s” on it."),
                    name=(lst.title, lst.get_absolute_url()),
                    title=(work.display_title, work.get_absolute_url()),
                ),
            )
        else:
            lst = form.chosen_list()
            try:
                entry_add(lst=lst, work=work, by=request.user)
            except List.DoesNotExist:
                return _gone(request, request.path)
            messages.success(
                request,
                _linked(_("Added to “%(name)s”."), name=(lst.title, lst.get_absolute_url())),
            )
        # Back to the work, which is where the reader was and what the message
        # they are about to read is about.
        return redirect(work.get_absolute_url())
    return render(
        request,
        "lists/add.html",
        {"form": form, "work": work, "kind": kind, "holding": holding},
    )


@login_required
@require_POST
def list_take_off(request, list_id, kind, work_id):
    """Take a work off a list from the work's own page, and go back there."""
    lst = _list_for(request, list_id, allowed=can_edit)
    model = WORKS.get(kind)
    if model is None:
        raise Http404
    work = get_object_or_404(model, pk=work_id)
    entry = get_object_or_404(ListEntry, list=lst, **{kind: work})
    entry_remove(entry=entry)
    messages.success(
        request, _linked(_("Taken off “%(name)s”."), name=(lst.title, lst.get_absolute_url()))
    )
    return redirect(work.get_absolute_url())
