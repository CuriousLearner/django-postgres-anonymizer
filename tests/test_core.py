"""Comprehensive tests for core functionality: models, config, and exceptions"""

import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError
from model_bakery import baker

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.models import MaskedRole, MaskingLog, MaskingPreset, MaskingRule

# =============================================================================
# MODELS TESTS
# =============================================================================


class TestMaskingRuleBehavior:
    """Test masking rule model behavior"""

    @pytest.mark.django_db
    def test_masking_rule_creation_with_defaults(self):
        """Users can create masking rules with essential fields"""
        rule = baker.make(MaskingRule)
        assert rule.table_name
        assert rule.column_name
        assert rule.function_expr
        assert rule.created_at
        assert rule.updated_at

    @pytest.mark.django_db
    def test_masking_rule_string_representation(self):
        """Rules display clearly in admin and logs"""
        rule = baker.make(MaskingRule, table_name="users", column_name="email")
        str_repr = str(rule)
        assert "users.email" in str_repr

    @pytest.mark.django_db
    def test_masking_rule_mark_applied_behavior(self):
        """Users can mark rules as applied to track database state"""
        rule = baker.make(MaskingRule, applied_at=None)
        assert rule.applied_at is None

        rule.mark_applied()
        assert rule.applied_at is not None

    @pytest.mark.django_db
    def test_masking_rule_applied_at_cleared_on_disable(self):
        """applied_at field is cleared when rule is disabled"""
        # Create an enabled rule
        rule = baker.make(MaskingRule, enabled=True, applied_at=None)

        # Mark it as applied
        rule.mark_applied()
        rule.refresh_from_db()
        assert rule.applied_at is not None
        assert rule.enabled is True

        # Disable the rule - should clear applied_at
        rule.enabled = False
        rule.save()
        rule.refresh_from_db()

        assert rule.enabled is False
        assert rule.applied_at is None  # Should be cleared when disabled

    @pytest.mark.django_db
    def test_masking_rule_enable_disable_workflow(self):
        """Test full enable -> apply -> disable -> re-enable workflow"""
        rule = baker.make(MaskingRule, enabled=False, applied_at=None)

        # Step 1: Enable (staging)
        rule.enabled = True
        rule.save()
        rule.refresh_from_db()
        assert rule.enabled is True
        assert rule.applied_at is None  # Staging, not applied

        # Step 2: Apply
        rule.mark_applied()
        rule.refresh_from_db()
        assert rule.enabled is True
        assert rule.applied_at is not None  # Now applied

        # Step 3: Disable (should clear applied_at)
        rule.enabled = False
        rule.save()
        rule.refresh_from_db()
        assert rule.enabled is False
        assert rule.applied_at is None  # Cleared when disabled

        # Step 4: Re-enable (staging again)
        rule.enabled = True
        rule.save()
        rule.refresh_from_db()
        assert rule.enabled is True
        assert rule.applied_at is None  # Back to staging

    @pytest.mark.django_db
    def test_masking_rule_get_rendered_function(self):
        """Rules render function expressions with column substitution"""
        rule = baker.make(MaskingRule, column_name="user_id", function_expr="anon.hash({col})")

        rendered = rule.get_rendered_function()
        assert "user_id" in rendered
        assert "{col}" not in rendered

    @pytest.mark.django_db
    def test_masking_rule_validation(self):
        """Rules validate required fields and function syntax"""
        rule = MaskingRule(table_name="users", column_name="email", function_expr="anon.fake_email()")

        rule.clean()

        empty_rule = MaskingRule(table_name="", column_name="", function_expr="")
        with pytest.raises(ValidationError, match="Column name cannot be empty"):
            empty_rule.clean()

    @pytest.mark.parametrize(
        "function_expr",
        [
            "anon.fake_email()",
            "anon.fake_first_name()",
            "anon.dummy_phone_number()",
            "anon.partial({col}, 2, '***', 2)",
            "anon.hash({col})",
            "anon.noise({col}, 0.1)",
            "anon.random_string(10)",
            "anon.lorem_ipsum()",
        ],
    )
    def test_common_functions_pass_rule_validation(self, function_expr):
        MaskingRule(table_name="users", column_name="email", function_expr=function_expr).clean()

    def test_rule_validation_rejects_invalid_functions_unless_disabled(self, settings):
        rule = MaskingRule(table_name="users", column_name="email", function_expr="DROP TABLE users")

        with pytest.raises(ValidationError) as excinfo:
            rule.clean()
        assert "function_expr" in excinfo.value.message_dict

        settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "VALIDATE_FUNCTIONS": False}
        rule.clean()


class TestMaskingPresetBehavior:
    """Test masking preset model behavior"""

    @pytest.mark.django_db
    def test_preset_creation_and_relationships(self):
        """Users can create presets and associate rules"""
        preset = baker.make(MaskingPreset, name="Test Preset")
        rule = baker.make(MaskingRule)
        preset.rules.add(rule)

        assert preset.name == "Test Preset"
        assert preset.rules.count() == 1
        assert rule in preset.rules.all()

    @pytest.mark.django_db
    def test_preset_string_representation(self):
        """Preset displays name in string representation"""
        preset = baker.make(MaskingPreset, name="Test Preset")
        assert str(preset) == "Test Preset"


class TestMaskingLogBehavior:
    """Test masking log model behavior"""

    @pytest.mark.django_db
    def test_log_creation_and_details(self):
        """System logs operations with details"""
        log = baker.make(
            MaskingLog, operation="apply", user="test@example.com", success=True, details={"rules_applied": 5}
        )

        assert log.operation == "apply"
        assert log.user == "test@example.com"
        assert log.success is True
        assert log.details["rules_applied"] == 5

    @pytest.mark.django_db
    def test_log_string_representation(self):
        """Logs display useful information"""
        log = baker.make(MaskingLog, operation="apply", success=True)
        str_repr = str(log)
        assert "applied" in str_repr.lower()  # The actual string shows "applied"
        assert "✅" in str_repr  # Success emoji should be present


