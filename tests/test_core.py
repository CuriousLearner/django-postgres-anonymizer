"""Tests for the models, the settings and the helpers that the rest of the package shares"""

from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import DatabaseError, InterfaceError, connection

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.models import MaskedRole, MaskingLog, MaskingPreset, MaskingRule
from django_postgres_anon.utils import (
    check_table_exists,
    create_operation_log,
    generate_anonymization_sql,
    generate_remove_anonymization_sql,
    get_table_columns,
    quote_ident,
    validate_anon_extension,
    validate_function_syntax,
)

# Models


def test_records_show_what_they_are():
    assert str(MaskingRule(table_name="users", column_name="email")) == "users.email"
    assert str(MaskingPreset(name="Q3 audit")) == "Q3 audit"
    assert str(MaskedRole(role_name="analytics_reader")) == "analytics_reader"
    assert str(MaskingLog(operation="apply")).startswith("✅ Rules Applied")
    assert str(MaskingLog(operation="apply", success=False)).startswith("❌ Rules Applied")


@pytest.mark.django_db
def test_a_new_rule_can_come_with_its_own_pk():
    """A fixture saves rules that way"""
    with connection.cursor() as cursor:
        cursor.execute("SECURITY LABEL FOR anon ON COLUMN auth_user.email IS 'MASKED WITH VALUE NULL'")

    MaskingRule.objects.create(pk=99999, table_name="auth_user", column_name="email", enabled=False)

    assert not MaskingLog.objects.exists()  # it was never enabled, so the mask on the column is not its own


@pytest.mark.django_db
def test_long_names_functions_and_errors_are_stored():
    """A schema and a table can have names of 63 characters each"""
    function_expr = f"anon.random_in(ARRAY['{'x' * 100}'])"
    MaskingRule.objects.create(table_name=f"{'s' * 63}.{'t' * 63}", column_name="email", function_expr=function_expr)
    create_operation_log("apply", success=False, error_message="x" * 1000)


@pytest.mark.parametrize("column_name", ["", "  "])
def test_rule_validation_requires_a_column_name(column_name):
    rule = MaskingRule(table_name="users", column_name=column_name, function_expr="anon.fake_email()")

    with pytest.raises(ValidationError, match="Column name cannot be empty"):
        rule.clean()


def test_rule_validation_rejects_invalid_functions_unless_disabled(settings):
    MaskingRule(table_name="users", column_name="email", function_expr="anon.fake_email()").clean()
    rule = MaskingRule(table_name="users", column_name="email", function_expr="DROP TABLE users")

    with pytest.raises(ValidationError) as excinfo:
        rule.clean()
    assert "function_expr" in excinfo.value.message_dict

    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "VALIDATE_FUNCTIONS": False}
    rule.clean()


# Settings


def test_settings_have_safe_defaults(settings):
    settings.POSTGRES_ANON = {"DEFAULT_MASKED_ROLE": None}  # None is read as "not set"

    assert get_anon_setting("DEFAULT_MASKED_ROLE") == "masked_reader"
    assert get_anon_setting("MASKED_GROUPS") == ["view_masked_data"]
    assert get_anon_setting("ENABLED") is False
    assert get_anon_setting("VALIDATE_FUNCTIONS") is True
    assert get_anon_setting("ALLOW_CUSTOM_FUNCTIONS") is False
    assert get_anon_setting("ENABLE_LOGGING") is True


def test_environment_variables_override_django_settings(monkeypatch):
    """POSTGRES_ANON_* environment variables win over settings.POSTGRES_ANON"""
    monkeypatch.setenv("POSTGRES_ANON_ENABLED", "off")
    monkeypatch.setenv("POSTGRES_ANON_ALLOW_CUSTOM_FUNCTIONS", "Yes")
    monkeypatch.setenv("POSTGRES_ANON_MASKED_GROUPS", " analysts, qa_team ,")
    monkeypatch.setenv("POSTGRES_ANON_DEFAULT_MASKED_ROLE", "env_role")

    assert get_anon_setting("ENABLED") is False
    assert get_anon_setting("ALLOW_CUSTOM_FUNCTIONS") is True
    assert get_anon_setting("MASKED_GROUPS") == ["analysts", "qa_team"]
    assert get_anon_setting("DEFAULT_MASKED_ROLE") == "env_role"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("1", True),
        ("yes", True),
        ("ON", True),
        ("false", False),
        ("0", False),
        ("no", False),
        ("Off", False),
    ],
)
def test_boolean_environment_variables_accept_known_values(monkeypatch, settings, value, expected):
    """Boolean environment variables accept true/1/yes/on and false/0/no/off in any case"""
    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "ENABLED": not expected}
    monkeypatch.setenv("POSTGRES_ANON_ENABLED", value)

    assert get_anon_setting("ENABLED") is expected


@pytest.mark.parametrize("key", ["ENABLED", "VALIDATE_FUNCTIONS", "ALLOW_CUSTOM_FUNCTIONS", "ENABLE_LOGGING"])
@pytest.mark.parametrize("value", ["ture", "", "enabled"])
def test_boolean_environment_variables_reject_unknown_values(monkeypatch, key, value):
    """An unrecognized boolean value fails loudly instead of silently reading as False"""
    monkeypatch.setenv(f"POSTGRES_ANON_{key}", value)

    with pytest.raises(ImproperlyConfigured, match=f"POSTGRES_ANON_{key}") as excinfo:
        get_anon_setting(key)
    assert repr(value) in str(excinfo.value)


