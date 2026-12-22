from django.core.management.base import BaseCommand, CommandError

from django_postgres_anon.models import MaskedRole
from django_postgres_anon.utils import create_masked_role


class Command(BaseCommand):
    help = "Fix permissions for existing anonymized roles"

    def add_arguments(self, parser):
        parser.add_argument("--role", type=str, help="Specific role name to fix permissions for")
        parser.add_argument("--all", action="store_true", help="Fix permissions for all known roles")

    def handle(self, *args, **options):
        if not (options["role"] or options["all"]):
            raise CommandError("Please specify --role <name> or --all")
        roles = [options["role"]] if options["role"] else MaskedRole.objects.values_list("role_name", flat=True)
        if not roles:
            raise CommandError("No masked role is recorded in Django. Name the role with --role <name>")

        failed = []
        for role in roles:
            if create_masked_role(role):
                self.stdout.write(f"Fixed permissions for: {role}")
            else:
                failed.append(role)
        if failed:
            raise CommandError(f"Failed to fix permissions for {len(failed)}/{len(roles)} roles: {', '.join(failed)}")
        self.stdout.write(self.style.SUCCESS(f"Fixed permissions for {len(roles)}/{len(roles)} roles"))
