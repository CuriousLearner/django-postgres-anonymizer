from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.models import Count

from django_postgres_anon.models import MaskingLog, MaskingRule
from django_postgres_anon.utils import anon_version_error, installed_anon_version


class Command(BaseCommand):
    help = "Show anonymizer status and configuration"

    def handle(self, *args, **options):
        self.stdout.write(self.style.SUCCESS("=== PostgreSQL Anonymizer Status ===\n"))

        # Check extension
        try:
            with connection.cursor() as cursor:
                extversion = installed_anon_version()
                if extversion is None:
                    self.stdout.write("Extension: ❌ Not installed")
                    return

                self.stdout.write(f"Extension: ✅ Installed (v{extversion})")
                version_error = anon_version_error(extversion)
                if version_error:
                    self.stdout.write(self.style.ERROR(f"  ❌ {version_error}"))

                # Empty while the anon library is not loaded, and then nothing is masked
                cursor.execute("SELECT name, setting FROM pg_settings WHERE name LIKE 'anon.%'")
                settings = dict(cursor.fetchall())
                masking = settings.get("anon.transparent_dynamic_masking") == "on"
                self.stdout.write(f"Dynamic masking: {'✅ On' if masking else '❌ Off. Run anon_init'}")
                self.stdout.write(f"Privacy by default: {settings.get('anon.privacy_by_default', 'unknown')}")

                # Count masked columns; the extension also labels schemas, functions and columns of pg_catalog
                cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM pg_seclabel l JOIN pg_class c ON c.oid = l.objoid
                    WHERE l.provider = 'anon' AND l.classoid = 'pg_class'::regclass AND l.objsubid > 0
                      AND l.label LIKE 'MASKED%' AND c.relnamespace <> 'pg_catalog'::regnamespace
                """
                )
                labels_count = cursor.fetchone()[0]
                self.stdout.write(f"Masked columns: {labels_count}")

                # From the server, not MaskedRole: a role set up in SQL has no record there. Roles belong
                # to the whole server, so the names show which ones are this application's
                cursor.execute(
                    """
                    SELECT r.rolname
                    FROM pg_shseclabel l JOIN pg_roles r ON r.oid = l.objoid
                    WHERE l.provider = 'anon' AND l.classoid = 'pg_authid'::regclass AND l.label = 'MASKED'
                    ORDER BY r.rolname
                """
                )
                masked_roles = [row[0] for row in cursor.fetchall()]

        except Exception as e:
            raise CommandError(f"Database error: {e}")

        # Show model statistics
        self.stdout.write("\n=== Rules & Configuration ===")
        total_rules = MaskingRule.objects.count()
        enabled_rules = MaskingRule.objects.filter(enabled=True).count()
        self.stdout.write(f"Total rules: {total_rules}")
        self.stdout.write(f"Enabled rules: {enabled_rules}")

        names = f" ({', '.join(masked_roles)})" if masked_roles else ""
        self.stdout.write(f"Masked roles: {len(masked_roles)}{names}")

        # Show recent activity
        self.stdout.write("\n=== Recent Activity ===")
        recent_logs = MaskingLog.objects.order_by("-timestamp")[:5]
        if recent_logs:
            for log in recent_logs:
                status = "✅" if log.success else "❌"
                self.stdout.write(f"{status} {log.get_operation_display()} - {log.timestamp}")
        else:
            self.stdout.write("No recent activity")

        # Show tables with rules
        self.stdout.write("\n=== Tables with Rules ===")
        tables = MaskingRule.objects.filter(enabled=True).values("table_name").annotate(rule_count=Count("id"))
        for table in tables.order_by("table_name"):
            table_name = table["table_name"]
            self.stdout.write(f"  {table_name}: {table['rule_count']} rules")

            # Show detailed rules in verbose mode
            if options["verbosity"] >= 2:
                rules = MaskingRule.objects.filter(table_name=table_name, enabled=True)
                for rule in rules:
                    self.stdout.write(f"    {rule.table_name}.{rule.column_name}: {rule.function_expr}")
