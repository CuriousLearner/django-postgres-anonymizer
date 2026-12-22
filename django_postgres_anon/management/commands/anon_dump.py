import os
import re
import subprocess  # nosec B404

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.context_managers import anonymized_data
from django_postgres_anon.exceptions import AnonymizationError
from django_postgres_anon.models import MaskingRule
from django_postgres_anon.utils import (
    apply_rules,
    create_operation_log,
    installed_anon_version,
    uninitialized_mask_messages,
    unmasked_schema_messages,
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


def matching_tables(name):
    """The tables that a name or a pattern such as events* matches, with their partitions and child tables

    pg_dump would fold capital letters, take a parent without its partitions and ignore a name that matches nothing.
    Its patterns also match PostgreSQL's own tables, which hold password hashes and samples of real values.
    """
    pattern = re.sub(r"([\\%_])", r"\\\1", name).replace("*", "%").replace("?", "_")
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH RECURSIVE matches AS (
                SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
                  AND ((c.relname LIKE %(pattern)s AND pg_table_is_visible(c.oid))
                       OR (strpos(%(pattern)s, '.') > 0 AND n.nspname || '.' || c.relname LIKE %(pattern)s))
                UNION
                SELECT i.inhrelid FROM pg_inherits i JOIN matches ON i.inhparent = matches.oid
            )
            SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname)
            FROM matches JOIN pg_class c ON c.oid = matches.oid JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname !~ '^(pg_|information_schema$)'
            """,
            {"pattern": pattern},
        )
        return [row[0] for row in cursor.fetchall()]


class Command(BaseCommand):
    help = "Create anonymized database dump using PostgreSQL Anonymizer extension"

    def add_arguments(self, parser):
        parser.add_argument("output_file", type=str, help="Output file path")
        parser.add_argument("--tables", type=str, nargs="+", action="extend", help="Specific tables to dump")
        parser.add_argument(
            "--exclude-tables", type=str, nargs="+", action="extend", help="Tables to exclude from dump"
        )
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
        if installed_anon_version() is None:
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

        # The output of pg_dump is not shown, so the dump would be lost
        if options["output_file"] in ("-", "/dev/stdout"):
            raise CommandError("anon_dump cannot write to standard output. Name a file.")

        masked_role = options.get("masked_role") or get_anon_setting("DEFAULT_MASKED_ROLE")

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
            # Refuse to dump unless dynamic masking is active and the role is set up for it (created if needed)
            with anonymized_data(masked_role):
                pass
            # Apply masking rules to ensure anonymization works during dump
            self._apply_masking_rules()
            for message in unmasked_schema_messages(masked_role):
                self.stdout.write(self.style.WARNING(message))

            # Not before the masks are applied: that can take long, and a partition can be created in the meantime
            for option, names in (("--table", options["tables"]), ("--exclude-table", options["exclude_tables"])):
                for name in names or []:
                    tables = matching_tables(name)
                    if not tables:
                        raise AnonymizationError(f"No table matches {name!r}")
                    cmd += [f"{option}={table}" for table in tables]
            # Keep these tables but not their rows: a rule can contain a salt, the masking log holds staff usernames
            # and server paths, and admin log entries name real objects. In every schema: a name alone only finds
            # tables on the search_path
            cmd.append("--exclude-table-data=*.django_postgres_anon_*")
            for name in (*LOGIN_TABLES, "django_admin_log"):
                cmd.append(f"--exclude-table-data=*.{name}")
                # Partitions and child tables have other names, which the pattern does not match
                children = [table for table in matching_tables(f"*.{name}") if not table.endswith(f".{name}")]
                cmd += [f"--exclude-table-data={table}" for table in children]

            connection_args, env = self._masked_connection(masked_role)
            cmd += connection_args
            env["LC_ALL"] = "C"  # in other languages, pg_dump does not print the words that are looked for below
            # errors: the messages of the server have the encoding of the database
            result = subprocess.run(cmd, env=env, capture_output=True, errors="replace", check=False)  # nosec B603
            if result.returncode:
                # With these words, pg_dump has lost the connection. They count only before the server's message, which
                # quotes the real value when a mask fails on a row
                if "PQgetCopyData() failed" not in result.stderr.split("Error message from server")[0]:
                    result.stderr = re.sub(
                        r"(?s)(Error message from server: ).*?(\n[^\n]*ommand was: [^\n]*)?$",
                        r"\1not shown, because it can quote a real value. The log of the database server has it\2",
                        result.stderr,
                    )
                raise AnonymizationError(f"pg_dump failed: {result.stderr}")
        except (AnonymizationError, DatabaseError, OSError) as e:  # OSError: e.g. pg_dump is not installed
            create_operation_log(operation="dump", success=False, error_message=str(e), details=details)
            raise CommandError(f"Failed to create anonymized dump: {e}")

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
        # pg_dump 14 prints warnings, and one from a masking function can quote a real value
        role_option = " -c client_min_messages=error -c role=" + re.sub(r"([\\\s])", r"\\\1", masked_role)
        params = {
            "host": info.host,
            "port": info.port,
            "dbname": info.dbname,
            "options": info.options + role_option,
            # Whatever PGCLIENTENCODING says: pg_dump would misread the names of tables, and a masked connection that
            # has to convert text crashes a server with extension 3.3
            "client_encoding": info.parameter_status("server_encoding"),
        }
        quoted = [f"{key}='" + re.sub(r"([\\'])", r"\\\1", str(value)) + "'" for key, value in params.items()]
        settings = {**connection.settings_dict, "NAME": " ".join(quoted)}

        # RESET ROLE: a pooled connection can still have the role that another client set
        check = ["--no-psqlrc", "--quiet", "--no-align", "--tuples-only", "--command", "RESET ROLE;" + MASKING_SQL]
        psql, env = connection.client.settings_to_cmd_args_env(settings, ["--no-password", *check])
        env = {**os.environ, **(env or {})}
        result = subprocess.run(psql, env=env, capture_output=True, errors="replace", check=False)  # nosec B603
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
            raise AnonymizationError("No enabled masking rules: the dump would contain real data")

        null_masks = uninitialized_mask_messages(enabled_rules)
        if null_masks:
            # The dump would fail, or hold NULLs that a NOT NULL column rejects when it is restored
            raise AnonymizationError("\n".join(null_masks))

        self.stdout.write(f"Applying {enabled_rules.count()} masking rules for anonymized dump...")
        _applied, errors = apply_rules(enabled_rules)
        if errors:
            raise AnonymizationError("\n".join(["Failed to apply masking rules:", *errors]))

        self.stdout.write(self.style.SUCCESS("✅ All masking rules applied successfully"))
