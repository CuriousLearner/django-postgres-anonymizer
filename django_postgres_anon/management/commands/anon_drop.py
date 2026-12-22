from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Count

from django_postgres_anon.models import MaskedRole, MaskingPreset, MaskingRule
from django_postgres_anon.utils import (
    _table_ref,
    create_operation_log,
    generate_remove_anonymization_sql,
    label_targets,
    validate_anon_extension,
)

# Masked columns as (quoted table reference, table name, column). The extension also labels its own
# schemas and functions, so only table columns count. The column and the list of tables are optional filters
LABELED_COLUMNS_SQL = """
    SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname), n.nspname || '.' || c.relname, a.attname
    FROM pg_seclabel l
    JOIN pg_class c ON c.oid = l.objoid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_attribute a ON a.attrelid = l.objoid AND a.attnum = l.objsubid
    WHERE l.provider = 'anon' AND l.classoid = 'pg_class'::regclass AND l.objsubid > 0
      AND (%s::text IS NULL OR a.attname = %s)
      AND (%s::text[] IS NULL OR l.objoid IN (SELECT to_regclass(name)::oid FROM unnest(%s::text[]) AS name))
"""


class Command(BaseCommand):
    help = "Remove anonymization from database (remove masking labels, rules, and optionally extension)"

    def add_arguments(self, parser):
        parser.add_argument("--table", type=str, help="Remove anonymization only for specific table")
        parser.add_argument(
            "--column", type=str, help="Remove anonymization only for specific column (requires --table)"
        )
        parser.add_argument(
            "--remove-extension", action="store_true", help="Also remove the anon extension (DANGEROUS)"
        )
        parser.add_argument(
            "--remove-data", action="store_true", help="Remove rules, plus empty presets and role records if no --table"
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Show what would be removed without actually removing"
        )
        parser.add_argument(
            "--confirm", action="store_true", help="Confirm a database-wide run, --remove-data or --remove-extension"
        )

    def handle(self, *args, **options):
        if options["column"] and not options["table"]:
            raise CommandError("--column requires --table to be specified")

        # Database-wide removal, data removal and dropping the extension need explicit confirmation
        dangerous = options["remove_extension"] or options["remove_data"] or not options["table"]
        if dangerous and not (options["confirm"] or options["dry_run"]):
            raise CommandError("This action requires confirmation. Use --confirm to proceed.")

        self.stdout.write("🗑️ Starting anonymization removal...")

        removed_labels = []
        removed_rules = []
        removed_presets = []
        removed_roles = []
        errors = []

        try:
            # One transaction: if the extension cannot be dropped, the labels and rules removed before it
            # come back, instead of leaving every column unmasked behind an error
            with transaction.atomic():
                # 1. Check if anon extension exists
                if not validate_anon_extension():
                    self.stdout.write(self.style.WARNING("⚠️ PostgreSQL Anonymizer extension not found"))
                else:
                    # 2. Remove security labels from database
                    masked = [rule for rule in MaskingRule.objects.exclude(applied_at=None) if rule.is_masked()]
                    removed_labels = self._remove_security_labels(options, errors)
                    # applied_at would otherwise keep reporting the rules this run unmasked as applied
                    unmasked = [rule.pk for rule in masked if not rule.is_masked()]
                    MaskingRule.objects.filter(pk__in=unmasked).update(applied_at=None)

                # 3. Remove Django model data if requested
                if options["remove_data"]:
                    removed_rules = self._remove_masking_rules(options)
                    removed_presets = self._remove_masking_presets(options)
                    removed_roles = self._remove_masked_roles(options)

                # 4. Remove extension if requested (DANGEROUS)
                if options["remove_extension"]:
                    self._remove_extension(options)

                # 5. Summary
                self._print_summary(removed_labels, removed_rules, removed_presets, removed_roles, errors, options)

                if not options["dry_run"]:
                    create_operation_log(
                        operation="drop",
                        details={
                            "table_filter": options.get("table"),
                            "column_filter": options.get("column"),
                            "labels_removed": len(removed_labels),
                            "rules_removed": len(removed_rules),
                            "presets_removed": len(removed_presets),
                            "roles_removed": len(removed_roles),
                            "errors": len(errors),
                            "remove_extension": options["remove_extension"],
                            "remove_data": options["remove_data"],
                        },
                        success=len(errors) == 0,
                    )

        except Exception as e:
            if not options["dry_run"]:
                create_operation_log(operation="drop", success=False, error_message=str(e))
            raise CommandError(f"Failed to remove anonymization, nothing was changed: {e}")

    def _remove_security_labels(self, options, errors):
        """Remove SECURITY LABEL statements from database columns"""
        removed_labels = []

        try:
            with connection.cursor() as cursor:

                def labeled(tables=None, column=None):
                    cursor.execute(LABELED_COLUMNS_SQL, [column, column, tables, tables])
                    return cursor.fetchall()

                if options["table"]:
                    table = options["table"]
                    # A column named on the command line is tried even without a label, so a typo fails
                    if options["column"]:
                        own = [(_table_ref(table), table, options["column"])]
                    else:
                        own = labeled([_table_ref(table)])
                    labels = []
                    for table_ref, table_name, column_name in own:
                        # Plus the tables below it that applying or disabling a rule on this table labels
                        _table, *children = label_targets(cursor, table, column_name)
                        labels += [(table_ref, table_name, column_name), *labeled(children, column_name)]
                else:
                    labels = labeled()

                # Remove labels
                for table_ref, table_name, column_name in labels:
                    try:
                        sql = generate_remove_anonymization_sql(table_name, column_name, table_ref)

                        if options["dry_run"]:
                            self.stdout.write(f"Would remove: {table_name}.{column_name}")
                        else:
                            # Savepoint: one failed removal must not abort the caller's transaction
                            with transaction.atomic():
                                cursor.execute(sql)
                            removed_labels.append(f"{table_name}.{column_name}")
                            self.stdout.write(f"✅ Removed label: {table_name}.{column_name}")

                    except Exception as e:
                        error_msg = f"Failed to remove label {table_name}.{column_name}: {e}"
                        errors.append(error_msg)
                        self.stdout.write(self.style.ERROR(f"❌ {error_msg}"))

        except Exception as e:
            error_msg = f"Failed to query security labels: {e}"
            errors.append(error_msg)
            self.stdout.write(self.style.ERROR(f"❌ {error_msg}"))

        return removed_labels

    def _remove_masking_rules(self, options):
        """Remove masking rules from Django models"""
        rules = MaskingRule.objects.all()

        if options["table"] and options["column"]:
            rules = rules.filter(table_name=options["table"], column_name=options["column"])
        elif options["table"]:
            rules = rules.filter(table_name=options["table"])

        if options["dry_run"]:
            self.stdout.write(f"Would remove {rules.count()} masking rules")
            for rule in rules:
                self.stdout.write(f"  - {rule}")
            return []

        removed_rules = list(rules.values_list("table_name", "column_name"))
        count = rules.count()
        rules.delete()

        self.stdout.write(f"🗑️ Removed {count} masking rules from Django")
        return removed_rules

    def _remove_masking_presets(self, options):
        """Remove masking presets that have no rules, unless the removal is limited to one table"""
        if options["table"]:
            return []

        # Find presets with no rules - use annotate to avoid distinct() issue with delete()

        empty_presets = MaskingPreset.objects.annotate(rules_count=Count("rules")).filter(rules_count=0)

        if options["dry_run"]:
            self.stdout.write(f"Would remove {empty_presets.count()} empty presets")
            for preset in empty_presets:
                self.stdout.write(f"  - {preset.name}")
            return []

        removed_presets = list(empty_presets.values_list("name", flat=True))
        count = empty_presets.count()
        empty_presets.delete()

        if count > 0:
            self.stdout.write(f"🗑️ Removed {count} empty presets from Django")

        return removed_presets

    def _remove_masked_roles(self, options):
        """Remove masked roles from Django models, unless the removal is limited to one table"""
        if options["table"]:
            return []

        roles = MaskedRole.objects.all()

        if options["dry_run"]:
            self.stdout.write(f"Would remove {roles.count()} masked roles")
            for role in roles:
                self.stdout.write(f"  - {role.role_name}")
            return []

        removed_roles = list(roles.values_list("role_name", flat=True))
        count = roles.count()
        roles.delete()

        if count > 0:
            self.stdout.write(f"🗑️ Removed {count} masked roles from Django")

        return removed_roles

    def _remove_extension(self, options):
        """Remove the anon extension (DANGEROUS)"""
        if options["dry_run"]:
            self.stdout.write(
                "Would remove PostgreSQL Anonymizer extension (this fails while views or other objects depend on it)"
            )
            return

        try:
            # No CASCADE: it would silently drop views and other objects built on anon functions.
            # Savepoint: a refused drop must not abort the caller's transaction
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("DROP EXTENSION IF EXISTS anon")
            self.stdout.write(self.style.ERROR("⚠️ Removed PostgreSQL Anonymizer extension"))

        except Exception as e:
            raise CommandError(f"Failed to remove extension: {e}")

    def _print_summary(self, removed_labels, removed_rules, removed_presets, removed_roles, errors, options):
        """Print operation summary"""
        self.stdout.write("\n" + "=" * 50)
        if options["dry_run"]:
            self.stdout.write("DRY RUN SUMMARY")
        else:
            self.stdout.write("REMOVAL SUMMARY")
        self.stdout.write("=" * 50)

        if removed_labels:
            self.stdout.write(f"🏷️ Security labels removed: {len(removed_labels)}")

        if removed_rules:
            self.stdout.write(f"📋 Masking rules removed: {len(removed_rules)}")

        if removed_presets:
            self.stdout.write(f"📦 Presets removed: {len(removed_presets)}")

        if removed_roles:
            self.stdout.write(f"👤 Masked roles removed: {len(removed_roles)}")

        if errors:
            self.stdout.write(self.style.ERROR(f"❌ Errors: {len(errors)}"))
            for error in errors:
                self.stdout.write(f"  • {error}")

        if options["dry_run"]:
            # A dry run removes nothing, so the lists above are empty even when there is work to do
            self.stdout.write("Nothing was changed")
        elif not any([removed_labels, removed_rules, removed_presets, removed_roles, options["remove_extension"]]):
            self.stdout.write(self.style.WARNING("Nothing to remove"))
        else:
            self.stdout.write(self.style.SUCCESS("\n🧹 Anonymization removal completed!"))
