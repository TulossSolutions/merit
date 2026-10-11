import re
from io import StringIO
from urllib.parse import urlsplit
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, override_settings
from django.utils.http import urlsafe_base64_decode
from freezegun import freeze_time

from apps.ingestion.models import ProviderSyncState

pytestmark = pytest.mark.django_db


def setup_url():
    return re.search(r"https://[^\s]+/password-setup/[^\s]+", mail.outbox[0].body).group()


@override_settings(MERIT_PRODUCTION_ALERTS=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_restricted_account_password_setup_login_and_one_use_token():
    output = StringIO()
    call_command("setup_fixture_review_admin", stdout=output)
    user = get_user_model().objects.get(username="merit-admin")
    assert user.is_staff and user.is_active and not user.is_superuser
    assert user.get_all_permissions() == {"ingestion.change_fixtureidentityreview"}
    assert mail.outbox[0].to == ["merit@tuloss.com"]
    assert "password-setup email accepted" in output.getvalue()
    assert "https://" not in output.getvalue() and user.password not in mail.outbox[0].body
    parsed = urlsplit(setup_url())
    uid, token = parsed.path.rstrip("/").split("/")[-2:]
    assert int(urlsafe_base64_decode(uid)) == user.pk
    assert default_token_generator.check_token(user, token)
    client = Client(enforce_csrf_checks=True)
    response = client.get(parsed.path, follow=True)
    assert response.status_code == 200
    confirm_path = response.request["PATH_INFO"]
    csrf = client.cookies["csrftoken"].value
    chosen = "merit-fixture-admin-test-password"
    assert client.post(confirm_path, {"new_password1": chosen, "new_password2": chosen, "csrfmiddlewaretoken": csrf}).status_code == 302
    user.refresh_from_db()
    assert user.check_password(chosen) and not default_token_generator.check_token(user, token)
    assert client.login(username="merit-admin", password=chosen)
    call_command("setup_fixture_review_admin", stdout=StringIO())
    assert len(mail.outbox) == 1
    user.refresh_from_db()
    assert user.check_password(chosen)
    assert get_user_model().objects.count() == 1


@override_settings(MERIT_PRODUCTION_ALERTS=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", PASSWORD_RESET_TIMEOUT=3600)
def test_password_setup_token_expires():
    with freeze_time("2026-10-12 08:00:00"):
        call_command("setup_fixture_review_admin")
        user = get_user_model().objects.get()
        token = urlsplit(setup_url()).path.rstrip("/").split("/")[-1]
        assert default_token_generator.check_token(user, token)
    with freeze_time("2026-10-12 09:00:01"):
        assert not default_token_generator.check_token(user, token)


@override_settings(MERIT_PRODUCTION_ALERTS=True)
def test_setup_transport_failure_can_retry_without_changing_the_password():
    with patch("apps.core.management.commands.setup_fixture_review_admin.send_mail", side_effect=RuntimeError("SMTP unavailable")):
        with pytest.raises(CommandError, match="email failed"):
            call_command("setup_fixture_review_admin")
    user = get_user_model().objects.get()
    password_hash = user.password
    assert not ProviderSyncState.objects.get(provider="merit_alerts").last_success_at
    with patch("apps.core.management.commands.setup_fixture_review_admin.send_mail", return_value=1):
        call_command("setup_fixture_review_admin")
    user.refresh_from_db()
    assert user.password == password_hash


@override_settings(MERIT_PRODUCTION_ALERTS=False)
def test_disabled_setup_does_not_create_account_or_email():
    with pytest.raises(CommandError, match="disabled"):
        call_command("setup_fixture_review_admin")
    assert not get_user_model().objects.exists() and not ProviderSyncState.objects.exists()


@override_settings(MERIT_PRODUCTION_ALERTS=True)
def test_existing_unrelated_account_is_not_activated_or_overwritten():
    user = get_user_model().objects.create_user(username="merit-admin", email="other@example.com", password="existing")
    with pytest.raises(CommandError, match="does not match"):
        call_command("setup_fixture_review_admin")
    user.refresh_from_db()
    assert not user.is_staff and user.check_password("existing") and user.email == "other@example.com"


def test_invalid_password_setup_token_is_read_only(client):
    response = client.get("/admin/password-setup/MQ/invalid/")
    assert response.status_code == 200
    assert b"invalid" in response.content
    assert not get_user_model().objects.exists()
