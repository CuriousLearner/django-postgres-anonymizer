import logging
import re

from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection, transaction
from django.urls import Resolver404, resolve

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.exceptions import AnonymizationError

logger = logging.getLogger(__name__)

# Earlier releases return real data to masked roles in ordinary queries, for example through a plan
# cached for another role on the same connection. 3.3.0 has the fix but reports itself as 3.3.0-dev,
# like the builds from before the fix, so the first release that cannot be one of those is required
MIN_ANON_VERSION = (3, 3, 1)

# A POST to these URLs signs a user in or out. That writes a session or a token, which the masked role can't do.
# The names are those of Django, its admin, REST framework, django-allauth, dj-rest-auth and django-rest-knox
SIGN_IN_AND_OUT_URL_NAMES = {
    "login",
    "account_login",
    "account_logout",
    "rest_login",
    "rest_logout",
    "knox_login",
    "knox_logout",
    "knox_logoutall",
}


def quote_ident(name: str) -> str:
    """Quote a PostgreSQL identifier, escaping embedded double quotes."""
    return '"' + name.replace('"', '""') + '"'


def installed_anon_version() -> str | None:
    """The release of the anon extension in this database, or None when it is not installed"""
    with connection.cursor() as cursor:
        cursor.execute("SELECT extversion FROM pg_extension WHERE extname = 'anon'")
        row = cursor.fetchone()
        return row[0] if row else None


def anon_version_error(extversion: str | None) -> str | None:
    """Why masked queries are refused on this release of the anon extension, or None when it is supported"""
    if extversion is None:
        return (
            "The anon extension is not installed in this database. "
            "As a database superuser, run `python manage.py anon_init`."
        )
    release = tuple(int(number) for number in re.findall(r"\d+", extversion)[:3])
    if release >= MIN_ANON_VERSION:
        return None
    required = ".".join(str(number) for number in MIN_ANON_VERSION)
    # The extension has no ALTER EXTENSION ... UPDATE path. Labels and masked roles survive the drop
    return (
        f"PostgreSQL Anonymizer {required} or newer is required, and this database has {extversion}. Earlier "
        "releases return real data to masked roles in some queries. Upgrade the extension on the database "
        "server and restart PostgreSQL. Then run `DROP EXTENSION anon` and `python manage.py anon_init` in this "
        "database as a superuser."
    )


def is_masked_user(user) -> bool:
    """Whether masking by group is on and the user is in one of the MASKED_GROUPS"""
    from django.contrib.auth.models import Group

    if not get_anon_setting("ENABLED") or not getattr(user, "is_authenticated", False):
        return False
    if not isinstance(user, get_user_model()) and getattr(getattr(user, "groups", None), "model", None) is not Group:
        return False  # an API can have callers that are not Django users, and those can't be in a Django group
    return user.groups.filter(name__in=get_anon_setting("MASKED_GROUPS")).exists()


def should_mask(request) -> bool:
    """Whether the request's user must see masked data at this URL"""
    if not is_masked_user(request.user):
        return False
    try:
        match = request.resolver_match or resolve(request.path_info, getattr(request, "urlconf", None))
    except Resolver404:
        return True
    # Whatever the method: a project's own logout view can be a link, and a login server sends the user back with a GET
    if match.url_name in ("logout", "oidc_logout", "oidc_authentication_callback"):
        return False
    if match.view_name.endswith("account:current_session"):
        return request.method != "DELETE"  # the API of django-allauth, where a GET returns data
    # Opening a login page writes nothing, and the page can show data to a user who is already logged in
    return request.method != "POST" or match.url_name not in SIGN_IN_AND_OUT_URL_NAMES


def validate_anon_extension():
    """Check if PostgreSQL anonymizer extension is available"""
    try:
        return installed_anon_version() is not None
    except Exception:
        # Keep as generic Exception since this is a utility function that should never crash
        return False


def get_table_columns(table_name):
    """Get list of columns for a table or view, resolving its name the same way the rule SQL does"""
    with connection.cursor() as cursor:
        # From the catalog: information_schema.columns leaves out materialized views, which rules can mask
        cursor.execute(
            """
            SELECT attname, format_type(atttypid, NULL)
            FROM pg_attribute
            WHERE attrelid = to_regclass(%s) AND attnum > 0 AND NOT attisdropped
            ORDER BY attnum
            """,
            [_table_ref(table_name)],
        )
        return [{"column_name": row[0], "data_type": row[1]} for row in cursor.fetchall()]