class TestMaskedRoleBehavior:
    """Test masked role model behavior"""

    @pytest.mark.django_db
    def test_masked_role_creation(self):
        """Users can create and track database roles"""
        role = baker.make(MaskedRole, role_name="test_masked", is_applied=True)

        assert role.role_name == "test_masked"
        assert role.is_applied is True

    @pytest.mark.django_db
    def test_masked_role_string_representation(self):
        """Masked roles display clearly in admin and logs"""
        role = baker.make(MaskedRole, role_name="analytics_reader")
        assert str(role) == "analytics_reader"


# =============================================================================
# CONFIGURATION TESTS
# =============================================================================


class TestAnonConfiguration:
    """Test anonymization configuration behavior"""

    @pytest.mark.parametrize(
        "prop",
        [
            "default_masked_role",
            "masked_groups",
            "anonymized_data_role",
            "enabled",
            "validate_functions",
            "allow_custom_functions",
            "enable_logging",
        ],
    )
    def test_config_has_essential_properties(self, prop):
        """Configuration provides all essential settings"""
        # Test that setting exists with default
        value = get_anon_setting(prop.upper())
        assert value is not None

    @pytest.mark.parametrize(
        "prop",
        [
            "default_masked_role",
            "masked_groups",
            "anonymized_data_role",
            "enabled",
            "validate_functions",
            "allow_custom_functions",
            "enable_logging",
        ],
    )
    def test_config_provides_sensible_defaults(self, prop):
        """Configuration has reasonable default values"""
        value = get_anon_setting(prop.upper())
        assert value is not None, f"Config {prop} should have a default value"

    def test_config_types_are_correct(self):
        """Configuration values have expected types"""
        assert isinstance(get_anon_setting("DEFAULT_MASKED_ROLE"), str)
        assert isinstance(get_anon_setting("ENABLED"), bool)
        assert isinstance(get_anon_setting("VALIDATE_FUNCTIONS"), bool)

    def test_config_accessibility(self):
        """Configuration settings are accessible"""
        from django_postgres_anon.config import get_anon_setting

        # Test that we can access settings
        default_role = get_anon_setting("DEFAULT_MASKED_ROLE")

        assert default_role is not None
        assert isinstance(default_role, str)

    def test_environment_variables_override_django_settings(self, monkeypatch):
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
    def test_boolean_environment_variables_accept_known_values(self, monkeypatch, settings, value, expected):
        """Boolean environment variables accept true/1/yes/on and false/0/no/off in any case"""
        settings.POSTGRES_ANON = {**settings.POSTGRES_ANON, "ENABLED": not expected}
        monkeypatch.setenv("POSTGRES_ANON_ENABLED", value)

        assert get_anon_setting("ENABLED") is expected

    @pytest.mark.parametrize("key", ["ENABLED", "VALIDATE_FUNCTIONS", "ALLOW_CUSTOM_FUNCTIONS", "ENABLE_LOGGING"])
    @pytest.mark.parametrize("value", ["ture", "", "enabled"])
    def test_boolean_environment_variables_reject_unknown_values(self, monkeypatch, key, value):
        """An unrecognized boolean value fails loudly instead of silently reading as False"""
        monkeypatch.setenv(f"POSTGRES_ANON_{key}", value)

        with pytest.raises(ImproperlyConfigured, match=f"POSTGRES_ANON_{key}") as excinfo:
            get_anon_setting(key)
        assert repr(value) in str(excinfo.value)

    @pytest.mark.parametrize("value", ["", ", ,"])
    def test_masked_groups_environment_variable_rejects_empty_list(self, monkeypatch, value):
        """A MASKED_GROUPS value with no group names fails loudly instead of masking nobody"""
        monkeypatch.setenv("POSTGRES_ANON_MASKED_GROUPS", value)

        with pytest.raises(ImproperlyConfigured, match="POSTGRES_ANON_MASKED_GROUPS") as excinfo:
            get_anon_setting("MASKED_GROUPS")
        assert repr(value) in str(excinfo.value)


# =============================================================================
# INTEGRATION TESTS
# =============================================================================


class TestCoreIntegration:
    """Test integration between core components"""

    @pytest.mark.django_db
    def test_rule_preset_integration(self):
        """Rules and presets work together correctly"""
        # Create rules
        email_rule = baker.make(MaskingRule, table_name="users", column_name="email", function_expr="anon.fake_email()")

        name_rule = baker.make(
            MaskingRule, table_name="users", column_name="first_name", function_expr="anon.fake_first_name()"
        )

        # Create preset and associate rules
        preset = baker.make(MaskingPreset, name="User Anonymization")
        preset.rules.add(email_rule, name_rule)

        # Test relationships
        assert preset.rules.count() == 2
        assert email_rule in preset.rules.all()
        assert name_rule in preset.rules.all()

    @pytest.mark.django_db
    def test_config_model_integration(self):
        """Configuration integrates with model behavior"""
        # Create rule with default role from config
        baker.make(MaskingRule)

        # Config should provide the default role name
        default_role = get_anon_setting("DEFAULT_MASKED_ROLE")
        assert isinstance(default_role, str)
        assert len(default_role) > 0

        # Create a masked role with the default name
        role = baker.make(MaskedRole, role_name=default_role)
        assert role.role_name == default_role
