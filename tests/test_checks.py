"""System checks for settings that would leave masking off without an error at runtime"""

import pytest
from django.core import checks
from django.core.management import call_command
from django.core.management.base import SystemCheckError

from django_postgres_anon.middleware import AnonRoleMiddleware


class SubclassedMiddleware(AnonRoleMiddleware):
    pass


def function_middleware(get_response):
    return get_response


def run_checks():
    """The package's messages among all registered checks, which is what `manage.py check` runs"""
    return [message for message in checks.run_checks() if message.id.startswith("django_postgres_anon.")]


def check_ids():
    return [message.id for message in run_checks()]


def test_accepts_the_test_settings():
    assert check_ids() == []


@pytest.mark.parametrize(
    ("config", "error_id"),
    [
        ("ENABLED", "django_postgres_anon.E001"),
        ({"ENABLE": True}, "django_postgres_anon.E002"),  # misspelt, so ENABLED keeps its default: off
        ({"MASKED_GROUPS": "analysts"}, "django_postgres_anon.E003"),  # matched against its letters: no group
        ({"MASKED_GROUPS": None}, "django_postgres_anon.E003"),  # the default groups are masked instead
        ({"ALLOW_CUSTOM_FUNCTIONS": "false"}, "django_postgres_anon.E003"),  # a non-empty str is true
        ({"DEFAULT_MASKED_ROLE": None}, "django_postgres_anon.E003"),
        ({"ENABLED": True, "MASKED_GROUPS": []}, "django_postgres_anon.E006"),
    ],
)
def test_reports_settings_that_leave_masking_off(settings, config, error_id):
    settings.POSTGRES_ANON = config

    assert [(message.id, message.is_serious()) for message in run_checks()] == [(error_id, True)]


@pytest.mark.parametrize("config", [{"ENABLED": True, "MASKED_GROUPS": ("analysts",)}, {"MASKED_GROUPS": []}])
def test_accepts_groups_as_a_tuple_and_none_while_masking_is_off(settings, config):
    settings.POSTGRES_ANON = config

    assert check_ids() == []


def test_reports_enabled_masking_without_the_middleware(settings, monkeypatch):
    settings.MIDDLEWARE = [path for path in settings.MIDDLEWARE if not path.endswith("AnonRoleMiddleware")]

    (error,) = run_checks()
    assert error.id == "django_postgres_anon.E004"
    assert "turn ENABLED off" in error.hint  # the way out for projects that only use the decorator or context manager

    # Projects configured through the environment alone have no POSTGRES_ANON
    del settings.POSTGRES_ANON
    assert check_ids() == []
    monkeypatch.setenv("POSTGRES_ANON_ENABLED", "true")
    assert check_ids() == ["django_postgres_anon.E004"]


def test_accepts_a_subclass_of_the_middleware(settings):
    settings.MIDDLEWARE = [
        "tests.test_checks.function_middleware",
        "missing.Middleware",
        *(
            "tests.test_checks.SubclassedMiddleware" if path.endswith("AnonRoleMiddleware") else path
            for path in settings.MIDDLEWARE
        ),
    ]

    assert check_ids() == []


def test_reports_environment_variables_that_are_misspelt_or_invalid(monkeypatch):
    monkeypatch.setenv("POSTGRES_ANON_ENABLE", "true")  # the D is missing, so ENABLED is not set
    monkeypatch.setenv("POSTGRES_ANON_MASKED_GROUPS", "")  # requests fail, so E006 for an empty list would be wrong

    messages = {message.id: message for message in run_checks()}

    assert sorted(messages) == ["django_postgres_anon.E005", "django_postgres_anon.W001"]
    assert "POSTGRES_ANON_ENABLE " in messages["django_postgres_anon.W001"].msg
    assert "POSTGRES_ANON_MASKED_GROUPS" in messages["django_postgres_anon.E005"].msg


def test_manage_py_check_stops_on_the_errors(settings):
    settings.POSTGRES_ANON = {"ENABLE": True}

    with pytest.raises(SystemCheckError, match="django_postgres_anon.E002"):
        call_command("check")
