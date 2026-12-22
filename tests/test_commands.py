"""Behavior-focused tests for all management commands"""

from io import StringIO
from unittest.mock import patch

import pytest
import yaml
from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.db.models.signals import post_save
from model_bakery import baker

from django_postgres_anon.models import MaskedRole, MaskingLog, MaskingPreset, MaskingRule
from django_postgres_anon.utils import apply_rules, validate_anon_extension


# Helper function for command testing
def call_command_with_output(command_name, *args, **kwargs):
    """Helper to call command and capture output"""
    out = StringIO()
    kwargs["stdout"] = out
    call_command(command_name, *args, **kwargs)
    return out.getvalue()


def write_yaml(path, rules):
    path.write_text(yaml.dump(rules))
    return str(path)


EMAIL = {"table": "auth_user", "column": "email", "function": "anon.fake_email()"}  # a rule as a YAML file has it


def masked_columns():
    """(schema.table, column) pairs that have an anon label. Some releases of the extension label pg_catalog itself"""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT n.nspname || '.' || c.relname, a.attname
            FROM pg_seclabel l
            JOIN pg_class c ON c.oid = l.objoid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = l.objoid AND a.attnum = l.objsubid
            WHERE l.provider = 'anon' AND l.classoid = 'pg_class'::regclass AND l.objsubid > 0
              AND n.nspname <> 'pg_catalog'
            """
        )
        return cursor.fetchall()


# Several commands


@pytest.mark.django_db(transaction=True)
def test_the_commands_work_together(tmp_path):
    User.objects.create_user("ann", email="ann@real.example")
    Group.objects.bulk_create([Group(name="analysts"), Group(name="qa_team")])
    dump = tmp_path / "dump.sql"

    call_command("anon_init", stdout=StringIO())
    call_command("anon_load_yaml", write_yaml(tmp_path / "rules.yaml", [EMAIL]), stdout=StringIO())
    call_command("anon_apply", stdout=StringIO())
    try:
        assert "All validations passed" in call_command_with_output("anon_validate", "--strict")
        assert "Masked columns: 1" in call_command_with_output("anon_status")
        output = call_command_with_output("anon_dump", str(dump), "--exclude-tables", "auth_permission", "auth_group")
    finally:
        call_command("anon_drop", "--table", "auth_user", stdout=StringIO())

    assert "All masking rules applied successfully" in output
    assert "CREATE TABLE public.auth_user (" in dump.read_text()
    assert "CREATE TABLE public.auth_group (" not in dump.read_text()
    assert "ann@real.example" not in dump.read_text()
    details = MaskingLog.objects.get(operation="dump").details
    assert (details["excluded_tables"], details["anonymized"]) == (["auth_permission", "auth_group"], True)
    assert masked_columns() == []


@pytest.mark.django_db
def test_commands_report_a_missing_extension(tmp_path):
    with connection.cursor() as cursor:
        cursor.execute("DROP EXTENSION anon")

    for command in (["anon_apply"], ["anon_dump", str(tmp_path / "dump.sql")]):
        with pytest.raises(CommandError, match="anon_init"):
            call_command(*command, stdout=StringIO())
    out = StringIO()
    with pytest.raises(CommandError, match="^Validation failed with errors$"):
        call_command("anon_validate", stdout=out)
    assert "PostgreSQL Anonymizer extension is not installed" in out.getvalue()
    assert "Extension: ❌ Not installed" in call_command_with_output("anon_status")


@pytest.mark.django_db
@pytest.mark.parametrize("command", ["anon_apply", "anon_dump", "anon_status", "anon_validate"])
def test_commands_report_a_database_they_cannot_reach(command, tmp_path):
    """It must not look like a missing extension, or like a successful run"""
    args = [str(tmp_path / "dump.sql")] if command == "anon_dump" else []
    out = StringIO()

    with patch(
        "django_postgres_anon.utils.connection.cursor", side_effect=OperationalError("password authentication failed")
    ):
        with pytest.raises((CommandError, OperationalError), match="password authentication failed"):
            call_command(command, *args, stdout=out)

    assert "Extension not found" not in out.getvalue()


# anon_init command tests
@pytest.mark.django_db
def test_anon_init_behavior():
    """anon_init says whether it initialized the extension, and logs every run: each one switches masking on"""
    assert "already initialized" in call_command_with_output("anon_init")
    with connection.cursor() as cursor:
        cursor.execute("SELECT anon.reset()")
    assert "initialized successfully" in call_command_with_output("anon_init")

    logs = MaskingLog.objects.filter(operation="init")
    assert [(log.success, "version" in log.details) for log in logs] == [(True, True)] * 2


# anon_apply command tests
@pytest.mark.django_db
def test_anon_apply_with_rules():
    """anon_apply labels each enabled rule's column and marks the rule applied"""
    rule1 = MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    rule2 = MaskingRule.objects.create(
        table_name="auth_user", column_name="first_name", function_expr="anon.fake_first_name()"
    )

    output = call_command_with_output("anon_apply")

    assert "Applied 2 masking rules" in output
    rule1.refresh_from_db()
    rule2.refresh_from_db()
    assert rule1.applied_at is not None
    assert rule2.applied_at is not None
    assert MaskingLog.objects.get(operation="apply").success is True