def validate_function_syntax(function_expr: str) -> bool:
    """Whether the expression looks like one function call, in the anon schema unless ALLOW_CUSTOM_FUNCTIONS is on"""
    function_expr = (function_expr or "").strip()
    if not get_anon_setting("ALLOW_CUSTOM_FUNCTIONS") and not function_expr.startswith("anon."):
        return False
    if "(" not in function_expr or not function_expr.endswith(")"):
        return False

    # The extension validates each label itself, but accepts a -- comment that breaks masked reads of the table.
    # Dashes inside a '...' string are data, so they are left out of the search. A backslash, a dollar
    # quote, a quoted name or a block comment can hold a quote that this cannot pair up, so the whole
    # expression is searched when one is present
    hides_quotes = re.search(r'[\\$"]|/\*', function_expr)
    return "--" not in (function_expr if hides_quotes else re.sub(r"'(?:[^']|'')*'", "", function_expr))


def check_table_exists(table_name):
    """Check if a table exists, resolving its name the same way the rule SQL does"""
    if not _is_local_name(table_name):
        return False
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
                             AND l.provider = 'anon' AND upper(trim(l.label)) = 'MASKED'
                       ),
                       pg_has_role(oid, 'pg_read_all_data', 'USAGE')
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
            if row is None or not row[2]:  # otherwise the role could read every table already
                create_operation_log("role", details={"role": role_name, "created": row is None})
            if row is None:  # perhaps because of a misspelt name
                message = "Created the masked role %s. It can read every table through the masks"
                transaction.on_commit(lambda: logger.warning(message, role_name))  # anon_validate rolls it back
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
                   (SELECT extversion FROM pg_extension WHERE extname = 'anon'),
                   EXISTS (
                       SELECT 1 FROM pg_shseclabel l JOIN pg_roles r ON r.oid = l.objoid
                       WHERE l.classoid = 'pg_authid'::regclass AND l.provider = 'anon'
                         AND upper(trim(l.label)) = 'MASKED' AND r.rolname = %s
                   )
            """,
            [role_name],
        )
        previous_role, session_user, transparent_masking, extversion, is_masked = cursor.fetchone()

    version_error = anon_version_error(extversion)
    if version_error:
        raise AnonymizationError(version_error)
    if transparent_masking != "on":
        raise AnonymizationError(
            "Dynamic masking is not active for this database. Load the anon library through "
            "shared_preload_libraries or session_preload_libraries, and run `python manage.py anon_init`. "
            "Then restart the application and any connection pooler: open connections keep the old setting."
        )
    if not is_masked and not (auto_create and create_masked_role(role_name)):
        # SET ROLE checks the session user's membership, not current_user's
        grant = f"GRANT {quote_ident(role_name)} TO {quote_ident(session_user)}"
        caveat = ""
        if connection.pg_version >= 160000:
            # Keeps the application user from inheriting the role's read access to every table
            grant += " WITH INHERIT FALSE"
        else:
            caveat = (
                f" On this PostgreSQL version the grant also gives {session_user} the role's read access to "
                "every table, unless that user is NOINHERIT."
            )
        raise AnonymizationError(
            f"Role {role_name!r} is not set up for masking. As a superuser, run "
            f"`python manage.py anon_fix_permissions --role {role_name}`. If the application does not connect "
            f"as a superuser, also run `{grant}` so it can switch to the role.{caveat}"
        )

    with connection.cursor() as cursor:
        cursor.execute(f"SET LOCAL ROLE {quote_ident(role_name)}")
    return previous_role


def restore_role(role_name: str, masked_role: str) -> bool:
    """Switch the transaction back to ``role_name``, for nested masked blocks. False if it had lost ``masked_role``"""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_user = %s, set_config('role', %s, true)", [masked_role, role_name])
            return cursor.fetchone()[0]
    except DatabaseError:
        # The transaction is aborted. Rolling it back resets the role. Django would try to commit a nested block instead
        # and raise an error, although the code in the block has handled the query that failed. As plain SQL, because
        # Django's own functions also drop the on_commit() callbacks
        if connection.savepoint_ids and not connection.needs_rollback:
            with connection.cursor() as cursor:
                cursor.execute(connection.ops.savepoint_rollback_sql(connection.savepoint_ids[-1]))
        logger.debug("Could not restore database role %s; the transaction rollback resets it", role_name)
        return True


def _table_ref(table_name: str) -> str:
    # table_name may be schema-qualified ("schema.table")
    return ".".join(quote_ident(part) for part in table_name.split("."))


def _is_local_name(table_name: str) -> bool:
    """Whether to_regclass() looks the name up instead of raising: a table, with its schema or without"""
    parts = table_name.split(".")
    if len(parts) == 3:
        with connection.cursor() as cursor:
            # NAME in the settings can be empty, with a service file, or be a name that only PgBouncer knows
            cursor.execute("SELECT current_database()")
            if parts[0] == cursor.fetchone()[0]:
                parts = parts[1:]
    return len(parts) <= 2 and all(parts)


def mask_label(rule) -> str:
    """The anon label that masks a rule's column"""
    return f"MASKED WITH FUNCTION {rule.get_rendered_function()}"


