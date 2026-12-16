import os
import subprocess  # nosec B404

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.exceptions import AnonymizationError
from django_postgres_anon.models import MaskingRule
from django_postgres_anon.utils import (
    apply_rules,
    create_operation_log,
    restore_role,
    switch_to_role,
    validate_anon_extension,
)


class Command(BaseCommand):
    help = "Create anonymized database dump using PostgreSQL Anonymizer extension"

    def add_arguments(self, parser):
        parser.add_argument("output_file", type=str, help="Output file path")
        parser.add_argument("--tables", type=str, nargs="+", help="Specific tables to dump")
        parser.add_argument("--exclude-tables", type=str, nargs="+", help="Tables to exclude from dump")
        parser.add_argument(
            "--format",
            type=str,
            default="plain",
            help="Output format for pg_dump (only 'plain' supported for anonymized dumps)",
        )
        parser.add_argument(
            "--masked-role",
            type=str,
            help="Database role to use for anonymized dump (defaults to the DEFAULT_MASKED_ROLE setting)",
        )

    def handle(self, *args, **options):
        # Validate that PostgreSQL Anonymizer extension is available
        if not validate_anon_extension():
            raise CommandError(
                "PostgreSQL Anonymizer extension is not available. "
                "Install the extension and run 'python manage.py anon_init' first."
            )

        # Validate format - anonymized dumps only work with plain format
        if options["format"] and options["format"] != "plain":
            raise CommandError(
                "Anonymized dumps only support 'plain' format due to PostgreSQL Anonymizer limitations. "
                "Use --format=plain or omit the --format option."
            )

        masked_role = options.get("masked_role") or get_anon_setting("DEFAULT_MASKED_ROLE")

        # Refuse to dump unless dynamic masking is on and the role is set up for it (created if needed)
        try:
            restore_role(switch_to_role(masked_role))
        except AnonymizationError as e:
            raise CommandError(str(e))

        # Apply masking rules to ensure anonymization works during dump
        self._apply_masking_rules()

        db_settings = connection.settings_dict
        cmd = [
            "pg_dump",
            f"--host={db_settings.get('HOST') or 'localhost'}",
            f"--port={db_settings.get('PORT') or 5432}",
            f"--dbname={db_settings['NAME']}",
            # Connect as the configured user; pg_dump then runs SET ROLE, so it reads masked data
            f"--role={masked_role}",
            "--no-password",
            "--no-security-labels",  # Required for anonymized dumps
            "--file",
            options["output_file"],
        ]
        if db_settings.get("USER"):
            cmd.append(f"--username={db_settings['USER']}")

        # Try to exclude anon extension if pg_dump supports it
        try:
            # Test if --exclude-extension option is available
            test_cmd = ["pg_dump", "--help"]
            result = subprocess.run(test_cmd, capture_output=True, text=True, check=False)  # nosec B603
            if "--exclude-extension" in result.stdout:
                cmd.append("--exclude-extension=anon")
        except Exception:  # nosec B110
            # If we can't test, just skip the exclude option
            pass

        if options["tables"]:
            for table in options["tables"]:
                cmd.extend(["--table", table])

        if options["exclude_tables"]:
            for table in options["exclude_tables"]:
                cmd.extend(["--exclude-table", table])

        # Set password via environment
        env = os.environ.copy()
        if db_settings.get("PASSWORD"):
            env["PGPASSWORD"] = db_settings["PASSWORD"]

        details = {
            "output_file": options["output_file"],
            "masked_role": masked_role,
            "tables": options.get("tables"),
            "excluded_tables": options.get("exclude_tables"),
            "anonymized": True,
        }
        self.stdout.write(f"Creating anonymized dump using masked role '{masked_role}'...")
        self.stdout.write(f"Output file: {options['output_file']}")

        try:
            result = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)  # nosec B603
            error = result.stderr if result.returncode else None
        except OSError as e:  # e.g. pg_dump is not installed
            error = str(e)

        if error is not None:
            create_operation_log(operation="dump", success=False, error_message=error, details=details)
            raise CommandError(f"Failed to create anonymized dump: pg_dump failed: {error}")

        create_operation_log(operation="dump", details=details)
        self.stdout.write(self.style.SUCCESS(f"✅ Anonymized dump created: {options['output_file']}"))
        self.stdout.write("⚠️  This dump contains anonymized data - do not use for production restore!")

    def _apply_masking_rules(self):
        """Apply all enabled masking rules to the database for anonymized dumps"""
        enabled_rules = MaskingRule.objects.filter(enabled=True)

        if not enabled_rules.exists():
            self.stdout.write(self.style.WARNING("⚠️  No enabled masking rules found. Dump will contain original data."))
            return

        self.stdout.write(f"Applying {enabled_rules.count()} masking rules for anonymized dump...")
        _applied, errors = apply_rules(enabled_rules)
        if errors:
            for error in errors:
                self.stdout.write(self.style.ERROR(f"  ❌ {error}"))
            raise CommandError("Failed to apply masking rules required for anonymized dump")

        self.stdout.write(self.style.SUCCESS("✅ All masking rules applied successfully"))