@pytest.mark.django_db
def test_anon_apply_reports_invalid_rules_without_stopping():
    """A rule that fails validation is reported and fails the command, while the valid ones are still applied"""
    good = MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    MaskingRule.objects.create(table_name="auth_user", column_name="last_name", function_expr="DROP TABLE auth_user")
    out = StringIO()

    with pytest.raises(CommandError, match="1 masking rules failed to apply"):
        call_command("anon_apply", stdout=out)

    output = out.getvalue()
    assert "Applied 1 masking rules" in output
    assert "invalid function expression" in output
    good.refresh_from_db()
    assert good.applied_at is not None
    log = MaskingLog.objects.get(operation="apply")
    assert not log.success
    assert "auth_user.last_name: invalid function" in log.details["errors"][0]


@pytest.mark.django_db
def test_anon_apply_for_one_table():
    MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    MaskingRule.objects.create(table_name="auth_group", column_name="name", function_expr="anon.fake_company()")

    assert "Applied 1 masking rules" in call_command_with_output("anon_apply", "--table", "auth_user")

    assert masked_columns() == [("public.auth_user", "email")]
    for name in ("auth_usr", ""):  # an empty name comes from a variable that a script did not set
        with pytest.raises(CommandError, match=f"No enabled rule has the table name '{name}'"):
            call_command("anon_apply", "--table", name, stdout=StringIO())


@pytest.mark.django_db
def test_anon_apply_no_rules():
    """Test apply command when no enabled rules exist"""
    baker.make(MaskingRule, enabled=False)

    assert "No enabled rules found" in call_command_with_output("anon_apply")


# anon_status command tests
@pytest.mark.django_db
def test_anon_status_command():
    """Status shows the extension and rule counts"""
    baker.make(MaskingRule, table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    baker.make(MaskingRule, table_name="auth_group", column_name="name")
    baker.make(MaskingRule, enabled=False, table_name="auth_user", column_name="first_name")

    output = call_command_with_output("anon_status")

    assert "=== PostgreSQL Anonymizer Status ===" in output
    assert "Extension: ✅ Installed" in output
    assert "Dynamic masking: ✅ On" in output
    assert "Total rules: 3" in output
    assert "Enabled rules: 2" in output
    assert "auth_user: 1 rules" in output
    assert "auth_user.email: anon." not in output
    assert "auth_user.email: anon." in call_command_with_output("anon_status", verbosity=2)
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL anon.transparent_dynamic_masking TO off")
    assert "Dynamic masking: ❌ Off" in call_command_with_output("anon_status")


@pytest.mark.django_db
def test_anon_status_lists_a_table_once_however_many_rules_it_has():
    for column in ("email", "first_name", "last_name"):
        baker.make(MaskingRule, enabled=True, table_name="auth_user", column_name=column)

    output = call_command_with_output("anon_status")

    assert output.count("auth_user:") == 1
    assert "auth_user: 3 rules" in output


# anon_validate command tests
@pytest.mark.django_db
def test_anon_validate_no_rules():
    """Validation with no rules warns but succeeds, unless a name was given"""
    output = call_command_with_output("anon_validate")

    assert "No rules found" in output
    assert "VALIDATION SUMMARY" in output
    with pytest.raises(CommandError, match="^Validation failed with errors$"):
        call_command("anon_validate", "--table", "auth_usr", stdout=StringIO())
    with pytest.raises(CommandError, match="--table needs a name"):  # and not check and --fix the rules of all tables
        call_command("anon_validate", "--table", "", stdout=StringIO())


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("column", "function_expr", "problem"),
    [
        ("no_such_column", "anon.fake_email()", "Column 'no_such_column' does not exist in table 'auth_user'"),
        ("email", "DROP TABLE auth_user", "Invalid function syntax: 'DROP TABLE auth_user'"),
    ],
)
def test_anon_validate_says_what_is_wrong_with_a_rule(column, function_expr, problem):
    baker.make(MaskingRule, table_name="auth_user", column_name=column, function_expr=function_expr)
    out = StringIO()

    with pytest.raises(CommandError, match="^Validation failed with errors$"):
        call_command("anon_validate", stdout=out)

    assert f"1 ERRORS:\n  • auth_user.{column}: {problem}" in out.getvalue()


