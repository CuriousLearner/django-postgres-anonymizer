"""Tests for package-level helpers"""

from pathlib import Path

import pytest

import django_postgres_anon
from django_postgres_anon import get_available_presets, get_preset_path


def test_star_import_exposes_public_names():
    namespace = {}
    exec("from django_postgres_anon import *", namespace)
    assert {"__version__", "get_available_presets", "get_preset_path"} <= namespace.keys()


def test_commands_print_ascii_only():
    """An emoji ends a command with an error when its output is not in UTF-8, for example in a file on Windows"""
    for path in Path(django_postgres_anon.__file__).parent.rglob("*.py"):
        assert path.name == "admin.py" or path.read_text(encoding="utf-8").isascii(), path


def test_lists_bundled_presets():
    assert get_available_presets() == ["django_auth", "ecommerce", "education", "finance", "healthcare", "social_media"]


def test_get_preset_path_returns_existing_file():
    assert Path(get_preset_path("django_auth")).is_file()


def test_get_preset_path_lists_available_presets_for_unknown_name():
    with pytest.raises(FileNotFoundError, match="django_auth"):
        get_preset_path("missing")
