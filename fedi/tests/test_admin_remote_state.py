from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from fedi.models import FediRemoteState


@pytest.mark.django_db
def test_admin_remote_state_changelist(client):
    User = get_user_model()
    user = User.objects.create_superuser(username="admin", email="a@example.com", password="pw")
    client.force_login(user)
    FediRemoteState.objects.create(
        ap_id="https://ex.com/a", kind=FediRemoteState.ACTOR, host="ex.com"
    )
    url = reverse("admin:fedi_fediremotestate_changelist")
    resp = client.get(url)
    assert resp.status_code == 200
    assert "Rafraîchir maintenant" in resp.content.decode()


@pytest.mark.django_db
def test_admin_refresh_action(client):
    User = get_user_model()
    user = User.objects.create_superuser(username="admin", email="a@example.com", password="pw")
    client.force_login(user)
    state = FediRemoteState.objects.create(
        ap_id="https://ex.com/a", kind=FediRemoteState.ACTOR, host="ex.com"
    )
    url = reverse("admin:fedi_fediremotestate_changelist")
    with patch("fedi.services.refresher.refresh_actor") as ra:
        client.post(url, {"action": "refresh_now", "_selected_action": [state.pk]}, follow=True)
        ra.assert_called_once_with(state.ap_id)
