import logging

from django.db import DatabaseError, connection, transaction

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.exceptions import AnonymizationError

logger = logging.getLogger(__name__)


def quote_ident(name: str) -> str:
    """Quote a PostgreSQL identifier, escaping embedded double quotes."""
    return '"' + name.replace('"', '""') + '"'


def validate_anon_extension():
    """Check if PostgreSQL anonymizer extension is available"""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_extension WHERE extname = %s", ["anon"])
            return cursor.fetchone() is not None
    except Exception:
        # Keep as generic Exception since this is a utility function that should never crash
        return False


def get_table_columns(table_name):
    """Get list of columns for a table, resolving its name the same way the rule SQL does"""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT column_name, data_type, is_nullable, column_default
            FROM information_schema.columns
            WHERE (table_schema, table_name) = (
                SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.oid = to_regclass(%s)
            )
            ORDER BY ordinal_position
            """,
            [_table_ref(table_name)],
        )
        return [
            {
                "column_name": row[0],
                "data_type": row[1],
                "is_nullable": row[2],
                "column_default": row[3],
            }
            for row in cursor.fetchall()
        ]


def validate_function_syntax(function_expr: str) -> bool:
    """Simple validation of anonymization function syntax"""
    if not function_expr or not function_expr.strip():
        return False

    function_expr = function_expr.strip()

    # Must start with anon. namespace (unless ALLOW_CUSTOM_FUNCTIONS is enabled)
    allow_custom = get_anon_setting("ALLOW_CUSTOM_FUNCTIONS")
    if not allow_custom and not function_expr.startswith("anon."):
        return False

    # Must have parentheses
    if "(" not in function_expr or ")" not in function_expr:
        return False

    # Security check: reject SQL injection attempts
    dangerous_patterns = [";", "--", "/*", "*/", "DROP", "DELETE", "INSERT", "UPDATE", "ALTER", "CREATE"]
    function_upper = function_expr.upper()
    for pattern in dangerous_patterns:
        if pattern in function_upper:
            return False

    # Should end with )
    if not function_expr.endswith(")"):
        return False

    return True


def check_table_exists(table_name):
    """Check if a table exists, resolving its name the same way the rule SQL does"""
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", [_table_ref(table_name)])
        return cursor.fetchone()[0]


def create_masked_role(role_name: str) -> bool:
    """Create the role if needed and set it up to see masked data.

    The role is labeled MASKED for the anon extension and granted read access to all data,
    so queries run as this role return masked values instead of failing on permissions.
    Roles that can log in, superusers and the connected user are refused, since labeling
    them or granting them read access to every table would affect real accounts. Any other
    existing role is refused unless it is already labeled MASKED: it may be a group role,
    and the label is not inherited, so its members would read every table unmasked.
    """
    from django_postgres_anon.models import MaskedRole

    role = quote_ident(role_name)
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            # Concurrent first requests would otherwise race to create the same role
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [role_name])
            cursor.execute(
                """
                SELECT rolcanlogin OR rolsuper OR rolname IN (session_user, current_user),
                       EXISTS (
                           SELECT 1 FROM pg_shseclabel l
                           WHERE l.objoid = pg_roles.oid AND l.classoid = 'pg_authid'::regclass
                             AND l.provider = 'anon' AND l.label = 'MASKED'
                       )
                FROM pg_roles WHERE rolname = %s
                """,
                [role_name],
            )
            row = cursor.fetchone()
            if row is None:
                cursor.execute(f"CREATE ROLE {role}")
            elif row[0]:
                logger.warning(
                    "Refusing to set up %s as a masked role: it can log in, is a superuser or is the connected user",
                    role_name,
                )
                return False
            elif not row[1]:
                logger.warning(
                    "Refusing to set up %s as a masked role: it already exists without the MASKED label,"
                    " and any members would inherit read access to every table",
                    role_name,
                )
                return False
            cursor.execute(f"SECURITY LABEL FOR anon ON ROLE {role} IS 'MASKED'")
            cursor.execute(f"GRANT pg_read_all_data TO {role}")
            MaskedRole.objects.update_or_create(role_name=role_name, defaults={"is_applied": True})
    except DatabaseError as e:
        logger.warning("Failed to set up masked role %s: %s", role_name, e)
        return False
    return True


def switch_to_role(role_name: str, auto_create: bool = True) -> str:
    """Switch the current transaction to a masked role and return the role to restore afterwards.

    Call it inside a transaction: the role is set with SET LOCAL, so it never outlives the
    transaction, even with connection poolers. Raises AnonymizationError rather than continuing
    as the current role, so callers never receive real data when they asked for masked data.
    """
    with connection.cursor() as cursor:
        # pg_settings only lists the setting while the anon library is loaded. current_setting()
        # would return the value saved by ALTER DATABASE even when masking is inactive.
        cursor.execute(
            """
            SELECT current_user, session_user,
                   (SELECT setting FROM pg_settings WHERE name = 'anon.transparent_dynamic_masking'),
                   EXISTS (
                       SELECT 1 FROM pg_shseclabel l JOIN pg_roles r ON r.oid = l.objoid
                       WHERE l.classoid = 'pg_authid'::regclass AND l.provider = 'anon'
                         AND l.label = 'MASKED' AND r.rolname = %s
                   )
            """,
            [role_name],
        )
        previous_role, session_user, transparent_masking, is_masked = cursor.fetchone()

    if transparent_masking != "on":
        raise AnonymizationError(
            "Dynamic masking is not active for this database. Load the anon library through "
            "shared_preload_libraries or session_preload_libraries, and run `python manage.py anon_init`."
        )
    if not is_masked and not (auto_create and create_masked_role(role_name)):
        # SET ROLE checks the session user's membership, not current_user's
        raise AnonymizationError(
            f"Role {role_name!r} is not set up for masking. As a superuser, run "
            f"`python manage.py anon_fix_permissions --role {role_name}`. If the application does not connect "
            f"as a superuser, also run `GRANT {quote_ident(role_name)} TO {quote_ident(session_user)} "
            f"WITH INHERIT FALSE` so it can switch to the role."
        )

    with connection.cursor() as cursor:
        cursor.execute(f"SET LOCAL ROLE {quote_ident(role_name)}")
    return previous_role


def restore_role(role_name: str) -> None:
    """Switch the transaction back to ``role_name``, for nested masked blocks."""
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"SET LOCAL ROLE {quote_ident(role_name)}")
    except DatabaseError:
        # The transaction is aborted; rolling it back resets the role
        logger.debug("Could not restore database role %s; the transaction rollback resets it", role_name)


def suggest_anonymization_functions(data_type: str, column_name: str) -> list[str]:
    """Suggest appropriate anonymization functions based on column type and name."""
    suggestions = []
    column_lower = column_name.lower()

    # Get column-name based suggestions
    name_suggestion = _get_suggestion_by_column_name(column_lower)
    if name_suggestion:
        suggestions.append(name_suggestion)

    # Get data-type based suggestions if no name-based suggestion found
    if not suggestions or data_type in [
        "integer",
        "bigint",
        "smallint",
        "numeric",
        "decimal",
        "real",
        "double precision",
        "date",
        "timestamp",
        "timestamptz",
    ]:
        type_suggestions = _get_suggestions_by_data_type(data_type, column_lower)
        suggestions.extend(type_suggestions)

    # Always add hash option as fallback
    suggestions.append("anon.hash({col})")

    return suggestions


def _get_suggestion_by_column_name(column_lower: str) -> str | None:
    """Get anonymization suggestion based on column name patterns."""
    # Personal information patterns
    if suggestion := _check_personal_info_patterns(column_lower):
        return suggestion

    # Contact information patterns
    if suggestion := _check_contact_patterns(column_lower):
        return suggestion

    # Location patterns
    if suggestion := _check_location_patterns(column_lower):
        return suggestion

    # Financial patterns
    if suggestion := _check_financial_patterns(column_lower):
        return suggestion

    # Business patterns
    if "company" in column_lower or "organization" in column_lower:
        return "anon.fake_company()"

    return None


def _check_personal_info_patterns(column_lower: str) -> str | None:
    """Check for personal information column patterns."""
    if "email" in column_lower:
        return "anon.fake_email()"

    # Name-related patterns
    if any(x in column_lower for x in ["first_name", "fname", "given_name"]):
        return "anon.fake_first_name()"
    if any(x in column_lower for x in ["last_name", "lname", "surname", "family_name"]):
        return "anon.fake_last_name()"
    if "name" in column_lower and "user" in column_lower:
        return "anon.dummy_username()"
    if "name" in column_lower:
        return "anon.dummy_name()"

    return None


def _check_contact_patterns(column_lower: str) -> str | None:
    """Check for contact information column patterns."""
    if any(x in column_lower for x in ["phone", "tel", "mobile", "cell"]):
        return "anon.dummy_phone_number()"
    return None


def _check_location_patterns(column_lower: str) -> str | None:
    """Check for location-related column patterns."""
    if "address" in column_lower:
        return "anon.fake_address()"
    if "city" in column_lower:
        return "anon.fake_city()"
    if "state" in column_lower:
        return "anon.dummy_state_name()"
    if any(x in column_lower for x in ["zip", "postal"]):
        return "anon.dummy_zip_code()"
    if "country" in column_lower:
        return "anon.fake_country()"
    return None


def _check_financial_patterns(column_lower: str) -> str | None:
    """Check for financial information column patterns."""
    if "ssn" in column_lower or "social_security" in column_lower:
        return "anon.random_number_with_format('###-##-####')"
    if any(x in column_lower for x in ["card", "credit", "debit"]):
        return "anon.dummy_credit_card_number()"
    if "iban" in column_lower:
        return "anon.fake_iban()"
    return None


def _get_suggestions_by_data_type(data_type: str, column_lower: str) -> list[str]:
    """Get anonymization suggestions based on data type."""
    suggestions = []

    if data_type in ["text", "varchar", "character varying"]:
        # For text fields, provide content-aware suggestions
        if any(x in column_lower for x in ["note", "comment", "description", "message"]):
            suggestions.append("anon.lorem_ipsum()")
        else:
            suggestions.append("anon.random_string(10)")
            suggestions.append("anon.partial({col}, 2, '***', 2)")

    elif data_type in ["integer", "bigint", "smallint"]:
        suggestions.append("anon.random_int_between(1, 1000)")
        suggestions.append("anon.noise({col}, 0.1)")

    elif data_type in ["numeric", "decimal", "real", "double precision"]:
        suggestions.append("anon.noise({col}, 0.05)")

    elif data_type in ["date", "timestamp", "timestamptz"]:
        suggestions.append("anon.random_date_between('2020-01-01', '2026-12-31')")

    return suggestions


def _table_ref(table_name: str) -> str:
    # table_name may be schema-qualified ("schema.table")
    return ".".join(quote_ident(part) for part in table_name.split("."))


def _column_ref(table_name: str, column_name: str) -> str:
    return f"{_table_ref(table_name)}.{quote_ident(column_name)}"


def generate_anonymization_sql(rule):
    """Generate the SECURITY LABEL statement that masks a rule's column"""
    # The expression is embedded in a string literal, so double any single quotes it contains
    expression = rule.get_rendered_function().replace("'", "''")
    return (
        f"SECURITY LABEL FOR anon ON COLUMN {_column_ref(rule.table_name, rule.column_name)} "
        f"IS 'MASKED WITH FUNCTION {expression}'"
    )