@pytest.mark.django_db
def test_anon_validate_logs_the_details_of_a_failed_run():
    baker.make(MaskingRule, table_name="missing_table", column_name="email", function_expr="anon.fake_email()")

    with pytest.raises(CommandError, match="^Validation failed with errors$"):
        call_command("anon_validate", stdout=StringIO())

    log = MaskingLog.objects.get(operation="validate")
    assert not log.success
    assert log.details["errors"] == 1


@pytest.mark.django_db
def test_anon_validate_strict_fails_on_warnings():
    """Such as having no rules to validate, or none of the groups in MASKED_GROUPS"""
    call_command("anon_validate", stdout=StringIO())

    with pytest.raises(CommandError, match="^Validation failed in strict mode due to warnings$"):
        call_command("anon_validate", "--strict", stdout=StringIO())

    log = MaskingLog.objects.filter(operation="validate").first()  # newest first
    assert not log.success
    assert log.details["warnings"] == 2


# anon_load_yaml command tests
@pytest.mark.django_db
def test_anon_load_yaml_simple_format(tmp_path):
    """Test loading YAML in simple format"""
    name = {"table": "auth_user", "column": "first_name", "function": "anon.fake_first_name()", "enabled": False}
    name["notes"] = None  # an empty "notes:" in the file

    output = call_command_with_output("anon_load_yaml", write_yaml(tmp_path / "rules.yaml", [EMAIL, name]))

    assert "Created 2 new rules" in output
    assert "Loaded 2 rules: 1 enabled, 1 disabled" in output
    assert MaskingPreset.objects.get().rules.count() == 2
    assert MaskingRule.objects.get(table_name="auth_user", column_name="email").enabled
    assert not MaskingRule.objects.get(table_name="auth_user", column_name="first_name").enabled


@pytest.mark.django_db
def test_anon_load_yaml_full_format(tmp_path):
    """Test loading YAML in full format with presets"""
    rule = {
        "table_name": "auth_user",
        "column_name": "email",
        "function_expr": "anon.fake_email()",
        "notes": "Test email anonymization",
    }
    preset = {"name": "Test Preset", "description": "Test preset for YAML loading", "rules": [rule]}

    output = call_command_with_output("anon_load_yaml", write_yaml(tmp_path / "preset.yaml", preset))

    assert "Created preset: Test Preset" in output
    loaded = MaskingPreset.objects.get(name="Test Preset").rules.get()
    assert (loaded.function_expr, loaded.notes) == ("anon.fake_email()", "Test email anonymization")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("content", "options", "name", "description"),
    [
        ({"name": "In the file", "rules": [EMAIL]}, ["--preset-name", "Option"], "Option", "Loaded from rules.yaml"),
        ([EMAIL], ["--preset-name", "Option"], "Option", "Loaded from rules.yaml"),
        ({"name": "In the file", "rules": [EMAIL]}, [], "In the file", "Loaded from rules.yaml"),
        ({"description": "Our own rules", "rules": [EMAIL]}, [], "rules", "Our own rules"),
        ({"preset_type": "finance", "rules": [EMAIL]}, [], "rules", "Loaded from rules.yaml"),  # an earlier key
    ],
)
def test_anon_load_yaml_names_and_describes_the_preset(tmp_path, content, options, name, description):
    call_command("anon_load_yaml", write_yaml(tmp_path / "rules.yaml", content), *options, stdout=StringIO())

    preset = MaskingPreset.objects.get()
    assert (preset.name, preset.description) == (name, description)
    assert preset.rules.count() == 1


@pytest.mark.django_db
def test_anon_load_yaml_nonexistent_file():
    """The name can be a misspelled preset too"""
    with pytest.raises(CommandError, match="File not found.*Available presets: .*healthcare"):
        call_command("anon_load_yaml", "helthcare")


