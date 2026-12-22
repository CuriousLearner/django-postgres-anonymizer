from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, DataError, InternalError, connection, transaction

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.context_managers import anonymized_data
from django_postgres_anon.exceptions import AnonymizationError
from django_postgres_anon.models import MaskingRule
from django_postgres_anon.utils import (
    _table_ref,
    check_table_exists,
    column_labels,
    create_operation_log,
    get_table_columns,
    uninitialized_mask_messages,
    unmasked_views,
    validate_anon_extension,
    validate_function_syntax,
)


class Command(BaseCommand):
    help = "Validate anonymization rules and database setup"

    def add_arguments(self, parser):
        parser.add_argument("--table", type=str, help="Validate rules only for specific table")
        parser.add_argument("--fix", action="store_true", help="Attempt to fix validation issues automatically")
        parser.add_argument("--strict", action="store_true", help="Fail on any validation warnings")

    def handle(self, *args, **options):
        self.stdout.write("🔍 Starting validation...")

        validation_errors = []
        validation_warnings = []
        fixes_applied = []

        try:
            # 1. Check if anon extension is available
            self.stdout.write("Checking PostgreSQL Anonymizer extension...")
            extension_installed = validate_anon_extension()
            if not extension_installed:
                validation_errors.append("PostgreSQL Anonymizer extension is not installed or initialized")
                self.stdout.write(self.style.ERROR("❌ Extension not found"))
            else:
                self.stdout.write(self.style.SUCCESS("✅ Extension available"))

            # 2. Get rules to validate
            rules = MaskingRule.objects.all()
            if options["table"]:
                rules = rules.filter(table_name=options["table"])

            if not rules.exists():
                message = f"No rules found{' for table ' + options['table'] if options['table'] else ''}"
                validation_warnings.append(message)
                self.stdout.write(self.style.WARNING(f"⚠️ {message}"))

            self.stdout.write(f"Validating {rules.count()} rules...")

            # 3. Validate each rule
            for rule in rules:
                rule_errors = self._validate_rule(rule, options, fixes_applied)
                validation_errors.extend(rule_errors)

            if extension_installed:
                validation_errors.extend(self._masked_read_errors(rules))
                validation_errors.extend(uninitialized_mask_messages(rules.filter(enabled=True)))
                # The views belong to no rule's table, so --table leaves them out
                if not options["table"]:
                    validation_warnings.extend(
                        f"The view {view} can show the masked column {column} unmasked: the extension does not mask "
                        "a table through a view. Add a rule for each column of the view that shows masked data. If "
                        "this stays, label the view's other columns NOT MASKED"
                        for view, column in unmasked_views()
                    )

            # 4. Summary
            self._print_summary(validation_errors, validation_warnings, fixes_applied)

            # Log the validation
            failure = None
            if validation_errors:
                failure = "Validation failed with errors"
            elif options["strict"] and validation_warnings:
                failure = "Validation failed in strict mode due to warnings"
            create_operation_log(
                operation="validate",
                details={
                    "table_filter": options.get("table"),
                    "rules_checked": rules.count(),
                    "errors": len(validation_errors),
                    "warnings": len(validation_warnings),
                    "fixes_applied": len(fixes_applied),
                    "strict_mode": options["strict"],
                },
                success=failure is None,
                error_message=failure or "",
            )

        except Exception as e:
            create_operation_log(operation="validate", success=False, error_message=str(e))
            raise CommandError(f"Validation failed: {e}")

        # Raised after logging, so a failed run keeps its details in the log
        if failure:
            raise CommandError(failure)

    def _validate_rule(self, rule, options, fixes_applied):
        """Validate a single masking rule"""
        errors = []

        self.stdout.write(f"  Validating {rule}...")

        # Check if table exists
        if not check_table_exists(rule.table_name):
            error = f"Table '{rule.table_name}' does not exist"
            errors.append(error)
            self.stdout.write(f"    ❌ {error}")

            if options["fix"]:
                rule.enabled = False
                rule.save()
                fixes_applied.append(f"Disabled rule for non-existent table {rule.table_name}")
                self.stdout.write("    🔧 Disabled rule for non-existent table")
        else:
            # Check if column exists
            columns = get_table_columns(rule.table_name)
            column_names = [col["column_name"] for col in columns]

            if rule.column_name not in column_names:
                error = f"Column '{rule.column_name}' does not exist in table '{rule.table_name}'"
                errors.append(error)
                self.stdout.write(f"    ❌ {error}")

                if options["fix"]:
                    rule.enabled = False
                    rule.save()
                    fixes_applied.append(f"Disabled rule for non-existent column {rule.table_name}.{rule.column_name}")
                    self.stdout.write("    🔧 Disabled rule for non-existent column")
            else:
                self.stdout.write("    ✅ Table and column exist")
                if rule.applied_at and not rule.is_masked():
                    error = (
                        f"{rule} is marked as applied but is not masked with its function. Run anon_apply. "
                        "If this stays, another rule or a label set by hand masks the column"
                    )
                    errors.append(error)
                    self.stdout.write(f"    ❌ {error}")

        # Validate function syntax if enabled
        if get_anon_setting("VALIDATE_FUNCTIONS"):
            if not validate_function_syntax(rule.function_expr):
                error = f"Invalid function syntax: '{rule.function_expr}'"
                errors.append(error)
                self.stdout.write(f"    ❌ {error}")
            else:
                self.stdout.write("    ✅ Function syntax valid")
        else:
            self.stdout.write("    ⚠️  Function validation disabled (VALIDATE_FUNCTIONS=False)")

        self.stdout.write(f"    ✅ Function renders correctly: {rule.get_rendered_function()}")

        return errors

    def _masked_read_errors(self, rules):
        """Read a row of each table as the masked role and return what stops it.

        The extension accepts a rule whose function does not exist or does not fit the column, and then
        every masked read of the table fails.
        """
        # A disabled rule's mask is still there when the user who disabled the rule may not remove it
        names = {r.table_name for r in rules if r.enabled or any(column_labels(r.table_name, r.column_name))}
        # Looked up before the switch, because the masked role can fail to find a table that is there
        tables = [name for name in sorted(names) if check_table_exists(name)]
        errors = []
        try:
            with anonymized_data():
                for table in tables:
                    try:
                        with transaction.atomic(), connection.cursor() as cursor:
                            cursor.execute(f"SELECT * FROM {_table_ref(table)} LIMIT 1")  # noqa: S608  # nosec B608
                            # Releases the lock on the table. Kept while waiting for the next table, it can block
                            # the application or deadlock with a migration
                            transaction.set_rollback(True)
                    except (DataError, InternalError) as e:
                        # These messages can quote a real value, so only the name of the error is shown
                        errors.append(
                            f"Masked users cannot read {table}: {type(e.__cause__).__name__} in a rule's function, "
                            "a row-level security policy or the view's query"
                        )
                    except DatabaseError as e:
                        errors.append(f"Masked users cannot read {table}: {e}")
                transaction.set_rollback(True)  # anonymized_data() may have created the role
        except (AnonymizationError, DatabaseError) as e:
            errors.append(str(e))
        return errors

    def _print_summary(self, errors, warnings, fixes_applied):
        """Print validation summary"""
        self.stdout.write("\n" + "=" * 50)
        self.stdout.write("VALIDATION SUMMARY")
        self.stdout.write("=" * 50)

        if not errors and not warnings:
            self.stdout.write(self.style.SUCCESS("🎉 All validations passed!"))
        else:
            if errors:
                self.stdout.write(self.style.ERROR(f"❌ {len(errors)} ERRORS:"))
                for error in errors:
                    self.stdout.write(f"  • {error}")

            if warnings:
                self.stdout.write(self.style.WARNING(f"⚠️ {len(warnings)} WARNINGS:"))
                for warning in warnings:
                    self.stdout.write(f"  • {warning}")

        if fixes_applied:
            self.stdout.write(self.style.SUCCESS(f"\n🔧 {len(fixes_applied)} FIXES APPLIED:"))
            for fix in fixes_applied:
                self.stdout.write(f"  • {fix}")
