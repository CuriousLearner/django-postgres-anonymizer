"""Tests for signal handlers."""

from django.test import TestCase

from django_postgres_anon.models import MaskingRule, track_rule_changes


class TestSignalCoverage(TestCase):
    """Test signal handlers for rule changes."""

    def test_track_rule_changes_for_a_rule_that_does_not_exist(self):
        """Test pre_save signal when rule doesn't exist."""

        # Create a rule with pk but not saved to database
        rule = MaskingRule(
            pk=99999,  # Non-existent pk
            table_name="test_table",
            column_name="test_column",
            function_expr="anon.fake_email()",
            enabled=True,
        )

        # Call signal handler directly to test exception path
        track_rule_changes(MaskingRule, rule)

        # Should handle DoesNotExist exception
        assert not rule._was_enabled