@pytest.mark.django_db
def test_anon_load_yaml_preset_name(tmp_path, monkeypatch):
    """Test loading using preset name from built-in presets, also next to an app with that name"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "django_auth").mkdir()

    output = call_command_with_output("anon_load_yaml", "django_auth")

    assert "Loading rules from:" in output
    assert "django_auth" in output
    # Should create rules from the preset
    assert MaskingRule.objects.count() > 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("content", "error"),
    [
        ("", "YAML file is empty"),
        ("invalid: yaml: syntax: [", "Invalid YAML syntax"),
        ("just text", "a list of rules or a preset"),
        ("name: A preset without rules", "a list of rules or a preset"),
        ("rules: auth_user.email", "a list of rules or a preset"),
        ("- auth_user.email", "Rule 1: Not a rule: 'auth_user.email'"),
        ("- {table: auth_user, column: email}", "Rule 1: Missing required fields"),
        ("- {table: '', column: email, function: anon.fake_email()}", "Rule 1: Missing required fields"),
        ("- {table: 2024, column: email, function: anon.fake_email()}", "such as 2024 or no, needs quotes"),
        ("- {table: auth_user, column: 2024, function: anon.fake_email()}", "such as 2024 or no, needs quotes"),
        ("- {table: auth_user, column: [email, password], function: anon.fake_email()}", "needs quotes"),
        ("- table: auth_user\n  column: email\n\n  table: auth_user\n  column: password", "Is a dash missing"),
        ("- {table: auth_user, column: email, function: 5}", "Rule 1: Invalid function syntax: 5"),
        ("- {table: auth_user, column: email, function: anon.fake_email(), enabled: maybe}", "“maybe” value must be"),
    ],
)
def test_anon_load_yaml_refuses_a_file_it_cannot_load(tmp_path, content, error):
    yaml_file = tmp_path / "rules.yaml"
    yaml_file.write_text(content)
    out = StringIO()

    with pytest.raises(CommandError, match="Failed to load YAML") as raised:
        call_command("anon_load_yaml", str(yaml_file), stdout=out)

    assert error in out.getvalue() + str(raised.value)
    assert not MaskingRule.objects.exists()
    assert not MaskingLog.objects.get(operation="load_yaml").success


@pytest.mark.django_db
def test_anon_load_yaml_dry_run(tmp_path):
    """Test loading YAML with --dry-run flag"""
    output = call_command_with_output("anon_load_yaml", write_yaml(tmp_path / "rules.yaml", [EMAIL]), "--dry-run")

    assert "DRY RUN SUMMARY" in output
    assert "Would load 1 rules:\n  ✅ auth_user.email -> anon.fake_email()" in output
    assert not MaskingRule.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(("enabled", "counts"), [("True", "1 enabled, 0 disabled"), ("0", "0 enabled, 1 disabled")])
def test_anon_load_yaml_reads_a_quoted_boolean(tmp_path, enabled, counts):
    yaml_file = write_yaml(tmp_path / "rules.yaml", [{**EMAIL, "enabled": enabled}])

    assert f"Loaded 1 rules: {counts}" in call_command_with_output("anon_load_yaml", yaml_file)


@pytest.mark.django_db
def test_anon_load_yaml_leaves_existing_rules_alone_unless_told_to_overwrite(tmp_path):
    baker.make(MaskingRule, table_name="auth_user", column_name="email", function_expr="anon.random_string(5)")
    other = baker.make(MaskingRule, table_name="auth_user", column_name="last_name")
    before = list(MaskingRule.objects.values())
    yaml_file = write_yaml(tmp_path / "rules.yaml", [EMAIL])

    dry_run = call_command_with_output("anon_load_yaml", yaml_file, "--dry-run")
    assert "Skipped 1 existing rules" in dry_run
    assert "Would load 0 rules" in dry_run
    dry_run = call_command_with_output("anon_load_yaml", yaml_file, "--dry-run", "--overwrite")
    assert "Would load 1 rules:\n  ✅ auth_user.email -> anon.fake_email()" in dry_run

    assert "Skipped 1 existing rules" in call_command_with_output("anon_load_yaml", yaml_file)
    assert list(MaskingRule.objects.values()) == before
    assert not MaskingPreset.objects.get(name="rules").rules.exists()

    assert "Updated 1 existing rules" in call_command_with_output("anon_load_yaml", yaml_file, "--overwrite")
    assert MaskingRule.objects.get(column_name="email").function_expr == "anon.fake_email()"
    assert MaskingRule.objects.get(column_name="last_name") == other
    assert MaskingPreset.objects.get(name="rules").rules.count() == 1

    loads = MaskingLog.objects.filter(operation="load_yaml", success=True).order_by("pk")
    assert [log.details["rules_loaded"] for log in loads] == [0, 1]


@pytest.mark.django_db
def test_anon_load_yaml_disable_existing(tmp_path):
    """Test loading YAML with --disable-existing flag"""
    baker.make(MaskingRule, table_name="auth_user", column_name="first_name", enabled=True)
    baker.make(MaskingRule, table_name="auth_group", column_name="name", enabled=True)

    call_command_with_output("anon_load_yaml", write_yaml(tmp_path / "rules.yaml", [EMAIL]), "--disable-existing")

    # Only the rules for the tables being loaded are disabled
    assert not MaskingRule.objects.get(column_name="first_name").enabled
    assert MaskingRule.objects.get(table_name="auth_group").enabled


# anon_drop command tests
@pytest.mark.django_db
def test_anon_drop_force_does_not_confirm():
    """--force is not a confirmation flag (argparse expands it to Django's --force-color)"""
    with pytest.raises(CommandError, match="Use --confirm to proceed"):
        call_command("anon_drop", "--force")


@pytest.mark.django_db
def test_anon_drop_without_labels():
    """Dropping everything leaves no masked columns behind"""
    baker.make(MaskingRule, table_name="auth_user", column_name="email", function_expr="anon.fake_email()")

    output = call_command_with_output("anon_drop", "--confirm")

    assert "Nothing to remove" in output
    assert masked_columns() == []
    assert MaskingRule.objects.exists()  # the rules only go with --remove-data
    assert MaskingLog.objects.get(operation="drop").success is True


@pytest.mark.django_db
def test_anon_drop_column_requires_table():
    """Test drop command with --column but no --table raises error"""
    with pytest.raises(CommandError, match="--column requires --table to be specified"):
        call_command("anon_drop", "--column", "email", "--confirm")


@pytest.mark.django_db
def test_anon_drop_remove_data():
    """The dry run lists what the real run removes"""
    baker.make(MaskingPreset, name="test_preset").rules.add(
        baker.make(MaskingRule, table_name="auth_user", column_name="email")
    )
    baker.make(MaskedRole, role_name="test_role")

    dry_run = call_command_with_output("anon_drop", "--remove-data", "--dry-run")

    for expected in (
        "1 masking rules\n  - auth_user.email",
        "1 presets\n  - test_preset",
        "1 masked roles\n  - test_role",
    ):
        assert f"Would remove {expected}" in dry_run
    assert MaskingRule.objects.exists() and MaskingPreset.objects.exists() and MaskedRole.objects.exists()

    call_command_with_output("anon_drop", "--remove-data", "--confirm")

    assert not (MaskingRule.objects.exists() or MaskingPreset.objects.exists() or MaskedRole.objects.exists())
    details = MaskingLog.objects.get(operation="drop").details
    assert (details["rules_removed"], details["presets_removed"], details["roles_removed"]) == (1, 1, 1)


@pytest.mark.django_db
def test_anon_drop_remove_data_for_one_table_keeps_other_data():
    """With --table, --remove-data removes that table's rules and leaves roles and presets alone"""
    baker.make(MaskingRule, table_name="auth_user", column_name="email")
    other_column = baker.make(MaskingRule, table_name="auth_user", column_name="last_name")
    other_rule = baker.make(MaskingRule, table_name="auth_group", column_name="name")
    preset = baker.make(MaskingPreset, name="empty_preset")
    role = baker.make(MaskedRole, role_name="test_role")

    call_command_with_output("anon_drop", "--table", "auth_user", "--column", "email", "--remove-data", "--confirm")
    assert set(MaskingRule.objects.all()) == {other_column, other_rule}

    call_command_with_output("anon_drop", "--table", "auth_user", "--remove-data", "--confirm")
    assert MaskingRule.objects.get() == other_rule
    assert MaskingPreset.objects.filter(id=preset.id).exists()
    assert MaskedRole.objects.filter(id=role.id).exists()


@pytest.mark.django_db
def test_anon_drop_remove_extension():
    """--remove-extension drops the extension (rolled back with the test transaction)"""
    with connection.cursor() as cursor:
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN auth_user.email IS 'NOT MASKED'")
    call_command_with_output("anon_drop", "--remove-extension", "--dry-run")
    assert validate_anon_extension()

    output = call_command_with_output("anon_drop", "--remove-extension", "--confirm")

    assert masked_columns() == []  # pg_dump writes every label, and a server without the extension refuses it
    assert "Removed PostgreSQL Anonymizer extension" in output
    assert "Nothing to remove" not in output
    assert validate_anon_extension() is False


@pytest.mark.django_db
def test_anon_drop_remove_extension_keeps_objects_that_depend_on_it():
    """CASCADE would drop a view built on an anon function without saying so"""
    with connection.cursor() as cursor:
        cursor.execute("CREATE VIEW masked_emails AS SELECT anon.partial_email(email) AS email FROM auth_user")

    with pytest.raises(CommandError, match="view masked_emails depends on"):
        call_command("anon_drop", "--remove-extension", "--confirm", stdout=StringIO())

    assert validate_anon_extension()
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM masked_emails")


@pytest.mark.django_db
def test_anon_drop_specific_table():
    """Test drop command with specific table"""
    apply_rules(
        [MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")]
    )

    output = call_command_with_output("anon_drop", "--table", "auth_user", "--confirm")

    assert "Removed 1 labels, 0 rules, 0 presets, 0 roles" in output
    assert ("public.auth_user", "email") not in masked_columns()


@pytest.mark.django_db
def test_anon_drop_specific_column():
    """Test drop command with specific table and column"""
    apply_rules(
        [
            MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()"),
            MaskingRule.objects.create(
                table_name="auth_user", column_name="last_name", function_expr="anon.fake_last_name()"
            ),
        ]
    )

    call_command_with_output("anon_drop", "--table", "auth_user", "--column", "email", "--confirm")

    assert ("public.auth_user", "email") not in masked_columns()
    assert ("public.auth_user", "last_name") in masked_columns()


@pytest.mark.django_db
def test_anon_drop_dry_run():
    """Test drop command with --dry-run flag"""
    apply_rules(
        [MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")]
    )

    output = call_command_with_output("anon_drop", "--table", "auth_user", "--dry-run")

    assert "Dry run: nothing was changed" in output
    assert "Would remove: public.auth_user.email" in output
    assert "Nothing to remove" not in output
    assert ("public.auth_user", "email") in masked_columns()
    assert not MaskingLog.objects.filter(operation="drop").exists()  # nothing was dropped


@pytest.mark.django_db
def test_anon_drop_with_errors():
    """A label that can't be removed fails the command, so a script notices"""
    out = StringIO()

    with pytest.raises(CommandError, match="1 labels could not be removed"):
        call_command("anon_drop", "--table", "auth_user", "--column", "no_such_column", stdout=out)

    assert "Failed to remove label auth_user.no_such_column" in out.getvalue()
    log = MaskingLog.objects.get(operation="drop")
    assert not log.success
    assert log.details["errors"] == 1


@pytest.mark.django_db
def test_anon_drop_fails_for_a_misspelled_table():
    """Otherwise the run looks like a success while the table keeps its masks"""
    for options in ([], ["--column", "email"], ["--dry-run"]):
        with pytest.raises(CommandError, match="no table and no rule has the name 'auth_usr'"):
            call_command("anon_drop", "--table", "auth_usr", *options, stdout=StringIO())

    logs = MaskingLog.objects.filter(operation="drop", success=False)
    assert [log.details["table_filter"] for log in logs] == ["auth_usr"] * 2  # the dry run is not logged

    baker.make(MaskingRule, table_name="auth_usr", column_name="email")  # the table of this rule was dropped or renamed
    call_command("anon_drop", "--table", "auth_usr", "--remove-data", "--confirm", stdout=StringIO())
    assert not MaskingRule.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("options", [["--table", "", "--confirm"], ["--table", "auth_user", "--column", ""]])
def test_anon_drop_refuses_an_empty_name(options):
    """It comes from a variable that a script did not set, and the command would unmask every table or column"""
    with pytest.raises(CommandError, match="need a name"):
        call_command("anon_drop", *options, stdout=StringIO())


@pytest.mark.django_db
@pytest.mark.parametrize(
    "options", [[], ["--table", "auth_user", "--remove-extension"], ["--table", "auth_user", "--remove-data"]]
)
def test_anon_drop_requires_confirmation_for_dangerous_ops(options):
    with pytest.raises(CommandError, match="This action requires confirmation"):
        call_command("anon_drop", *options, stdout=StringIO())


@pytest.mark.django_db
def test_anon_drop_removes_masks_that_outlived_the_extension():
    """DROP EXTENSION keeps the labels, and they mask again once the extension is back"""
    apply_rules(
        [MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")]
    )
    with connection.cursor() as cursor:
        cursor.execute("DROP EXTENSION anon")

    call_command_with_output("anon_drop", "--confirm")

    assert masked_columns() == []


@pytest.mark.django_db
def test_anon_drop_single_table_needs_no_confirmation():
    """Removing one table's labels is limited in scope, so it runs without --confirm"""
    output = call_command_with_output("anon_drop", "--table", "auth_user")

    assert "Nothing to remove" in output


# anon_dump command tests
@pytest.mark.django_db
def test_anon_dump_refuses_without_enabled_rules(tmp_path):
    baker.make(MaskingRule, table_name="auth_user", column_name="email", enabled=False)

    with pytest.raises(CommandError, match="No enabled masking rules: the dump would contain real data"):
        call_command("anon_dump", str(tmp_path / "dump.sql"), stdout=StringIO())

    assert not (tmp_path / "dump.sql").exists()
    assert "No enabled masking rules" in MaskingLog.objects.get(operation="dump").error_message


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("arguments", "error"),
    [(["dump.sql", "--format=custom"], "only support 'plain' format"), (["-"], "cannot write to standard output")],
)
def test_anon_dump_refuses_a_format_or_file_it_cannot_write(arguments, error):
    with pytest.raises(CommandError, match=error):
        call_command("anon_dump", *arguments)


# anon_fix_permissions command tests
@pytest.mark.django_db
def test_anon_fix_permissions_sets_up_every_recorded_role():
    with pytest.raises(CommandError, match="No masked role is recorded in Django"):
        call_command("anon_fix_permissions", "--all", stdout=StringIO())
    for name in ("test_role_1", "test_role_2"):
        MaskedRole.objects.create(role_name=name)
    # Without a role, or with an empty one from an unset variable, it must not set up every role
    for options in ([], ["--role", ""]):
        with pytest.raises(CommandError, match="Please specify --role <name> or --all"):
            call_command("anon_fix_permissions", *options)
    assert not MaskedRole.objects.filter(is_applied=True).exists()

    assert "Set up 2/2 roles" in call_command_with_output("anon_fix_permissions", "--all")

    assert MaskedRole.objects.filter(is_applied=True).count() == 2


@pytest.mark.django_db
def test_anon_fix_permissions_says_when_a_role_is_new():
    """A misspelled name creates a role that can read every table"""
    first, second = (call_command_with_output("anon_fix_permissions", "--role", "test_new_role") for _ in range(2))

    assert "Created the role test_new_role" in first
    assert "Fixed permissions" not in first
    assert "Fixed permissions for test_new_role" in second


@pytest.mark.django_db
def test_anon_fix_permissions_fails_for_a_role_it_cannot_set_up():
    """Exits non-zero so deploy scripts stop: the connected user can never become a masked role"""
    with connection.cursor() as cursor:
        cursor.execute("SELECT session_user")
        session_user = cursor.fetchone()[0]

    with pytest.raises(CommandError, match=session_user):
        call_command("anon_fix_permissions", "--role", session_user, stdout=StringIO())

    # The other roles are still set up
    MaskedRole.objects.create(role_name=session_user)
    MaskedRole.objects.create(role_name="test_role")
    with pytest.raises(CommandError, match=f"1/2 roles: {session_user}"):
        call_command("anon_fix_permissions", "--all", stdout=StringIO())
    assert MaskedRole.objects.get(role_name="test_role").is_applied


@pytest.mark.django_db
def test_masked_role_record_management():
    """Setting up the same masked role twice keeps a single tracking record"""
    from django_postgres_anon.utils import create_masked_role

    assert create_masked_role("test_tracked_role")
    assert create_masked_role("test_tracked_role")

    assert MaskedRole.objects.filter(role_name="test_tracked_role", is_applied=True).count() == 1


@pytest.mark.django_db
def test_anon_apply_dry_run_prints_sql_without_applying():
    rule = MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")

    output = call_command_with_output("anon_apply", "--dry-run")

    assert 'Would apply: SECURITY LABEL FOR anon ON COLUMN "auth_user"."email"' in output
    rule.refresh_from_db()
    assert rule.applied_at is None


@pytest.mark.django_db
def test_failed_dry_runs_are_not_logged(tmp_path):
    (tmp_path / "rules.yaml").write_text("- table: auth_user\n")  # no column or function

    for command in (["anon_load_yaml", str(tmp_path / "rules.yaml")], ["anon_drop", "--table", "a.b.c.d"]):
        with pytest.raises(CommandError):
            call_command(*command, "--dry-run", stdout=StringIO())

    assert not MaskingLog.objects.exists()


@pytest.mark.django_db
def test_anon_dump_stops_and_logs_a_failure_when_a_rule_cannot_be_applied(tmp_path):
    """The column would hold real data in the dump"""
    baker.make(MaskingRule, table_name="missing_table", column_name="email", function_expr="anon.fake_email()")

    with pytest.raises(CommandError, match="Failed to apply masking rules"):
        call_command("anon_dump", str(tmp_path / "dump.sql"), stdout=StringIO())

    assert not (tmp_path / "dump.sql").exists()
    log = MaskingLog.objects.get(operation="dump")
    assert not log.success
    assert "missing_table" in log.error_message
    assert log.details["output_file"] == str(tmp_path / "dump.sql")


@pytest.mark.django_db(transaction=True)
def test_anon_dump_logs_pg_dump_failure(tmp_path):
    MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")

    try:
        with pytest.raises(CommandError, match="pg_dump failed: .*could not open output file"):
            call_command("anon_dump", str(tmp_path / "missing" / "dump.sql"), stdout=StringIO())
    finally:
        call_command("anon_drop", "--table", "auth_user", stdout=StringIO())

    log = MaskingLog.objects.get(operation="dump")
    assert not log.success
    assert "could not open output file" in log.error_message


@pytest.mark.django_db
def test_anon_load_yaml_disable_existing_keeps_columns_being_loaded(tmp_path):
    """--disable-existing must not disable a rule that the file is loading for the same column"""
    email = MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")

    call_command_with_output("anon_load_yaml", write_yaml(tmp_path / "rules.yaml", [EMAIL]), "--disable-existing")

    email.refresh_from_db()
    assert email.enabled


@pytest.mark.django_db
def test_anon_load_yaml_skips_what_another_load_of_the_file_has_just_saved(tmp_path):
    """The second of two loads waits for the unique name of the preset until the first one has saved its rules"""

    def first_load(**kwargs):
        baker.make(MaskingRule, table_name="auth_user", column_name="email", function_expr="anon.fake_email()")

    post_save.connect(first_load, sender=MaskingPreset)
    try:
        output = call_command_with_output("anon_load_yaml", write_yaml(tmp_path / "rules.yaml", [EMAIL]))
    finally:
        post_save.disconnect(first_load, sender=MaskingPreset)

    assert "Skipped 1 existing rules" in output


@pytest.mark.django_db
def test_anon_load_yaml_overwrite_unmarks_rules_whose_function_changed(tmp_path):
    email = MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    name = MaskingRule.objects.create(
        table_name="auth_user", column_name="first_name", function_expr="anon.fake_first_name()"
    )
    _applied, errors = apply_rules([email, name])
    assert errors == []
    yaml_file = write_yaml(
        tmp_path / "rules.yaml",
        [
            {"table": "auth_user", "column": "email", "function": "anon.partial({col}, 1, '***', 1)"},
            {"table": "auth_user", "column": "first_name", "function": "anon.fake_first_name()"},
        ],
    )

    call_command_with_output("anon_load_yaml", yaml_file, "--overwrite")

    email.refresh_from_db()
    name.refresh_from_db()
    assert email.applied_at is None
    assert name.applied_at is not None


@pytest.mark.django_db
def test_anon_load_yaml_dry_run_counts_the_rules_disable_existing_disables(tmp_path):
    """Already disabled rules and rules for the columns being loaded are not counted"""
    MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    MaskingRule.objects.create(table_name="auth_user", column_name="first_name", function_expr="anon.fake_first_name()")
    MaskingRule.objects.create(
        table_name="auth_user", column_name="last_name", function_expr="anon.fake_last_name()", enabled=False
    )
    yaml_file = write_yaml(tmp_path / "rules.yaml", [EMAIL])

    dry_run = call_command_with_output("anon_load_yaml", yaml_file, "--disable-existing", "--dry-run")
    real_run = call_command_with_output("anon_load_yaml", yaml_file, "--disable-existing")

    assert "Would disable 1 existing rules: auth_user.first_name" in dry_run
    assert "Disabled 1 existing rules" in real_run


@pytest.mark.django_db
def test_anon_load_yaml_ignores_keys_from_earlier_versions(tmp_path):
    """Files exported before depends_on_unique and performance_heavy were removed still load"""
    rule = {**EMAIL, "depends_on_unique": True, "performance_heavy": False}

    call_command_with_output("anon_load_yaml", write_yaml(tmp_path / "rules.yaml", [rule]))

    assert MaskingRule.objects.filter(table_name="auth_user", column_name="email").exists()


@pytest.mark.django_db
def test_anon_load_yaml_follows_validate_functions_setting(tmp_path, settings):
    yaml_file = write_yaml(tmp_path / "rules.yaml", [{**EMAIL, "function": "custom_mask(email)"}])

    with pytest.raises(CommandError, match="validation errors"):
        call_command_with_output("anon_load_yaml", yaml_file)

    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "VALIDATE_FUNCTIONS": False}
    call_command_with_output("anon_load_yaml", yaml_file)
    assert MaskingRule.objects.filter(function_expr="custom_mask(email)").exists()
