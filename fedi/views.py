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
import time
import uuid
import logging

from .models import FediFollower, FediActivity
from .utils import (
    HttpSignatureError,
    absolute_url,
    verify_http_signature,
    fetch_actor,
    build_signed_headers,
    post_activity,
    normalize_ap_id,
)
import requests
from moviebuff.logs import log_evt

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
    log_evt(
        "webfinger.get",
        resource=resource,
        href=actor_url,
        content_type="application/jrd+json",
        status=200,
    )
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
    log_evt(
        "actor.get",
        accept_header=accept,
        content_type="application/activity+json",
        vary_accept=True,
        actor_id=actor_url,
        inbox=inbox_url,
        outbox=outbox_url,
        followers=followers_url,
        public_key_id=f"{actor_url}#main-key",
        status=200,
        match_actor_href=True,
    )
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

    ap_type = activity.get("type", "unknown")
    log_evt(
        "inbox.post.received",
        ap_type=ap_type,
        activity_id=activity.get("id"),
        remote_actor=activity.get("actor", ""),
        object_id=activity.get("object"),
        content_type=request.content_type,
        http_method=request.method,
        ip=ip,
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
        has_signature="Signature" in request.headers,
        has_digest="Digest" in request.headers,
    )

    log_evt(
        "inbox.signature.verify.start",
        ap_type=ap_type,
        activity_id=activity.get("id"),
        remote_actor=activity.get("actor", ""),
        object_id=activity.get("object"),
        has_signature="Signature" in request.headers,
        has_digest="Digest" in request.headers,
    )
    try:
        signed_actor, key_id = verify_http_signature(request)
    except HttpSignatureError as exc:
        log_evt(
            "inbox.signature.verified",
            ok=False,
            error_class=exc.__class__.__name__,
            error_msg=str(exc),
            status=401,
        )
        return HttpResponse(status=401)

    log_evt(
        "inbox.signature.verified",
        ok=True,
        key_id=key_id,
        owner=signed_actor.get("id"),
        status=202,
    )

    remote_actor_id = activity.get("actor")
    if isinstance(remote_actor_id, dict):
        remote_actor_id = remote_actor_id.get("id")
    obj = activity.get("object")
    obj_id = obj.get("id") if isinstance(obj, dict) else obj

    log_evt(
        "inbox.route.type",
        ap_type=ap_type,
        activity_id=activity.get("id"),
        remote_actor=remote_actor_id,
        object_id=obj_id,
    )

    activity_type = ap_type
    if activity_type == "Follow":
        norm_actor_id = normalize_ap_id(actor.actor_id)
        norm_obj_id = normalize_ap_id(obj_id) if obj_id else ""
        if norm_obj_id != norm_actor_id:
            log_evt(
                "follow.skip.not_for_this_actor",
                ap_type="Follow",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                object_id=obj_id,
                expected=actor.actor_id,
            )
            return HttpResponse(status=202)
        remote_actor = {}
        inbox_url = ""
        shared_inbox = ""
        target_inbox_url = ""
        if remote_actor_id:
            try:
                remote_actor = fetch_actor(remote_actor_id)
            except HttpSignatureError:
                remote_actor = {}
            inbox_url = remote_actor.get("inbox") or ""
            shared_inbox = remote_actor.get("endpoints", {}).get("sharedInbox", "")
            target_inbox_url = inbox_url or shared_inbox
        if profile.fedi_enabled and remote_actor_id:
            log_evt(
                "follow.received",
                ap_type="Follow",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                object_id=actor.actor_id,
                follower=remote_actor_id,
                followee=actor.actor_id,
                has_signature="Signature" in request.headers,
                has_digest="Digest" in request.headers,
            )
            follower, _ = FediFollower.objects.get_or_create(
                actor=actor,
                remote_actor_id=remote_actor_id,
                defaults={"inbox": target_inbox_url, "shared_inbox": shared_inbox},
            )
            if inbox_url:
                follower.inbox = inbox_url
            elif target_inbox_url:
                follower.inbox = target_inbox_url
            if shared_inbox:
                follower.shared_inbox = shared_inbox
            follower.state = FediFollower.PENDING
            follower.last_http_status = None
            follower.last_error = ""
            follower.save()
            log_evt("follow.pending", follower_id=follower.id, state="pending")
            follow_id = activity.get("id")
            accept_object = (
                follow_id
                if follow_id
                else {"type": "Follow", "actor": remote_actor_id, "object": actor.actor_id}
            )
            accept = {
                "@context": ["https://www.w3.org/ns/activitystreams"],
                "id": f"{actor.actor_id}/accepts/{uuid.uuid4()}",
                "type": "Accept",
                "actor": actor.actor_id,
                "object": accept_object,
                "to": [remote_actor_id],
            }
            if target_inbox_url:
                body = json.dumps(accept).encode()
                headers, signing_string = build_signed_headers(actor, target_inbox_url, body)
                log_extra = {}
                if settings.FEDI_LOG_SIGNING_STRING:
                    log_extra["signing_string"] = signing_string[:256]
                log_evt(
                    "accept.build",
                    ap_type="Accept",
                    activity_id=activity.get("id"),
                    actor=actor.actor_id,
                    remote_actor=remote_actor_id,
                    object_id=remote_actor_id,
                    target=target_inbox_url,
                    key_id=f"{actor.actor_id}#main-key",
                    has_digest=True,
                    headers_signed="(request-target) host date digest",
                    **log_extra,
                )
                log_evt("accept.sign", key_id=f"{actor.actor_id}#main-key")
                log_evt(
                    "accept.send.attempt",
                    follower_id=follower.id,
                    target_inbox_url=target_inbox_url,
                    timeout_s=10,
                )
                start = time.monotonic()
                error_class = error_msg = None
                try:
                    resp = requests.post(
                        target_inbox_url, data=body, headers=headers, timeout=10
                    )
                    status_obj = getattr(resp, "status_code", None)
                    status = status_obj if isinstance(status_obj, int) else None
                except Exception as exc:  # pragma: no cover - network errors
                    resp = None
                    status = None
                    error_class = exc.__class__.__name__
                    error_msg = str(exc)
                elapsed_ms = int((time.monotonic() - start) * 1000)
                if resp is None:
                    ok = False
                else:
                    ok = 200 <= resp.status_code < 300
                if status is not None:
                    follower.last_http_status = status
                if ok:
                    new_state = FediFollower.ACCEPTED
                else:
                    new_state = FediFollower.PENDING
                    if resp is not None:
                        follower.last_error = str(getattr(resp, "text", ""))
                state_transition = f"{FediFollower.PENDING}->{new_state}"
                follower.state = new_state
                follower.save()
                log_evt(
                    "accept.send.result",
                    follower_id=follower.id,
                    status=status,
                    ok=ok,
                    elapsed_ms=elapsed_ms,
                    last_http_status=status,
                    state_transition=state_transition,
                    error_type=error_class,
                    error_message=error_msg,
                )
                if state_transition != f"{FediFollower.PENDING}->{FediFollower.PENDING}":
                    log_evt(
                        "follower.state.change",
                        follower_id=follower.id,
                        from_=FediFollower.PENDING,
                        to=new_state,
                        last_http_status=status,
                    )
            else:
                log_evt(
                    "accept.skipped.no_inbox",
                    follower_id=follower.id,
                    remote_actor=remote_actor_id,
                )
            return HttpResponse(status=202)
        else:
            reject = {
                "@context": ["https://www.w3.org/ns/activitystreams"],
                "type": "Reject",
                "actor": actor.actor_id,
                "object": activity,
            }
            if remote_actor_id and target_inbox_url:
                post_activity(actor, target_inbox_url, reject)
            return HttpResponse(status=403)
    elif activity_type == "Undo":
        obj = activity.get("object", {})
        if isinstance(obj, dict) and obj.get("type") == "Follow" and obj.get(
            "object"
        ) == actor.actor_id:
            qs = FediFollower.objects.filter(
                actor=actor, remote_actor_id=obj.get("actor")
            )
            deleted, _ = qs.delete()
            log_evt(
                "undo.follow.received",
                ap_type="Undo",
                activity_id=activity.get("id"),
                remote_actor=obj.get("actor"),
                object_id=actor.actor_id,
                follower_id=obj.get("actor"),
                deleted=bool(deleted),
            )
            return HttpResponse(status=202)

    return HttpResponse(status=202)