def generate_anonymization_sql(rule, table_ref):
    """Generate the SECURITY LABEL statement that masks a rule's column in a table that label_targets() returned"""
    # The label is embedded in a string literal, so double any single quotes it contains
    label = mask_label(rule).replace("'", "''")
    return f"SECURITY LABEL FOR anon ON COLUMN {table_ref}.{quote_ident(rule.column_name)} IS '{label}'"


def generate_remove_anonymization_sql(table_ref, column_name):
    """Generate the SECURITY LABEL statement that removes the mask of a column. ``table_ref`` is a quoted reference"""
    return f"SECURITY LABEL FOR anon ON COLUMN {table_ref}.{quote_ident(column_name)} IS NULL"


def label_targets(cursor, table_name: str, column_name: str) -> list[str]:
    """The tables that carry the label of a rule on ``table_name``, as quoted references.

    That is the table itself, then the tables below it. A partition or an inheritance child does not
    take its parent's label, and both pg_dump and queries on the child read the child's own label, so
    each one is labeled too. A child with its own enabled rule for the column keeps that rule's label:
    it is left out, together with the tables below it.
    """
    from django_postgres_anon.models import MaskingRule

    table = _table_ref(table_name)
    if not _is_local_name(table_name):
        # The lookup below would raise. The label statement fails instead, for this rule alone
        return [table]
    own_rules = MaskingRule.objects.filter(enabled=True, column_name=column_name).values_list("table_name", flat=True)
    cursor.execute(
        """
        WITH RECURSIVE own AS (
            SELECT to_regclass(name)::oid AS oid FROM unnest(%s::text[]) AS name
        ),
        children AS (
            SELECT inhrelid FROM pg_inherits
            WHERE inhparent = to_regclass(%s) AND inhrelid NOT IN (SELECT oid FROM own WHERE oid IS NOT NULL)
            UNION
            SELECT i.inhrelid FROM pg_inherits i JOIN children c ON i.inhparent = c.inhrelid
            WHERE i.inhrelid NOT IN (SELECT oid FROM own WHERE oid IS NOT NULL)
        )
        SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname)
        FROM children JOIN pg_class c ON c.oid = children.inhrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        """,
        # A rule with a name that cannot be looked up must not stop the rules for other tables
        [[_table_ref(name) for name in own_rules if _is_local_name(name)], table],
    )
    # The table itself comes first, so a missing table still fails
    return [table, *(row[0] for row in cursor.fetchall())]


def labeled_columns(cursor, masks_only=True, tables=None, column=None) -> list[tuple[str, str, str]]:
    """Columns with an anon label, as (quoted table reference, table name, column). NOT MASKED is a label, but no mask.

    ``tables`` is a list of quoted references. The labels on pg_catalog, from the extension before release 3.4,
    are left out: they keep masked roles from reading real values in pg_stats.
    """
    cursor.execute(
        r"""
        SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname), n.nspname || '.' || c.relname, a.attname
        FROM pg_seclabel l
        JOIN pg_class c ON c.oid = l.objoid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = l.objoid AND a.attnum = l.objsubid
        WHERE l.provider = 'anon' AND l.classoid = 'pg_class'::regclass AND l.objsubid > 0
          AND n.nspname <> 'pg_catalog' AND (l.label ~* 'masked\s+with' OR NOT %s)
          AND (%s::text[] IS NULL OR l.objoid IN (SELECT to_regclass(name)::oid FROM unnest(%s::text[]) AS name))
          AND (%s::text IS NULL OR a.attname = %s)
        """,
        [masks_only, tables, tables, column, column],
    )
    return cursor.fetchall()


