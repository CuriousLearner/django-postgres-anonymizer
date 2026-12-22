"""Behavior-focused tests for all management commands"""

import subprocess
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections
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


def masked_columns():
    """(schema.table, column) pairs that currently have an anon column label"""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT n.nspname || '.' || c.relname, a.attname
            FROM pg_seclabel l
            JOIN pg_class c ON c.oid = l.objoid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = l.objoid AND a.attnum = l.objsubid
            WHERE l.provider = 'anon' AND l.classoid = 'pg_class'::regclass AND l.objsubid > 0
            """
        )
        return cursor.fetchall()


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
    assert MaskingLog.objects.get(operation="apply").success is False


@pytest.mark.django_db
def test_anon_apply_no_rules():
    """Test apply command when no enabled rules exist"""
    baker.make(MaskingRule, enabled=False)

    assert "No enabled rules found" in call_command_with_output("anon_apply")


# anon_status command tests
@pytest.mark.django_db
def test_anon_status_command():
    """Status shows the extension and rule counts"""
    baker.make(MaskingRule, enabled=True, table_name="auth_user", column_name="email")
    baker.make(MaskingRule, enabled=False, table_name="auth_user", column_name="first_name")

    output = call_command_with_output("anon_status")

    assert "Extension: ✅ Installed" in output
    assert "Total rules: 2" in output
    assert "Enabled rules: 1" in output
    assert "auth_user: 1 rules" in output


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
    """Validation with no rules warns but succeeds"""
    output = call_command_with_output("anon_validate")

    assert "No rules found" in output
    assert "VALIDATION SUMMARY" in output


@pytest.mark.django_db
def test_anon_validate_with_rules():
    """Valid rules on existing columns pass validation"""
    baker.make(MaskingRule, table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    baker.make(MaskingRule, table_name="auth_user", column_name="first_name", function_expr="anon.fake_first_name()")

    output = call_command_with_output("anon_validate")

    assert "Validating auth_user.email" in output
    assert "All validations passed" in output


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
    """Having no rules to validate is a warning, which only --strict treats as a failure"""
    call_command("anon_validate", stdout=StringIO())

    with pytest.raises(CommandError, match="^Validation failed in strict mode due to warnings$"):
        call_command("anon_validate", "--strict", stdout=StringIO())

    log = MaskingLog.objects.filter(operation="validate").first()  # newest first
    assert not log.success
    assert log.details["warnings"] == 1


# anon_load_yaml command tests
@pytest.mark.django_db
def test_anon_load_yaml_simple_format():
    """Test loading YAML in simple format"""
    yaml_data = [
        {"table": "auth_user", "column": "email", "function": "anon.fake_email()", "enabled": True},
        {"table": "auth_user", "column": "first_name", "function": "anon.fake_first_name()", "enabled": True},
    ]

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml.dump(yaml_data, f)
        yaml_file = f.name

    try:
        output = call_command_with_output("anon_load_yaml", yaml_file)

        assert MaskingRule.objects.count() == 2
        assert MaskingRule.objects.filter(table_name="auth_user", column_name="email").exists()
        assert MaskingRule.objects.filter(table_name="auth_user", column_name="first_name").exists()
        assert "Created 2 new rules" in output

    finally:
        Path(yaml_file).unlink()


@pytest.mark.django_db
def test_anon_load_yaml_full_format():
    """Test loading YAML in full format with presets"""
    yaml_data = {
        "name": "Test Preset",
        "description": "Test preset for YAML loading",
        "rules": [
            {
                "table_name": "auth_user",
                "column_name": "email",
                "function_expr": "anon.fake_email()",
                "enabled": True,
                "notes": "Test email anonymization",
            }
        ],
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml.dump(yaml_data, f)
        yaml_file = f.name

    try:
        output = call_command_with_output("anon_load_yaml", yaml_file)

        assert MaskingPreset.objects.count() == 1
        preset = MaskingPreset.objects.first()
        assert preset.name == "Test Preset"
        assert preset.rules.count() == 1
        assert "Created preset: Test Preset" in output

    finally:
        Path(yaml_file).unlink()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("in_file", "options", "name", "description"),
    [
        ({"name": "From the file"}, ["--preset-name", "From the option"], "From the option", "Loaded from rules.yaml"),
        ({"name": "From the file"}, [], "From the file", "Loaded from rules.yaml"),
        ({"description": "Our own rules"}, [], "rules", "Our own rules"),
        ({"preset_type": "finance"}, [], "rules", "Loaded from rules.yaml"),  # a key of earlier releases
    ],
)
def test_anon_load_yaml_names_and_describes_the_preset(tmp_path, in_file, options, name, description):
    rule = {"table": "auth_user", "column": "email", "function": "anon.fake_email()"}
    yaml_file = write_yaml(tmp_path / "rules.yaml", {**in_file, "rules": [rule]})

    call_command("anon_load_yaml", yaml_file, *options, stdout=StringIO())

    preset = MaskingPreset.objects.get()
    assert (preset.name, preset.description) == (name, description)


@pytest.mark.django_db
def test_anon_load_yaml_nonexistent_file():
    """Test loading from nonexistent file"""
    with pytest.raises(CommandError, match="File not found"):
        call_command("anon_load_yaml", "/nonexistent/file.yaml")


@pytest.mark.django_db
def test_anon_load_yaml_preset_name():
    """Test loading using preset name from built-in presets"""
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
def test_anon_load_yaml_dry_run():
    """Test loading YAML with --dry-run flag"""
    yaml_data = [
        {"table": "auth_user", "column": "email", "function": "anon.fake_email()", "enabled": True},
    ]

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml_file = f.name
        yaml.dump(yaml_data, f)

    try:
        output = call_command_with_output("anon_load_yaml", yaml_file, "--dry-run")

        assert "DRY RUN" in output
        assert "Would create" in output or "Would load" in output
        # Should not actually create rules
        assert MaskingRule.objects.count() == 0
    finally:
        Path(yaml_file).unlink()


@pytest.mark.django_db
def test_anon_load_yaml_without_options_changes_no_existing_rule(tmp_path):
    rules = [baker.make(MaskingRule, table_name="auth_user", column_name=name) for name in ("email", "last_name")]
    path = tmp_path / "rules.yaml"
    path.write_text("- {table: auth_user, column: email, function: anon.dummy_email(), enabled: false}")

    call_command_with_output("anon_load_yaml", str(path))

    for rule in rules:
        assert MaskingRule.objects.filter(pk=rule.pk, function_expr=rule.function_expr, enabled=True).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(("enabled", "counts"), [("'True'", "1 enabled, 0 disabled"), ("'0'", "0 enabled, 1 disabled")])
def test_anon_load_yaml_reads_a_quoted_boolean(tmp_path, enabled, counts):
    path = tmp_path / "rules.yaml"
    path.write_text(f"- {{table: auth_user, column: email, function: anon.fake_email(), enabled: {enabled}}}")

    assert f"Loaded 1 rules: {counts}" in call_command_with_output("anon_load_yaml", str(path))


@pytest.mark.django_db
def test_anon_load_yaml_overwrite_existing():
    """Test loading YAML with --overwrite flag"""
    # Create existing rule
    baker.make(MaskingRule, table_name="auth_user", column_name="email", function_expr="anon.random_string()")

    yaml_data = [
        {"table": "auth_user", "column": "email", "function": "anon.fake_email()", "enabled": True},
    ]

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml_file = f.name
        yaml.dump(yaml_data, f)

    try:
        output = call_command_with_output("anon_load_yaml", yaml_file, "--overwrite")

        assert "Loading rules from:" in output
        # Should have updated the rule
        updated_rule = MaskingRule.objects.get(table_name="auth_user", column_name="email")
        assert updated_rule.function_expr == "anon.fake_email()"
    finally:
        Path(yaml_file).unlink()


@pytest.mark.django_db
def test_anon_load_yaml_disable_existing():
    """Test loading YAML with --disable-existing flag"""
    # Create existing enabled rule
    existing_rule = baker.make(MaskingRule, table_name="auth_user", column_name="first_name", enabled=True)

    yaml_data = [
        {"table": "auth_user", "column": "email", "function": "anon.fake_email()", "enabled": True},
    ]

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml_file = f.name
        yaml.dump(yaml_data, f)

    try:
        output = call_command_with_output("anon_load_yaml", yaml_file, "--disable-existing")

        assert "Loading rules from:" in output
        # Should have disabled existing rule for same table
        existing_rule.refresh_from_db()
        assert not existing_rule.enabled
    finally:
        Path(yaml_file).unlink()


@pytest.mark.django_db
def test_anon_load_yaml_with_preset_name_option():
    """Test loading YAML with custom preset name"""
    yaml_data = [
        {"table": "auth_user", "column": "email", "function": "anon.fake_email()", "enabled": True},
    ]

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml_file = f.name
        yaml.dump(yaml_data, f)

    try:
        output = call_command_with_output("anon_load_yaml", yaml_file, "--preset-name", "Custom Test Preset")

        assert "Loading rules from:" in output
        # Should create preset with custom name
        preset = MaskingPreset.objects.get(name="Custom Test Preset")
        assert preset.rules.count() == 1
    finally:
        Path(yaml_file).unlink()


# anon_drop command tests
@pytest.mark.django_db
def test_anon_drop_success():
    """Test successful dropping of anonymization rules"""
    baker.make(MaskingRule, table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    baker.make(MaskingRule, table_name="auth_user", column_name="first_name", function_expr="anon.fake_first_name()")

    output = call_command_with_output("anon_drop", "--confirm")

    assert "Starting anonymization removal" in output
    assert MaskingLog.objects.get(operation="drop").success is True


@pytest.mark.django_db
def test_anon_drop_without_confirmation():
    """Test drop command without confirmation"""
    baker.make(MaskingRule, table_name="auth_user", column_name="email", function_expr="anon.fake_email()")

    with pytest.raises(CommandError, match="This action requires confirmation"):
        call_command("anon_drop")


@pytest.mark.django_db
def test_anon_drop_force_does_not_confirm():
    """--force is not a confirmation flag (argparse expands it to Django's --force-color)"""
    with pytest.raises(CommandError, match="Use --confirm to proceed"):
        call_command("anon_drop", "--force")


@pytest.mark.django_db
def test_anon_drop_no_rules():
    """Dropping everything leaves no masked columns behind"""
    output = call_command_with_output("anon_drop", "--confirm")

    assert "Nothing to remove" in output
    assert masked_columns() == []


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
    call_command_with_output("anon_drop", "--remove-extension", "--dry-run")
    assert validate_anon_extension()

    output = call_command_with_output("anon_drop", "--remove-extension", "--confirm")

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
        call_command("anon_drop", "--table", "no_such_table", "--column", "x", stdout=out)

    assert "Failed to remove label no_such_table.x" in out.getvalue()
    log = MaskingLog.objects.get(operation="drop")
    assert not log.success
    assert log.details["errors"] == 1


@pytest.mark.django_db
@pytest.mark.parametrize("table", [[], ["--table", "auth_user"]])
@pytest.mark.parametrize("option", ["--remove-extension", "--remove-data"])
def test_anon_drop_requires_confirmation_for_dangerous_ops(table, option):
    with pytest.raises(CommandError, match="This action requires confirmation"):
        call_command("anon_drop", *table, option, stdout=StringIO())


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
def test_anon_dump_handles_errors_gracefully():
    """An unwritable output path fails the dump with pg_dump's error"""
    baker.make(
        MaskingRule, enabled=True, table_name="auth_user", column_name="email", function_expr="anon.fake_email()"
    )

    with pytest.raises(CommandError, match="pg_dump failed"):
        call_command("anon_dump", "/nonexistent/directory/dump.sql", stdout=StringIO())


@pytest.mark.django_db
def test_anon_dump_invalid_format(tmp_path):
    """Test anon_dump fails with unsupported format"""
    with pytest.raises(CommandError, match="only support 'plain' format"):
        call_command("anon_dump", str(tmp_path / "dump.sql"), "--format=custom")


@pytest.mark.django_db
def test_anon_dump_connects_with_django_settings(tmp_path):
    """pg_dump connects as Django does: SSL OPTIONS apply, and an empty HOST is left to libpq (the Unix socket)"""
    MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    options = {"sslmode": "verify-full", "sslrootcert": "/path/root.crt"}

    with (
        patch.dict(connection.settings_dict, {"HOST": "", "OPTIONS": options}),
        patch("django_postgres_anon.management.commands.anon_dump.subprocess.run") as run,
    ):
        run.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        call_command_with_output("anon_dump", str(tmp_path / "dump.sql"))

    cmd, env = run.call_args.args[0], run.call_args.kwargs["env"]
    assert [arg for arg in cmd if arg == "-h" or arg.startswith("--host")] == []
    assert cmd[-1] == connection.settings_dict["NAME"]
    assert env["PGSSLMODE"] == "verify-full"
    assert env["PGSSLROOTCERT"] == "/path/root.crt"


# Test using fixtures from conftest.py
@pytest.mark.django_db
def test_commands_with_fixtures(sample_masking_rule):
    """Test commands using fixtures from conftest.py"""
    assert sample_masking_rule.table_name == "auth_user"
    assert sample_masking_rule.column_name == "email"

    assert "Extension: ✅ Installed" in call_command_with_output("anon_status")


@pytest.mark.django_db
def test_command_error_handling():
    """Missing required arguments are reported as command errors"""
    with pytest.raises(CommandError):
        call_command("anon_load_yaml")


@pytest.mark.django_db
def test_anon_fix_permissions_command():
    """Test anon_fix_permissions management command"""
    from unittest.mock import MagicMock, patch

    from django_postgres_anon.models import MaskedRole

    # Without a role, or with an empty one from an unset variable, it must not set up every role
    for options in ([], ["--role", ""]):
        with pytest.raises(CommandError, match="Please specify --role <name> or --all"):
            call_command("anon_fix_permissions", *options)

    # Test with --role option
    with patch("django_postgres_anon.management.commands.anon_fix_permissions.create_masked_role") as mock_create:
        mock_create.return_value = True
        with patch("sys.stdout", new_callable=MagicMock):
            call_command("anon_fix_permissions", "--role", "test_role")
            mock_create.assert_called_once_with("test_role")

    # Test with --all option when no roles exist
    MaskedRole.objects.all().delete()
    with patch("sys.stdout", new_callable=MagicMock) as mock_stdout:
        call_command("anon_fix_permissions", "--all")
        # Should show warning about no roles
        output = str(mock_stdout.write.call_args_list)
        assert "No roles found" in output or "no roles" in output.lower()

    # Test with --all option when roles exist
    MaskedRole.objects.create(role_name="test_role_1")
    MaskedRole.objects.create(role_name="test_role_2")
    MaskedRole.objects.create(role_name="test_role_3")

    with patch("django_postgres_anon.management.commands.anon_fix_permissions.create_masked_role") as mock_create:
        mock_create.return_value = True
        with patch("sys.stdout", new_callable=MagicMock) as mock_stdout:
            call_command("anon_fix_permissions", "--all")
            output = str(mock_stdout.write.call_args_list)
            assert "Fixed permissions for 3/3 roles" in output

    # A failing role still lets the others be fixed, then fails the command
    with patch("django_postgres_anon.management.commands.anon_fix_permissions.create_masked_role") as mock_create:
        mock_create.side_effect = [True, False, True]
        with patch("sys.stdout", new_callable=MagicMock), pytest.raises(CommandError, match="1/3 roles"):
            call_command("anon_fix_permissions", "--all")
        assert mock_create.call_count == 3

    # Clean up
    MaskedRole.objects.all().delete()


@pytest.mark.django_db
def test_anon_fix_permissions_fails_for_role_it_cannot_set_up():
    """Exits non-zero so deploy scripts stop: the connected user can never become a masked role"""
    with connection.cursor() as cursor:
        cursor.execute("SELECT session_user")
        session_user = cursor.fetchone()[0]

    with pytest.raises(CommandError, match=session_user):
        call_command("anon_fix_permissions", "--role", session_user, stdout=StringIO())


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
    # Without a mask in the database, anon_drop has no reason to look the bad table name up
    apply_rules(
        [MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")]
    )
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


@pytest.mark.django_db
def test_anon_dump_logs_pg_dump_failure(tmp_path):
    MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")

    with pytest.raises(CommandError, match="pg_dump failed"):
        call_command_with_output("anon_dump", str(tmp_path / "dump.sql"), "--tables", "no_such_table")

    log = MaskingLog.objects.get(operation="dump")
    assert log.success is False
    assert log.error_message


def write_yaml(path, rules):
    path.write_text(yaml.dump(rules))
    return str(path)


@pytest.mark.django_db
def test_anon_load_yaml_disable_existing_keeps_columns_being_loaded(tmp_path):
    """--disable-existing must not disable a rule that the file is loading for the same column"""
    email = MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    yaml_file = write_yaml(
        tmp_path / "rules.yaml", [{"table": "auth_user", "column": "email", "function": "anon.fake_email()"}]
    )

    call_command_with_output("anon_load_yaml", yaml_file, "--disable-existing")

    email.refresh_from_db()
    assert email.enabled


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
    yaml_file = write_yaml(
        tmp_path / "rules.yaml", [{"table": "auth_user", "column": "email", "function": "anon.fake_email()"}]
    )

    dry_run = call_command_with_output("anon_load_yaml", yaml_file, "--disable-existing", "--dry-run")
    real_run = call_command_with_output("anon_load_yaml", yaml_file, "--disable-existing")

    assert "Would disable 1 existing rules" in dry_run
    assert "Disabled 1 existing rules" in real_run


@pytest.mark.django_db
def test_anon_load_yaml_preset_name_option_overrides_file_metadata(tmp_path):
    yaml_file = write_yaml(
        tmp_path / "preset.yaml",
        {
            "name": "Name From File",
            "rules": [{"table": "auth_user", "column": "email", "function": "anon.fake_email()"}],
        },
    )

    call_command_with_output("anon_load_yaml", yaml_file, "--preset-name", "Name From Option")

    assert MaskingPreset.objects.filter(name="Name From Option").exists()
    assert not MaskingPreset.objects.filter(name="Name From File").exists()


@pytest.mark.django_db
def test_anon_load_yaml_ignores_keys_from_earlier_versions(tmp_path):
    """Files exported before depends_on_unique and performance_heavy were removed still load"""
    yaml_file = write_yaml(
        tmp_path / "rules.yaml",
        [
            {
                "table": "auth_user",
                "column": "email",
                "function": "anon.fake_email()",
                "depends_on_unique": True,
                "performance_heavy": False,
            }
        ],
    )

    call_command_with_output("anon_load_yaml", yaml_file)

    assert MaskingRule.objects.filter(table_name="auth_user", column_name="email").exists()


@pytest.mark.django_db
def test_anon_load_yaml_follows_validate_functions_setting(tmp_path, settings):
    yaml_file = write_yaml(
        tmp_path / "rules.yaml", [{"table": "auth_user", "column": "email", "function": "custom_mask(email)"}]
    )

    with pytest.raises(CommandError, match="validation errors"):
        call_command_with_output("anon_load_yaml", yaml_file)

    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "VALIDATE_FUNCTIONS": False}
    call_command_with_output("anon_load_yaml", yaml_file)
    assert MaskingRule.objects.filter(function_expr="custom_mask(email)").exists()


@pytest.mark.django_db(transaction=True, databases=["default", "other"])
def test_migration_shortens_preset_descriptions_that_hold_a_server_path(settings, django_assert_num_queries):
    """Earlier releases stored the path of the loaded file, and anon_dump copies preset descriptions"""
    from importlib import import_module

    from django.apps import apps
    from django.db.migrations.state import ProjectState

    class Router:
        """Picks the tables of a database by name, and writes to the default database"""

        def allow_migrate(self, db, app_label, model_name=None, **hints):
            return model_name == "maskingpreset"

        def db_for_write(self, model, **hints):
            return "default"

    migration = import_module("django_postgres_anon.migrations.0004_shorten_preset_descriptions").Migration
    with_path = MaskingPreset.objects.create(name="old", description="Loaded from /srv/app/presets/django_auth.yaml")
    own_text = MaskingPreset.objects.create(name="own", description="Loaded from sheet 1/2 of the vendor")

    # As `migrate --database other` runs it. In the tests, that is a second connection to the same database
    settings.DATABASE_ROUTERS = [Router()]
    state = ProjectState.from_apps(apps)
    with django_assert_num_queries(0):  # on the default connection
        migration.operations[0].database_forwards(
            "django_postgres_anon", connections["other"].schema_editor(), state, state
        )

    with_path.refresh_from_db()
    own_text.refresh_from_db()
    assert with_path.description == "Loaded from django_auth.yaml"
    assert own_text.description == "Loaded from sheet 1/2 of the vendor"
