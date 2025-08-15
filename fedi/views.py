from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import JsonResponse, Http404, HttpResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.core.cache import cache
from urllib.parse import urlparse
from math import ceil
import json
import re

from .models import FediFollower, FediActivity
from .utils import (
    HttpSignatureError,
    absolute_url,
    post_activity,
    verify_http_signature,
)

PAGE_SIZE = 10


def nodeinfo_wellknown(request):
    """Expose NodeInfo discovery document."""
    href = request.build_absolute_uri(reverse("nodeinfo_2_1"))
    data = {
        "links": [
            {
                "rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                "href": href,
            }
        ]
    }
    return JsonResponse(data)


def nodeinfo_2_1(request):
    """Expose basic NodeInfo 2.1 metadata."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    User = get_user_model()
    data = {
        "version": "2.1",
        "software": {
            "name": "MovieBuff",
            "version": settings.MOVIEBUFF_VERSION,
        },
        "protocols": ["activitypub"],
        "services": {"inbound": [], "outbound": []},
        "openRegistrations": True,
        "usage": {"users": {"total": User.objects.count()}},
        "metadata": {},
    }
    return JsonResponse(data)


def webfinger(request):
    """Return a minimal WebFinger JRD for a local ActivityPub actor."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    resource = request.GET.get("resource")
    if not resource:
        raise Http404

    match = re.match(r"^acct:([^@]+)@([^@]+)$", resource)
    if not match:
        raise Http404
    username, domain = match.groups()

    parsed_domain = urlparse(settings.ACTIVITYPUB_DOMAIN.rstrip("/"))
    host = parsed_domain.hostname
    if domain != host:
        raise Http404

    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404

    profile = user.userprofile
    if not profile.fedi_enabled or not profile.fedi_discoverable:
        raise Http404

    actor_url = absolute_url(reverse("actor", args=[username]))
    data = {
        "subject": f"acct:{username}@{host}",
        "links": [
            {
                "rel": "self",
                "type": "application/activity+json",
                "href": actor_url,
            }
        ],
    }
    return JsonResponse(data, content_type="application/jrd+json")