def column_labels(table_name: str, column_name: str) -> dict[str, str | None]:
    """The column's anon label in each table that a rule on ``table_name`` labels, None where it has none"""
    if not _is_local_name(table_name):
        # No table can be looked up under such a name, so nothing is masked
        return {table_name: None}
    with connection.cursor() as cursor:
        targets = label_targets(cursor, table_name, column_name)
        cursor.execute(
            """
            SELECT name, l.label
            FROM unnest(%s::text[]) AS name
            LEFT JOIN pg_attribute a ON a.attrelid = to_regclass(name) AND a.attname = %s
            LEFT JOIN pg_seclabel l ON l.objoid = a.attrelid AND l.objsubid = a.attnum
                AND l.provider = 'anon' AND l.classoid = 'pg_class'::regclass
            """,
            [targets, column_name],
        )
        return dict(cursor.fetchall())


# The masks that read the data anon.init() loads. Without it the fake and pseudo ones return NULL and
# the seeded ones fail. Other functions with these prefixes need no data: anon.pseudo_xor(), custom ones
_MASKS_NEEDING_INIT = re.compile(
    r"\banon\.((fake|pseudo|seeded)_(address|city|company|country|email|first_name|iban|last_name|postcode|siret)"
    r"|lorem_ipsum)\b"
)


def uninitialized_mask_messages(rules) -> list[str]:
    """One message per rule whose mask needs the data anon.init() loads, when it has not run in this database"""
    with connection.cursor() as cursor:
        cursor.execute("SELECT anon.is_initialized()")
        if cursor.fetchone()[0]:
            return []
    return [
        f"{rule}: {rule.function_expr} needs the data that anon.init() loads, and returns NULL or fails "
        "without it. As a database superuser, run 'python manage.py anon_init'"
        for rule in rules
        if _MASKS_NEEDING_INIT.search(rule.function_expr)
    ]


