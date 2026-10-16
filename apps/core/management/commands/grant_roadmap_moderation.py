from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Grant only roadmap-suggestion moderation to an existing restricted staff account."

    def add_arguments(self, parser):
        parser.add_argument("--username", default="merit-admin")

    def handle(self, *args, **options):
        user = get_user_model().objects.filter(username=options["username"]).first()
        if user is None or not user.is_active or not user.is_staff or user.is_superuser:
            raise CommandError("An existing active, non-superuser staff account is required. No access was changed.")
        permission = Permission.objects.get(content_type__app_label="core", codename="change_roadmapsuggestion")
        user.user_permissions.add(permission)
        self.stdout.write(f"{user.username}: roadmap moderation granted; other permissions and password unchanged.")