@pytest.mark.parametrize("value", ["", ", ,"])
def test_masked_groups_environment_variable_rejects_empty_list(monkeypatch, value):
    """A MASKED_GROUPS value with no group names fails loudly instead of masking nobody"""
    monkeypatch.setenv("POSTGRES_ANON_MASKED_GROUPS", value)

    with pytest.raises(ImproperlyConfigured, match="POSTGRES_ANON_MASKED_GROUPS") as excinfo:
        get_anon_setting("MASKED_GROUPS")
    assert repr(value) in str(excinfo.value)


# Function expressions


@pytest.mark.parametrize(
    "expression",
    [
        "anon.fake_email()",
        "anon.partial({col}, 2, '***', 2)",
        "anon.noise({col}, 0.1)",
        " anon.random_string(10) ",
    ],
)
def test_accepts_calls_of_extension_functions(expression):
    assert validate_function_syntax(expression) is True


@pytest.mark.parametrize(
    "expression",
    [
        None,
        "",
        " \n\t",
        "anon.",
        "anon()",
        "anon.fake_email",
        "anon.fake_email)",
        "anon.fake_email(args) extra",
        "not_anon.fake_email()",
        "DROP TABLE users",
        # The extension accepts a -- comment, which would break masked reads of the table
        "anon.fake_email() -- )",
        "anon.partial(email, 2, '--', 2) -- )",  # the comment follows a string that holds dashes
        "anon.partial(email, 2, 'it''s', 2) -- ')",
        # A quote in a dollar-quoted or escape string, a quoted name or a block comment pairs up with a
        # quote in the trailing comment, so the comment would look like part of a string
        "anon.random_in(ARRAY[$$O'Brien$$, $$Smith$$]) -- it's a demo list (see docs)",
        "anon.partial(email, 2, E'\\'', 2) -- ')",
        "anon.partial(\"we'ird\", 2, 'x', 2) -- ')",
        "anon.fake_email() /* don't */ -- it's )",
    ],
)
def test_rejects_anything_else(expression):
    assert validate_function_syntax(expression) is False


def test_functions_of_other_schemas_need_a_setting(settings):
    assert not validate_function_syntax("my_custom_hash({col})")

    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "ALLOW_CUSTOM_FUNCTIONS": True}

    assert validate_function_syntax("my_custom_hash({col})")
    assert validate_function_syntax("anon.fake_email()")
    assert not validate_function_syntax("DROP TABLE users;")
    assert not validate_function_syntax("my_custom_hash({col}) -- )")


# Database helpers


def test_label_statements_quote_names_and_escape_the_function():
    rule = MaskingRule(table_name="users", column_name="email", function_expr="anon.partial({col}, 2, '***', 2)")

    assert generate_anonymization_sql(rule) == (
        'SECURITY LABEL FOR anon ON COLUMN "users"."email" '
        "IS 'MASKED WITH FUNCTION anon.partial(\"email\", 2, ''***'', 2)'"
    )
    assert generate_remove_anonymization_sql("app.users", "email") == (
        'SECURITY LABEL FOR anon ON COLUMN "app"."users"."email" IS NULL'
    )
    assert quote_ident('we"ird') == '"we""ird"'


@pytest.mark.django_db
def test_table_lookups(monkeypatch):
    assert check_table_exists("auth_user") is True
    assert check_table_exists("no_such_table") is False
    assert check_table_exists("other_database.public.auth_user") is False  # PostgreSQL refuses to look this name up
    assert {"column_name": "email", "data_type": "character varying"} in get_table_columns("auth_user")
    assert get_table_columns("no_such_table") == []

    database = connection.settings_dict["NAME"]
    monkeypatch.setitem(connection.settings_dict, "NAME", "")  # as with a service file
    assert check_table_exists(f"{database}.public.auth_user") is True


@pytest.mark.parametrize("lookup", [check_table_exists, get_table_columns])
def test_a_database_error_does_not_look_like_a_missing_table(lookup):
    with patch("django_postgres_anon.utils.connection.cursor", side_effect=DatabaseError("connection lost")):
        with pytest.raises(DatabaseError, match="connection lost"):
            lookup("auth_user")
    with patch("django_postgres_anon.utils.connection.cursor", side_effect=InterfaceError("connection already closed")):
        assert validate_anon_extension() is False  # the check that is documented to never raise


@pytest.mark.django_db
def test_operations_are_logged_unless_logging_is_off(settings):
    create_operation_log("apply", user=None, details={"rules": 5}, success=False, error_message="no such column")

    log = MaskingLog.objects.get()
    assert (log.operation, log.user, log.details) == ("apply", "", {"rules": 5})
    assert (log.success, log.error_message) == (False, "no such column")

    settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "ENABLE_LOGGING": False}

    assert create_operation_log("apply") is None
    assert MaskingLog.objects.count() == 1