def unmasked_views() -> list[tuple[str, str]]:
    """Views and materialized views that can show a masked column unmasked, as (view, masked column).

    The extension masks a role's reads of tables, not what a view reads on its behalf, so a masked role
    gets the real values through a view until the view's own columns carry labels. PostgreSQL stores
    which table column each view column comes from. A view is listed while one that comes from the masked
    column, or that is computed and so can hold its values, has no label.

    shortcut: a mask set on a partition alone is not seen through a view of its parent. Follow
    pg_inherits here if such rules turn out to be used.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            r"""
            WITH views AS (
                SELECT v.oid, r.oid AS rule, n.nspname || '.' || v.relname AS name, r.ev_action::text AS query,
                       -- A whole-row reference such as to_jsonb(t) reads every column without depending on one
                       strpos(r.ev_action::text, ':varattno 0 ') > 0 AS reads_whole_rows
                FROM pg_rewrite r JOIN pg_class v ON v.oid = r.ev_class JOIN pg_namespace n ON n.oid = v.relnamespace
                WHERE r.rulename = '_RETURN'  -- the view's own query, not the rules for writing to it
            ),
            unlabeled AS (
                -- The view columns without a label, and the table column each one comes from: 0 when computed
                SELECT a.attrelid AS view, origin[2]::oid AS origin_table, origin[3]::int AS origin_column
                FROM views CROSS JOIN LATERAL regexp_matches(
                    query,
                    ':resno (\d+) :resname (?:\S|\\\s)+ :ressortgroupref \d+ :resorigtbl (\d+) :resorigcol (\d+) ',
                    'g'
                ) AS origin
                JOIN pg_attribute a ON a.attrelid = views.oid AND a.attnum = origin[1]::int
                WHERE NOT EXISTS (
                    SELECT 1 FROM pg_seclabel l
                    WHERE l.objoid = a.attrelid AND l.objsubid = a.attnum AND l.provider = 'anon'
                )
            )
            SELECT DISTINCT views.name, n.nspname || '.' || t.relname || '.' || a.attname
            FROM views
            JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = views.rule
                AND d.refclassid = 'pg_class'::regclass AND d.refobjid <> views.oid
            JOIN pg_seclabel l ON l.objoid = d.refobjid AND l.classoid = 'pg_class'::regclass
                AND l.provider = 'anon' AND l.label ~* 'masked\s+with'
                AND (l.objsubid = d.refobjsubid OR views.reads_whole_rows)
            JOIN unlabeled u ON u.view = views.oid AND (
                u.origin_table = 0 OR (u.origin_table = l.objoid AND u.origin_column IN (0, l.objsubid))
            )
            JOIN pg_attribute a ON a.attrelid = l.objoid AND a.attnum = l.objsubid
            JOIN pg_class t ON t.oid = l.objoid JOIN pg_namespace n ON n.oid = t.relnamespace
            ORDER BY 1, 2
            """
        )
        return cursor.fetchall()


def unmasked_schema_messages(role_name: str) -> list[str]:
    """Say which columns are masked in one schema, but not in another one that has the same table.

    A rule without a schema masks only the table that its name finds on the search_path, for example that of one tenant.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            r"""
            SELECT string_agg(name, ', ' ORDER BY name), schemas
            FROM (
                SELECT t.relname || '.' || a.attname AS name,
                       string_agg(DISTINCT n.nspname::text, ', ' ORDER BY n.nspname::text)
                           FILTER (WHERE l.label IS NULL) AS schemas
                FROM pg_class c
                -- A partition has its own name, so it counts as its table
                JOIN pg_class t ON t.oid = coalesce(pg_partition_root(c.oid), c.oid)
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_attribute a ON a.attrelid = c.oid
                LEFT JOIN pg_seclabel l ON l.objoid = c.oid AND l.objsubid = a.attnum
                    AND l.classoid = 'pg_class'::regclass AND l.provider = 'anon'
                WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname !~ '^(pg_|information_schema$)'
                  -- A missing mask counts only where the role may read. NULL when the role does not exist yet
                  AND (l.label IS NOT NULL OR has_schema_privilege(to_regrole(%s), n.oid, 'USAGE') IS NOT FALSE)
                GROUP BY t.relname, a.attname
                HAVING bool_or(l.label ~* 'masked\s+with') AND bool_or(l.label IS NULL)
                    AND count(DISTINCT n.oid) > 1
            ) AS columns
            GROUP BY schemas
            ORDER BY schemas
            """,
            [quote_ident(role_name)],
        )
        return [
            f"Masked, but not in every schema that has the table: {columns}. Masked users and anon_dump read the real "
            f"values in: {schemas}. Run anon_apply once for each of these schemas, with that schema first in the "
            "search_path, or add rules that name the schema. If everybody may see the values, label the columns NOT "
            "MASKED there"
            for columns, schemas in cursor.fetchall()
        ]


def apply_rules(rules) -> tuple[list, list[str]]:
    """Apply each rule's security label and mark it applied.

    Every rule runs in its own savepoint, so a failing rule never undoes the ones before it.
    Returns the applied rules and one error message per failed rule.
    """
    applied, errors = [], []
    validate = get_anon_setting("VALIDATE_FUNCTIONS")
    for rule in rules:
        if validate and not validate_function_syntax(rule.function_expr):
            errors.append(f"{rule}: invalid function expression")
            continue
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                for table_ref in label_targets(cursor, rule.table_name, rule.column_name):
                    cursor.execute(generate_anonymization_sql(rule, table_ref))
                rule.mark_applied()
        except DatabaseError as e:
            # MaskingLog keeps the errors, and staff who may view it may not view rules. A function can contain a salt
            errors.append(f"{rule}: {e}".replace(rule.get_rendered_function(), "the function"))
        else:
            applied.append(rule)
    return applied, errors


def create_operation_log(operation, user=None, details=None, success=True, error_message=""):
    """Record an operation in MaskingLog, unless ENABLE_LOGGING is off"""
    from django_postgres_anon.models import MaskingLog

    if not get_anon_setting("ENABLE_LOGGING"):
        return None
    return MaskingLog.objects.create(
        operation=operation, user=user or "", details=details or {}, success=success, error_message=error_message
    )