def actor(request, username):
    """Return an ActivityPub Person for a local user."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404

    profile = user.userprofile
    if not profile.fedi_enabled:
        raise Http404

    actor = user.fediactor

    actor_url = absolute_url(reverse("actor", args=[username]))
    inbox_url = absolute_url(reverse("inbox", args=[username]))
    outbox_url = absolute_url(reverse("outbox", args=[username]))
    followers_url = absolute_url(reverse("followers", args=[username]))

    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": actor_url,
        "type": "Person",
        "preferredUsername": user.username,
        "inbox": inbox_url,
        "outbox": outbox_url,
        "followers": followers_url,
        "publicKey": {
            "id": f"{actor_url}#main-key",
            "owner": actor_url,
            "publicKeyPem": actor.public_key_pem,
        },
    }

    response = JsonResponse(data, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


def outbox(request, username):
    """Return a paginated outbox for a local user."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404

    profile = user.userprofile
    if not profile.fedi_enabled:
        raise Http404

    actor = user.fediactor
    activities = actor.activities.order_by("-created_at")
    outbox_url = absolute_url(reverse("outbox", args=[username]))
    total = activities.count()
    page = request.GET.get("page")

    if page:
        try:
            page = int(page)
        except ValueError:
            raise Http404
        last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        items = [a.payload for a in activities[start:end]]
        data = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"{outbox_url}?page={page}",
            "type": "OrderedCollectionPage",
            "partOf": outbox_url,
            "orderedItems": items,
        }
        if page < last_page:
            data["next"] = f"{outbox_url}?page={page + 1}"
        if page > 1:
            data["prev"] = f"{outbox_url}?page={page - 1}"
        response = JsonResponse(data, content_type="application/activity+json")
        response["Vary"] = "Accept"
        return response

    last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": outbox_url,
        "type": "OrderedCollection",
        "totalItems": total,
        "first": f"{outbox_url}?page=1",
        "last": f"{outbox_url}?page={last_page}",
    }
    response = JsonResponse(data, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


def followers(request, username):
    """Return a paginated followers collection for a local user."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404

    profile = user.userprofile
    if not profile.fedi_enabled:
        raise Http404

    actor = user.fediactor
    followers_url = absolute_url(reverse("followers", args=[username]))
    followers_qs = actor.followers.filter(state=FediFollower.ACCEPTED).order_by("-created_at")
    total = followers_qs.count()
    page = request.GET.get("page")

    if page:
        try:
            page = int(page)
        except ValueError:
            raise Http404
        last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        items = [f.remote_actor_id for f in followers_qs[start:end]]
        data = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"{followers_url}?page={page}",
            "type": "CollectionPage",
            "partOf": followers_url,
            "items": items,
        }
        if page < last_page:
            data["next"] = f"{followers_url}?page={page + 1}"
        if page > 1:
            data["prev"] = f"{followers_url}?page={page - 1}"
        response = JsonResponse(data, content_type="application/activity+json")
        response["Vary"] = "Accept"
        return response

    last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": followers_url,
        "type": "Collection",
        "totalItems": total,
        "first": f"{followers_url}?page=1",
        "last": f"{followers_url}?page={last_page}",
    }
    response = JsonResponse(data, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


def activity(request, activity_id):
    """Return a single Activity by its AP ID."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    ap_id = absolute_url(reverse("activity", args=[str(activity_id)]))
    try:
        activity = FediActivity.objects.get(ap_id=ap_id)
    except FediActivity.DoesNotExist:
        raise Http404

    response = JsonResponse(activity.payload, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


@csrf_exempt
def inbox(request, username):
    """Handle incoming activities for a local user."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    if request.method != "POST":
        return HttpResponse(status=405)
    if request.content_type != "application/activity+json":
        return HttpResponse(status=415)
    if len(request.body) > settings.FEDI_INBOX_MAX_BODY:
        return HttpResponse(status=413)
    ip = request.META.get("REMOTE_ADDR", "")
    if ip:
        key = f"fedi:inbox:{ip}"
        count = cache.get(key, 0)
        if count >= settings.FEDI_INBOX_RATELIMIT:
            return HttpResponse(status=429)
        cache.set(key, count + 1, 60)

    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404

    profile = user.userprofile
    actor = getattr(user, "fediactor", None)
    if not actor:
        raise Http404

    try:
        activity = json.loads(request.body)
    except Exception:
        return HttpResponse(status=400)

    try:
        remote_actor = verify_http_signature(request)
    except HttpSignatureError:
        return HttpResponse(status=401)

    activity_type = activity.get("type")
    if activity_type == "Follow" and activity.get("object") == actor.actor_id:
        inbox_url = remote_actor.get("inbox")
        shared_inbox = remote_actor.get("endpoints", {}).get("sharedInbox", "")
        if profile.fedi_enabled:
            follower, _ = FediFollower.objects.get_or_create(
                actor=actor,
                remote_actor_id=activity.get("actor"),
                defaults={"inbox": inbox_url, "shared_inbox": shared_inbox},
            )
            if inbox_url:
                follower.inbox = inbox_url
            if shared_inbox:
                follower.shared_inbox = shared_inbox
            follower.state = FediFollower.PENDING
            follower.last_http_status = None
            follower.last_error = ""
            follower.save()
            accept = {
                "@context": ["https://www.w3.org/ns/activitystreams"],
                "type": "Accept",
                "actor": actor.actor_id,
                "object": {
                    "type": "Follow",
                    "actor": activity.get("actor"),
                    "object": actor.actor_id,
                },
                "to": [activity.get("actor")],
            }
            if inbox_url:
                try:
                    resp = post_activity(actor, inbox_url, accept)
                    status_obj = getattr(resp, "status_code", None)
                    status = status_obj if isinstance(status_obj, int) else None
                    follower.last_http_status = status
                    if status is None or 200 <= status < 300:
                        follower.state = FediFollower.ACCEPTED
                    else:
                        follower.last_error = str(getattr(resp, "text", ""))
                except Exception as exc:
                    follower.last_error = str(exc)
                follower.save()
            return HttpResponse(status=202)
        else:
            reject = {
                "@context": ["https://www.w3.org/ns/activitystreams"],
                "type": "Reject",
                "actor": actor.actor_id,
                "object": activity,
            }
            if inbox_url:
                post_activity(actor, inbox_url, reject)
            return HttpResponse(status=403)
    elif activity_type == "Undo":
        obj = activity.get("object", {})
        if isinstance(obj, dict) and obj.get("type") == "Follow" and obj.get(
            "object"
        ) == actor.actor_id:
            FediFollower.objects.filter(
                actor=actor, remote_actor_id=obj.get("actor")
            ).delete()
            return HttpResponse(status=202)

    return HttpResponse(status=202)

