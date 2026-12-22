"""Settings, read from environment variables, the POSTGRES_ANON dict or their defaults, in that order"""

import os

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

DEFAULTS = {
    "DEFAULT_MASKED_ROLE": "masked_reader",
    "MASKED_GROUPS": ["view_masked_data"],
    "ENABLED": False,
    "VALIDATE_FUNCTIONS": True,
    "ALLOW_CUSTOM_FUNCTIONS": False,
    "ENABLE_LOGGING": True,
}

ENV_PREFIX = "POSTGRES_ANON_"


def _parse_env_bool(env_var: str, value: str) -> bool:
    """Parse a boolean environment variable, rejecting unknown values so a typo cannot turn a setting off"""
    if value.lower() in ("true", "1", "yes", "on"):
        return True
    if value.lower() in ("false", "0", "no", "off"):
        return False
    raise ImproperlyConfigured(f"Invalid value {value!r} for {env_var}: expected true/false, 1/0, yes/no or on/off.")


def get_anon_setting(key: str):
    """Get a setting from its environment variable, the POSTGRES_ANON dict or its default, in that order"""
    default = DEFAULTS.get(key)
    env_var = ENV_PREFIX + key
    if key in DEFAULTS and env_var in os.environ:
        env_value = os.environ[env_var]
        if isinstance(default, bool):
            return _parse_env_bool(env_var, env_value)
        if isinstance(default, list):
            groups = [group.strip() for group in env_value.split(",") if group.strip()]
            if not groups:
                # An empty list would silently mask nobody
                raise ImproperlyConfigured(
                    f"Invalid value {env_value!r} for {env_var}: expected comma-separated group names."
                )
            return groups
        return env_value

    value = getattr(settings, "POSTGRES_ANON", {}).get(key)
    return default if value is None else value
