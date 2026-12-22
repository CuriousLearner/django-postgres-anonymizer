from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection, transaction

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
    installed_anon_version,
    uninitialized_mask_messages,
    unmasked_schema_messages,
    unmasked_views,
    validate_function_syntax,
)


class Command(BaseCommand):
    help = "Validate anonymization rules and database setup"

    def add_arguments(self, parser):
        parser.add_argument("--table", type=str, help="Validate rules only for specific table")
        parser.add_argument("--fix", action="store_true", help="Attempt to fix validation issues automatically")
        parser.add_argument("--strict", action="store_true", help="Fail on any validation warnings")

    def handle(self, *args, **options):
        if options["table"] == "":
            raise CommandError("--table needs a name")
        self.stdout.write("🔍 Starting validation...")

        validation_errors = []
        validation_warnings = []
        fixes_applied = []

        try:
            # 1. Check if anon extension is available
            self.stdout.write("Checking PostgreSQL Anonymizer extension...")
            extension_installed = installed_anon_version() is not None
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
                # With --table, the name is misspelt, and nothing was checked
                (validation_errors if options["table"] else validation_warnings).append(message)
                self.stdout.write(self.style.WARNING(f"⚠️ {message}"))

            self.stdout.write(f"Validating {rules.count()} rules...")

            # 3. Validate each rule
            for rule in rules:
                # A disabled rule masks nothing, so what is wrong with it only counts as a warning
                problems = validation_errors if rule.enabled else validation_warnings
                problems.extend(self._validate_rule(rule, options["fix"], fixes_applied))

            # Not an error, because rules are validated before they are applied
            not_applied = ", ".join(str(rule) for rule in rules if rule.enabled and not rule.applied_at)
            if not_applied:
                validation_warnings.append(
                    f"Not applied, so masked users see real values or the previous mask: {not_applied}. Run anon_apply"
                )

            missing_groups = "" if options["table"] else self._missing_masked_groups()
            if missing_groups:
                validation_warnings.append(
                    f"MASKED_GROUPS has names that no group has, so they mask nobody: {missing_groups}. "
                    "Create the groups or correct the names"
                )

            if extension_installed:
                validation_errors.extend(self._masked_read_errors(rules))
                validation_errors.extend(uninitialized_mask_messages(rules.filter(enabled=True)))
                # These tables and views belong to no rule, so --table leaves them out
                if not options["table"]:
                    validation_warnings.extend(unmasked_schema_messages(get_anon_setting("DEFAULT_MASKED_ROLE")))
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

    def _validate_rule(self, rule, fix, fixes_applied):
        """Return what is wrong with a rule. ``fix`` disables an enabled rule whose table or column is gone"""
        self.stdout.write(f"  Validating {rule}...")

        problems, is_missing = [], True
        if not check_table_exists(rule.table_name):
            problems.append(f"{rule}: Table '{rule.table_name}' does not exist")
        elif rule.column_name not in [column["column_name"] for column in get_table_columns(rule.table_name)]:
            problems.append(f"{rule}: Column '{rule.column_name}' does not exist in table '{rule.table_name}'")
        else:
            is_missing = False
            if rule.applied_at and not rule.is_masked():
                problems.append(
                    f"{rule} is marked as applied but is not masked with its function. Run anon_apply. "
                    "If this stays, another rule or a label set by hand masks the column"
                )
        if get_anon_setting("VALIDATE_FUNCTIONS") and not validate_function_syntax(rule.function_expr):
            problems.append(f"{rule}: Invalid function syntax: '{rule.function_expr}'")

        if fix and is_missing and rule.enabled:
            rule.enabled = False
            rule.save()
            fixes_applied.append(f"Disabled the rule {rule}")
            self.stdout.write("    🔧 Disabled the rule")
        return problems

    def _missing_masked_groups(self):
        """The names in MASKED_GROUPS that no group has, for example because of a typo"""
        if not get_anon_setting("ENABLED"):
            return ""
        try:
            group_model = get_user_model()._meta.get_field("groups").related_model
        except FieldDoesNotExist:  # the project's user model finds the groups in its own way, such as a property
            return ""
        names = get_anon_setting("MASKED_GROUPS")
        found = set(group_model._default_manager.filter(name__in=names).values_list("name", flat=True))
        return ", ".join(repr(name) for name in names if name not in found)

    def _masked_read_errors(self, rules):
        """Read a row of each table as the masked role and return what stops it.

        The extension accepts a rule whose function does not exist or does not fit the column, and then
        every masked read of the table fails.
        """
        # The column of a disabled rule can still have a mask, for example one that the rule did not set
        names = {r.table_name for r in rules if r.enabled or any(column_labels(r.table_name, r.column_name).values())}
        # Looked up before the switch, because the masked role can fail to find a table that is there
        tables = [name for name in sorted(names) if check_table_exists(name)]
        errors = []
        try:
            with anonymized_data():
                for table in tables:
                    rows = 0
                    try:
                        with transaction.atomic(), connection.cursor() as cursor:
                            for rows in (0, 1):  # without a row, only a function's own query can quote a real value
                                cursor.execute(f"SELECT * FROM {_table_ref(table)} LIMIT {rows}")  # noqa: S608  # nosec B608
                            # Releases the lock on the table. Kept while waiting for the next table, it can block
                            # the application or deadlock with a migration
                            transaction.set_rollback(True)
                    except DatabaseError as e:
                        if rows:
                            e = (
                                f"{type(e.__cause__).__name__} in a rule's function, a row-level security policy or "
                                "the view's query. The log of the database server has the message"
                            )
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
