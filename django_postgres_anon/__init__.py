"""Django PostgreSQL Anonymizer - A comprehensive Django app for database anonymization
using PostgreSQL Anonymizer extension.

This package provides:
- Django models for managing anonymization rules and presets
- Management commands for initializing, applying, and managing anonymization
- Middleware for dynamic role switching
- Context managers for temporary role switching (anonymized_data)
- Decorators for automatic anonymization in views/functions (use_anonymized_data)
- Class-based view mixins for anonymized data access (AnonymizedDataMixin)
- Utilities for database schema introspection
- Pre-built presets for common use cases

For more information, see: https://github.com/CuriousLearner/django-postgres-anonymizer
"""

from pathlib import Path

__version__ = "0.1.0b3"

_PRESETS_DIR = Path(__file__).parent / "config" / "presets"


def get_preset_path(preset_name: str) -> str:
    """Get the file path for a built-in preset."""
    preset_path = _PRESETS_DIR / f"{preset_name}.yaml"
    if not preset_path.exists():
        raise FileNotFoundError(
            f"Preset '{preset_name}' not found. Available presets: {', '.join(get_available_presets())}"
        )
    return str(preset_path)


def get_available_presets() -> list[str]:
    """Get list of available built-in presets."""
    return sorted(path.stem for path in _PRESETS_DIR.glob("*.yaml"))


__all__ = ["__version__", "get_available_presets", "get_preset_path"]
