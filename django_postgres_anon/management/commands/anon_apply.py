from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from django_postgres_anon.models import MaskingRule
from django_postgres_anon.utils import (
    apply_rules,
    create_operation_log,
    generate_anonymization_sql,
    installed_anon_version,
    label_targets,
    uninitialized_mask_messages,
)


class Command(BaseCommand):
    help = "Apply masking rules to the database"

    def add_arguments(self, parser):
        parser.add_argument("--table", type=str, help="Apply rules only for specific table")
        parser.add_argument(
            "--dry-run", action="store_true", help="Show what would be applied without actually applying"
        )

    def handle(self, *_args, **options):
        if installed_anon_version() is None:
            raise CommandError("PostgreSQL Anonymizer extension is not installed. Run 'python manage.py anon_init'.")

        rules = MaskingRule.objects.filter(enabled=True)

        if options["table"] is not None:
            rules = rules.filter(table_name=options["table"])

        if not rules.exists():
            if options["table"] is not None:
                raise CommandError(f"No enabled rule has the table name {options['table']!r}")
            self.stdout.write(self.style.WARNING("No enabled rules found"))
            return

        self.stdout.write(f"Found {rules.count()} rules to apply")

        if options["dry_run"]:
            with connection.cursor() as cursor:
                for rule in rules:
                    for table_ref in label_targets(cursor, rule.table_name, rule.column_name):
                        self.stdout.write(f"Would apply: {generate_anonymization_sql(rule, table_ref)}")
            self.stdout.write(self.style.SUCCESS(f"Dry run complete - {rules.count()} rules would be applied"))
            return

        applied, errors = apply_rules(rules)
        for rule in applied:
            self.stdout.write(f"✅ Applied: {rule}")
        self.stdout.write(self.style.SUCCESS(f"Applied {len(applied)} masking rules"))
        for message in uninitialized_mask_messages(applied):
            self.stdout.write(self.style.WARNING(message))
        if errors:
            self.stdout.write(self.style.ERROR(f"{len(errors)} errors occurred"))
            for error in errors:
                self.stdout.write(f"  - {error}")

        # After the errors, because the owner of a table is not always allowed to write a log entry
        create_operation_log(
            operation="apply",
            details={
                "applied_count": len(applied),
                "errors": errors,
                "table_filter": options.get("table"),
            },
            success=not errors,
        )
        if errors:
            # Exit non-zero so deploy scripts notice columns that are still unmasked
            raise CommandError(f"{len(errors)} masking rules failed to apply")
