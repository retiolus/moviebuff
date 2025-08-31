import os

import django
import pytest
from django.core.management import call_command
from django.contrib.auth import get_user_model

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "moviebuff.settings")
os.environ.setdefault("TMDB_API_KEY", "test")
os.environ.setdefault("ACTIVITYPUB_DOMAIN", "https://example.com")
django.setup()
call_command("migrate", run_syncdb=True, verbosity=0)

from fedi.models import FediActivity, FediFollower, FediDelivery


def test_deliver_logs_success(monkeypatch):
    call_command("flush", verbosity=0, interactive=False)
    calls = []
    monkeypatch.setattr(
        "fedi.management.commands.deliver_fedi.log_evt",
        lambda *a, **k: calls.append((a, k)),
    )

    class DummyResp:
        status_code = 202
        text = ""

    monkeypatch.setattr(
        "fedi.management.commands.deliver_fedi.post_activity",
        lambda *a, **k: DummyResp(),
    )

    User = get_user_model()
    user = User.objects.create_user(username="alice", password="pwd")
    actor = user.fediactor
    follower = FediFollower.objects.create(
        actor=actor,
        remote_actor_id="https://remote.example/users/bob",
        inbox="https://remote.example/inbox",
    )
    activity = FediActivity.objects.create(
        actor=actor,
        ap_id="https://example.com/activities/1",
        type="Create",
        payload={},
    )
    FediDelivery.objects.create(activity=activity, follower=follower)

    call_command("deliver_fedi")

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == "delivery.sent"
    assert kwargs == {
        "follower_id": follower.id,
        "status": 202,
        "retry_count": 0,
        "error": "",
    }


def test_deliver_logs_failure(monkeypatch):
    call_command("flush", verbosity=0, interactive=False)
    calls = []
    monkeypatch.setattr(
        "fedi.management.commands.deliver_fedi.log_evt",
        lambda *a, **k: calls.append((a, k)),
    )

    class DummyResp:
        status_code = 500
        text = "boom"

    monkeypatch.setattr(
        "fedi.management.commands.deliver_fedi.post_activity",
        lambda *a, **k: DummyResp(),
    )

    User = get_user_model()
    user = User.objects.create_user(username="bob", password="pwd")
    actor = user.fediactor
    follower = FediFollower.objects.create(
        actor=actor,
        remote_actor_id="https://remote.example/users/alice",
        inbox="https://remote.example/inbox",
    )
    activity = FediActivity.objects.create(
        actor=actor,
        ap_id="https://example.com/activities/2",
        type="Create",
        payload={},
    )
    FediDelivery.objects.create(activity=activity, follower=follower)

    call_command("deliver_fedi")

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == "delivery.failed"
    assert kwargs == {
        "follower_id": follower.id,
        "status": 500,
        "retry_count": 1,
        "error": "boom",
    }