def generate_remove_anonymization_sql(table_name, column_name):
    """Generate the SECURITY LABEL statement that removes masking from a column"""
    return f"SECURITY LABEL FOR anon ON COLUMN {_column_ref(table_name, column_name)} IS NULL"


def apply_rules(rules) -> tuple[list, list[str]]:
    """Apply each rule's security label and mark it applied.

    Every rule runs in its own savepoint, so a failing rule never undoes the ones before it.
    Returns the applied rules and one error message per failed rule.
    """
    applied, errors = [], []
    validate = get_anon_setting("VALIDATE_FUNCTIONS")
    for rule in rules:
        if validate and not validate_function_syntax(rule.function_expr):
            errors.append(f"{rule}: invalid function expression {rule.function_expr!r}")
            continue
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(generate_anonymization_sql(rule))
                rule.mark_applied()
        except DatabaseError as e:
            errors.append(f"{rule}: {e}")
        else:
            applied.append(rule)
    return applied, errors


def create_operation_log(operation, user=None, **kwargs):
    """Standardized logging for all operations"""
    from django_postgres_anon.models import MaskingLog

    # Check if logging is enabled
    if not get_anon_setting("ENABLE_LOGGING"):
        return None

    # Extract common fields
    details = kwargs.pop("details", {})
    success = kwargs.pop("success", True)
    error_message = kwargs.pop("error_message", "")  # Default to empty string instead of None

    # Set default user if not provided (for commands without user context)
    if user is None:
        user = ""  # Default to empty string for commands

    return MaskingLog.objects.create(
        operation=operation, user=user, details=details, success=success, error_message=error_message, **kwargs
    )
