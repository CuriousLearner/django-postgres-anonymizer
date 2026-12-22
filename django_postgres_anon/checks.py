"""System checks for settings that would leave masking off without an error at runtime"""

import os

from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

from django_postgres_anon.config import DEFAULTS, ENV_PREFIX, get_anon_setting
from django_postgres_anon.middleware import AnonRoleMiddleware


@checks.register(checks.Tags.security)
def check_settings(app_configs, **kwargs):
    config = getattr(settings, "POSTGRES_ANON", {})
    if not isinstance(config, dict):
        return [checks.Error("POSTGRES_ANON must be a dict.", id="django_postgres_anon.E001")]

    errors = []
    for key, value in config.items():
        if key not in DEFAULTS:
            # A misspelt key is never read, so the setting it was meant for keeps its default
            errors.append(
                checks.Error(
                    f"POSTGRES_ANON has no setting {key!r}.",
                    hint=f"The settings are {', '.join(DEFAULTS)}.",
                    id="django_postgres_anon.E002",
                )
            )
            continue
        default = DEFAULTS[key]
        # Group names can be any collection, but a str is matched against its letters
        expected = (list, tuple, set, frozenset) if isinstance(default, list) else type(default)
        if not isinstance(value, expected):
            errors.append(
                checks.Error(
                    f"POSTGRES_ANON[{key!r}] must be a {type(default).__name__}, not {value!r}.",
                    id="django_postgres_anon.E003",
                )
            )

    # A misspelt variable is never read either. Other software may use the prefix, so this only warns
    errors.extend(
        checks.Warning(
            f"The environment variable {name} is not a POSTGRES_ANON setting and is ignored.",
            hint=f"The variables are {', '.join(ENV_PREFIX + key for key in DEFAULTS)}.",
            id="django_postgres_anon.W001",
        )
        for name in sorted(os.environ)
        if name.startswith(ENV_PREFIX) and name.removeprefix(ENV_PREFIX) not in DEFAULTS
    )

    values = {}
    for key in DEFAULTS:
        try:
            values[key] = get_anon_setting(key)
        except ImproperlyConfigured as e:  # an environment variable with a value that can't be parsed
            errors.append(checks.Error(str(e), id="django_postgres_anon.E005"))

    if values.get("ENABLED") and not values.get("MASKED_GROUPS", True):
        errors.append(
            checks.Error(
                "ENABLED is on but MASKED_GROUPS is empty, so nobody is masked.",
                hint="Name the groups whose users must see masked data, or turn ENABLED off.",
                id="django_postgres_anon.E006",
            )
        )
    if values.get("ENABLED") and not any(_is_anon_middleware(path) for path in settings.MIDDLEWARE):
        errors.append(
            checks.Error(
                "ENABLED is on but AnonRoleMiddleware is not in MIDDLEWARE, so users in MASKED_GROUPS see real data.",
                hint=(
                    "Add 'django_postgres_anon.middleware.AnonRoleMiddleware' directly after AuthenticationMiddleware, or "
                    "after the last other middleware that sets request.user. "
                    "If the project masks with anonymized_data(), @use_anonymized_data, AnonymizedDataMixin or "
                    "anon_dump alone, turn ENABLED off instead. MaskedGroupsMixin masks nobody while it is off."
                ),
                id="django_postgres_anon.E004",
            )
        )
    return errors


def _is_anon_middleware(path: str) -> bool:
    try:
        middleware = import_string(path)
    except ImportError:
        return False
    return isinstance(middleware, type) and issubclass(middleware, AnonRoleMiddleware)
