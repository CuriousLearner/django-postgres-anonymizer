from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from django_postgres_anon.models import MaskedRole
from django_postgres_anon.utils import create_masked_role


class Command(BaseCommand):
    help = "Create a masked role, or repair the permissions of one"

    def add_arguments(self, parser):
        parser.add_argument("--role", type=str, help="Role to create or repair")
        parser.add_argument("--all", action="store_true", help="Fix permissions for all known roles")

    def handle(self, *args, **options):
        if not (options["role"] or options["all"]):
            raise CommandError("Please specify --role <name> or --all")
        roles = [options["role"]] if options["role"] else MaskedRole.objects.values_list("role_name", flat=True)
        if not roles:
            raise CommandError("No masked role is recorded in Django. Name the role with --role <name>")

        with connection.cursor() as cursor:
            cursor.execute("SELECT rolname FROM pg_roles")
            existing = {row[0] for row in cursor.fetchall()}

        failed = []
        for role in roles:
            if create_masked_role(role):
                self.stdout.write(f"{'Fixed permissions for' if role in existing else 'Created the role'} {role}")
            else:
                failed.append(role)
        if failed:
            raise CommandError(f"Failed to fix permissions for {len(failed)}/{len(roles)} roles: {', '.join(failed)}")
        self.stdout.write(self.style.SUCCESS(f"Set up {len(roles)}/{len(roles)} roles"))
