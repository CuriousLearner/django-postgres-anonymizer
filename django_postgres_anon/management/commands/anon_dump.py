import os
import re
import subprocess  # nosec B404

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.context_managers import anonymized_data
from django_postgres_anon.exceptions import AnonymizationError
from django_postgres_anon.models import MaskingLog, MaskingRule
from django_postgres_anon.utils import (
    apply_rules,
    create_operation_log,
    uninitialized_mask_messages,
    validate_anon_extension,
)

# What a connection reads: as which role, whether dynamic masking is on, and a number that changes with the masks.
# pg_settings only lists the setting while the anon library is loaded
MASKING_SQL = """
    SELECT current_user,
           (SELECT setting FROM pg_settings WHERE name = 'anon.transparent_dynamic_masking'),
           (SELECT hashtext(string_agg(objoid || '.' || objsubid || label, ',' ORDER BY objoid, objsubid))
            FROM pg_seclabel WHERE provider = 'anon' AND classoid = 'pg_class'::regclass)
"""
POOLER_HINT = "If HOST and PORT are those of a connection pooler such as PgBouncer, use those of the database server."

# Their rows are live logins: the session keys of Django and django-allauth, and the tokens of Django REST framework,
# simplejwt and django-oauth-toolkit
LOGIN_TABLES = (
    "django_session",
    "usersessions_usersession",
    "authtoken_token",
    "token_blacklist_outstandingtoken",
    "token_blacklist_blacklistedtoken",  # no logins, but its rows refer to those of the table above
    "oauth2_provider_accesstoken",
    "oauth2_provider_refreshtoken",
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

        # Refuse to dump unless dynamic masking is active and the role is set up for it (created if needed)
        try:
            with anonymized_data(masked_role):
                pass
        except AnonymizationError as e:
            raise CommandError(str(e))

        # Apply masking rules to ensure anonymization works during dump
        self._apply_masking_rules()

        cmd = [
            "pg_dump",
            "--no-password",
            # As well as in the startup options, because a login trigger can set another role after those
            f"--role={masked_role}",
            "--no-security-labels",  # Required for anonymized dumps
            # A masked partition key no longer fits the partition its row was read from
            "--load-via-partition-root",
            # No large objects, because the extension cannot mask them. The long name depends on the pg_dump version
            "-B",
            "--file",
            options["output_file"],
        ]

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

        # Keep these tables but not their rows: admin log entries name real objects, and the masking log holds staff
        # usernames and server paths. In every schema: a name alone only finds a table that is on the search_path
        tables = (*LOGIN_TABLES, "django_admin_log", MaskingLog._meta.db_table)
        cmd.extend(f"--exclude-table-data=*.{table}" for table in tables)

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
            connection_args, env = self._masked_connection(masked_role)
            cmd += connection_args
            result = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)  # nosec B603
            error = f"pg_dump failed: {result.stderr}" if result.returncode else None
        except (AnonymizationError, OSError) as e:  # OSError: e.g. pg_dump is not installed
            error = str(e)

        if error is not None:
            create_operation_log(operation="dump", success=False, error_message=error, details=details)
            raise CommandError(f"Failed to create anonymized dump: {error}")

        create_operation_log(operation="dump", details=details)
        self.stdout.write(self.style.SUCCESS(f"✅ Anonymized dump created: {options['output_file']}"))
        self.stdout.write("⚠️  This dump contains anonymized data - do not use for production restore!")

    def _masked_connection(self, masked_role):
        """Return the arguments and the environment that mask pg_dump's connection from its first query on

        pg_dump --role switches to the role before it begins its transaction. A connection pooler can run that
        transaction on another server connection, as the real user. A role in the startup options holds for the whole
        connection, but poolers refuse such options or ignore them. So psql tries the same connection first.
        """
        with connection.cursor() as cursor:
            cursor.execute(MASKING_SQL)
            _user, _masking, masks = cursor.fetchone()

        # The server and the options of Django's own connection. The options can come from OPTIONS, a service file or
        # PGOPTIONS, and go into a connection string because those in a service file would replace PGOPTIONS
        info = connection.connection.info
        role_option = " -c role=" + re.sub(r"([\\\s])", r"\\\1", masked_role)
        params = {"host": info.host, "port": info.port, "dbname": info.dbname, "options": info.options + role_option}
        quoted = [f"{key}='" + re.sub(r"([\\'])", r"\\\1", str(value)) + "'" for key, value in params.items()]
        settings = {**connection.settings_dict, "NAME": " ".join(quoted)}

        # RESET ROLE: a pooled connection can still have the role that another client set
        check = ["--no-psqlrc", "--quiet", "--no-align", "--tuples-only", "--command", "RESET ROLE;" + MASKING_SQL]
        psql, env = connection.client.settings_to_cmd_args_env(settings, ["--no-password", *check])
        env = {**os.environ, **(env or {})}
        result = subprocess.run(psql, env=env, capture_output=True, text=True, check=False)  # nosec B603
        if result.returncode:
            raise AnonymizationError(f"cannot connect as {masked_role}: {result.stderr.strip()}\n{POOLER_HINT}")
        user, masking, masks_seen = result.stdout.rstrip("\n").rsplit("|", 2)
        if user != masked_role:
            raise AnonymizationError(f"pg_dump would run as {user} and read real data. {POOLER_HINT}")
        if masking != "on":
            raise AnonymizationError("dynamic masking is off in new connections. Run `python manage.py anon_init`")
        if masks_seen != str(masks):
            raise AnonymizationError("pg_dump would not see the masks yet. Run anon_dump outside of a transaction")

        connection_args, _env = connection.client.settings_to_cmd_args_env(settings, [])
        return connection_args[1:], env  # skip "psql"

    def _apply_masking_rules(self):
        """Apply all enabled masking rules to the database for anonymized dumps"""
        enabled_rules = MaskingRule.objects.filter(enabled=True)

        if not enabled_rules.exists():
            raise CommandError("No enabled masking rules: the dump would contain real data")

        null_masks = uninitialized_mask_messages(enabled_rules)
        if null_masks:
            # The dump would fail, or hold NULLs that a NOT NULL column rejects when it is restored
            raise CommandError("\n".join(null_masks))

        self.stdout.write(f"Applying {enabled_rules.count()} masking rules for anonymized dump...")
        _applied, errors = apply_rules(enabled_rules)
        if errors:
            for error in errors:
                self.stdout.write(self.style.ERROR(f"  ❌ {error}"))
            create_operation_log(operation="dump", success=False, error_message="\n".join(errors))
            raise CommandError("Failed to apply masking rules required for anonymized dump")

        self.stdout.write(self.style.SUCCESS("✅ All masking rules applied successfully"))
