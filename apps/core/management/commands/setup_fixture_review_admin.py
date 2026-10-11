import secrets

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from apps.core.alerts import safe_reason
from apps.core.services import application_lock
from apps.ingestion.models import ProviderSyncState


class Command(BaseCommand):
    help = "Create the restricted review admin and email one password-setup link. Never prints or emails a password."

    def add_arguments(self, parser):
        parser.add_argument("--username", default="merit-admin")

    def handle(self, *args, **options):
        if not settings.MERIT_PRODUCTION_ALERTS:
            raise CommandError("Production email is disabled; no account was created.")
        with application_lock("fixture_review_admin_setup") as acquired:
            if not acquired:
                raise CommandError("Another account setup is in progress.")
            username = options["username"]
            receipt, _ = ProviderSyncState.objects.get_or_create(provider="merit_alerts", sync_key=f"review-admin-setup:{username}")
            if receipt.last_success_at:
                self.stdout.write("Password-setup email already accepted; no account or password changes.")
                return
            permission = Permission.objects.get(content_type__app_label="ingestion", codename="change_fixtureidentityreview")
            users = get_user_model().objects
            user = users.filter(username=username).first()
            if user is None:
                user = users.create_user(username=username, email=settings.MERIT_ALERT_EMAIL,
                    password=secrets.token_urlsafe(48), is_active=True, is_staff=True, is_superuser=False)
            elif (not user.is_active or not user.is_staff or user.is_superuser or user.email != settings.MERIT_ALERT_EMAIL
                    or user.groups.exists() or user.user_permissions.exclude(pk=permission.pk).exists()):
                raise CommandError("Existing account does not match the restricted setup; access and password were not changed.")
            user.user_permissions.add(permission)
            url = settings.MERIT_PUBLIC_ORIGIN.rstrip("/") + reverse("admin_password_setup_confirm", kwargs={
                "uidb64": urlsafe_base64_encode(force_bytes(user.pk)),
                "token": default_token_generator.make_token(user),
            })
            login_url = settings.MERIT_PUBLIC_ORIGIN.rstrip("/") + reverse("admin:login")
            body = (
                f"Merit admin password setup\n\nUsername: {username}\n\n"
                f"Set your own password here:\n{url}\n\n"
                f"This link expires after {settings.PASSWORD_RESET_TIMEOUT // 3600} hours and becomes invalid once you set your password. "
                "Do not forward it. No password is printed or emailed.\n\n"
                "This staff account can only review fixture identity decisions; it is not a superuser.\n"
                f"After setup, sign in at {login_url}\n\n"
                "Approval emails: Yes rejects the whole match; No imports identifiable players only. "
                "Each decision requires login and confirmation; published snapshots remain unchanged."
            )
            receipt.last_attempt_at = timezone.now()
            try:
                if send_mail("[Merit] Set your review-admin password", body, settings.DEFAULT_FROM_EMAIL, [settings.MERIT_ALERT_EMAIL]) != 1:
                    raise RuntimeError("Mail transport did not accept the password-setup email")
            except Exception as exc:
                receipt.last_error = safe_reason(exc)
                receipt.save()
                raise CommandError("Password-setup email failed; retry the command. No password or token is logged.") from exc
            receipt.last_success_at = timezone.now()
            receipt.last_error = ""
            receipt.metadata = {"username": username, "delivery": "accepted_by_mail_transport"}
            receipt.save()
            self.stdout.write(f"Restricted account {username}: password-setup email accepted by mail transport.")
