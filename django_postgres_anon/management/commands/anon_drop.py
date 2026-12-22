from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection, transaction

from django_postgres_anon.models import MaskedRole, MaskingPreset, MaskingRule
from django_postgres_anon.utils import (
    _table_ref,
    check_table_exists,
    create_operation_log,
    generate_remove_anonymization_sql,
    label_targets,
)

# Masked columns as (quoted table reference, table name, column). The column and the list of tables are optional
# filters. The extension's own labels are left out: they are on schemas, on functions and, before release 3.4,
# on columns of pg_catalog. Those keep masked roles from reading real values in pg_stats
LABELED_COLUMNS_SQL = """
    SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname), n.nspname || '.' || c.relname, a.attname
    FROM pg_seclabel l
    JOIN pg_class c ON c.oid = l.objoid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_attribute a ON a.attrelid = l.objoid AND a.attnum = l.objsubid
    WHERE l.provider = 'anon' AND l.classoid = 'pg_class'::regclass AND l.objsubid > 0
      AND n.nspname <> 'pg_catalog'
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
            "--remove-data", action="store_true", help="Remove rules, plus presets and role records if no --table"
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Show what would be removed without actually removing"
        )
        parser.add_argument(
            "--confirm", action="store_true", help="Confirm a database-wide run, --remove-data or --remove-extension"
        )

    def handle(self, *args, **options):
        table, column, dry_run = options["table"], options["column"], options["dry_run"]
        # As from a variable that a script did not set. Without a name, the command unmasks every table or column
        if "" in (table, column):
            raise CommandError("--table and --column need a name")
        if column and not table:
            raise CommandError("--column requires --table to be specified")

        # Database-wide removal, data removal and dropping the extension need explicit confirmation
        dangerous = options["remove_extension"] or options["remove_data"] or not table
        if dangerous and not (options["confirm"] or dry_run):
            raise CommandError("This action requires confirmation. Use --confirm to proceed.")

        self.stdout.write("🗑️ Starting anonymization removal...")

        labels, rules, presets, roles, errors = [], [], [], [], []
        details = {
            "table_filter": table,
            "column_filter": column,
            "remove_extension": options["remove_extension"],
            "remove_data": options["remove_data"],
        }
        try:
            # One transaction: if the extension cannot be dropped, the labels and rules removed before it
            # come back, instead of leaving every column unmasked behind an error
            with transaction.atomic():
                # A rule can outlive its table, and --remove-data still removes it
                if table and not (MaskingRule.objects.filter(table_name=table).exists() or check_table_exists(table)):
                    raise CommandError(f"no table and no rule has the name {table!r}")
                masked = [rule for rule in MaskingRule.objects.exclude(applied_at=None) if rule.is_masked()]
                labels, errors = self._remove_labels(table, column, dry_run)
                # applied_at would otherwise keep reporting the rules this run unmasked as applied
                unmasked = [rule.pk for rule in masked if not rule.is_masked()]
                MaskingRule.objects.filter(pk__in=unmasked).update(applied_at=None)

                if options["remove_data"]:
                    rules, presets, roles = self._remove_data(table, column, dry_run)

                if options["remove_extension"]:
                    self._remove_extension(dry_run)

                if not dry_run:
                    create_operation_log(
                        operation="drop",
                        details={
                            **details,
                            "labels_removed": len(labels),
                            "rules_removed": len(rules),
                            "presets_removed": len(presets),
                            "roles_removed": len(roles),
                            "errors": len(errors),
                        },
                        success=not errors,
                    )

        except Exception as e:
            if not dry_run:
                create_operation_log(operation="drop", success=False, error_message=str(e), details=details)
            raise CommandError(f"Failed to remove anonymization, nothing was changed: {e}")

        if errors:
            # Exit non-zero so scripts notice columns that are still masked
            raise CommandError(f"{len(errors)} labels could not be removed")
        if dry_run:
            # A dry run removes nothing, so the lists above are empty even when there is work to do
            self.stdout.write("Dry run: nothing was changed")
        elif not any([labels, rules, presets, roles, options["remove_extension"]]):
            self.stdout.write(self.style.WARNING("Nothing to remove"))
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"🧹 Removed {len(labels)} labels, {len(rules)} rules, {len(presets)} presets, {len(roles)} roles"
                )
            )

    def _remove_labels(self, table, column, dry_run):
        """Remove the masks of the table, or of every table. Returns the unmasked columns and the errors"""
        removed, errors = [], []
        with connection.cursor() as cursor:

            def labeled(tables=None, column=None):
                cursor.execute(LABELED_COLUMNS_SQL, [column, column, tables, tables])
                return cursor.fetchall()

            if table:
                # A column named on the command line is tried even without a label, so a typo fails
                own = [(_table_ref(table), table, column)] if column else labeled([_table_ref(table)])
                labels = []
                for table_ref, table_name, column_name in own:
                    # Plus the tables below it that applying or disabling a rule on this table labels
                    _table, *children = label_targets(cursor, table, column_name)
                    labels += [(table_ref, table_name, column_name), *labeled(children, column_name)]
            else:
                labels = labeled()

            for table_ref, table_name, column_name in labels:
                name = f"{table_name}.{column_name}"
                if dry_run:
                    self.stdout.write(f"Would remove: {name}")
                    continue
                try:
                    # Savepoint: one failed removal must not abort the caller's transaction
                    with transaction.atomic():
                        cursor.execute(generate_remove_anonymization_sql(table_name, column_name, table_ref))
                except DatabaseError as e:
                    errors.append(name)
                    self.stdout.write(self.style.ERROR(f"❌ Failed to remove label {name}: {e}"))
                else:
                    removed.append(name)
                    self.stdout.write(f"✅ Removed label: {name}")

        return removed, errors

    def _remove_data(self, table, column, dry_run):
        """Remove the rules, and without a table also the presets and roles, which belong to none"""
        rules = MaskingRule.objects.all()
        if table:
            rules = rules.filter(table_name=table)
        if column:
            rules = rules.filter(column_name=column)
        removed_rules = self._remove_records("masking rules", rules, dry_run)
        if table:
            return removed_rules, [], []
        # Every rule is gone, so every preset is empty
        presets = self._remove_records("presets", MaskingPreset.objects.all(), dry_run)
        return removed_rules, presets, self._remove_records("masked roles", MaskedRole.objects.all(), dry_run)

    def _remove_records(self, kind, records, dry_run):
        """Delete the records and return their names, or list them in a dry run"""
        names = [str(record) for record in records]
        if dry_run:
            self.stdout.write(f"Would remove {len(names)} {kind}")
            for name in names:
                self.stdout.write(f"  - {name}")
            return []
        records.delete()
        self.stdout.write(f"🗑️ Removed {len(names)} {kind} from Django")
        return names

    def _remove_extension(self, dry_run):
        if dry_run:
            self.stdout.write(
                "Would remove PostgreSQL Anonymizer extension (this fails while views or other objects depend on it)"
            )
            return
        # No CASCADE: it would silently drop views and other objects built on anon functions
        with connection.cursor() as cursor:
            cursor.execute("DROP EXTENSION IF EXISTS anon")
        self.stdout.write(self.style.ERROR("⚠️ Removed PostgreSQL Anonymizer extension"))
