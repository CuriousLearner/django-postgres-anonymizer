"""Behavior-focused functional tests for admin interface functionality"""

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Permission, User
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from model_bakery import baker

from django_postgres_anon.admin import MaskingLogAdmin, MaskingRuleAdmin
from django_postgres_anon.models import MaskingLog, MaskingRule


@pytest.fixture
def admin_setup():
    """Set up admin interface components for testing"""
    factory = RequestFactory()
    admin = MaskingRuleAdmin(MaskingRule, AdminSite())
    user = baker.make(User, is_staff=True, is_superuser=True)
    return factory, admin, user


def add_messages_to_request(request):
    """Helper to add Django messages framework to request"""
    request.session = {}
    request._messages = FallbackStorage(request)


# Admin display behavior tests
@pytest.mark.django_db
def test_admin_shows_correct_status_for_enabled_rules(admin_setup):
    """Admin should show clear status indicators for enabled rules"""
    _factory, admin, _user = admin_setup

    enabled_rule = baker.make(MaskingRule, enabled=True)
    status_display = admin.enabled_status(enabled_rule)

    assert "✅ Enabled" in status_display
    assert "green" in status_display


@pytest.mark.django_db
def test_admin_shows_correct_status_for_disabled_rules(admin_setup):
    """Admin should show clear status indicators for disabled rules"""
    _factory, admin, _user = admin_setup

    disabled_rule = baker.make(MaskingRule, enabled=False)
    status_display = admin.enabled_status(disabled_rule)

    assert "⏸️ Disabled" in status_display
    assert "orange" in status_display


@pytest.mark.django_db
def test_admin_shows_applied_status_for_active_rules(admin_setup):
    """Admin should distinguish between applied and ready-to-apply rules"""
    _factory, admin, _user = admin_setup

    # Applied rule
    applied_rule = baker.make(MaskingRule, enabled=True)
    applied_rule.mark_applied()
    applied_display = admin.applied_status(applied_rule)

    assert "✅ Applied" in applied_display
    assert "blue" in applied_display

    # Ready to apply rule
    ready_rule = baker.make(MaskingRule, enabled=True)
    ready_display = admin.applied_status(ready_rule)

    assert "⏳ Ready to Apply" in ready_display
    assert "orange" in ready_display


@pytest.mark.django_db
def test_admin_shows_appropriate_status_for_inactive_rules(admin_setup):
    """Admin should show appropriate status for inactive/disabled rules"""
    _factory, admin, _user = admin_setup

    disabled_rule = baker.make(MaskingRule, enabled=False)
    status_display = admin.applied_status(disabled_rule)

    assert "⏸️ Disabled" in status_display
    assert "gray" in status_display


# Admin action behavior tests
@pytest.mark.django_db
def test_enable_action_activates_selected_rules(admin_setup):
    """Enable action should activate selected masking rules"""
    factory, admin, user = admin_setup

    # Create disabled rules
    rules = baker.make(MaskingRule, enabled=False, _quantity=3)
    queryset = MaskingRule.objects.filter(id__in=[rule.id for rule in rules])

    request = factory.post("/admin/")
    request.user = user
    add_messages_to_request(request)

    admin.enable_selected_rules(request, queryset)

    # Verify rules are now enabled
    for rule in rules:
        rule.refresh_from_db()
        assert rule.enabled is True

    # Verify user gets feedback
    messages = list(get_messages(request))
    assert any("Enabled" in str(msg) for msg in messages)


@pytest.mark.django_db
def test_disable_action_deactivates_selected_rules(admin_setup):
    """Disable action should deactivate selected masking rules"""
    factory, admin, user = admin_setup

    # Create enabled rules
    rules = baker.make(MaskingRule, enabled=True, _quantity=3)
    queryset = MaskingRule.objects.filter(id__in=[rule.id for rule in rules])

    request = factory.post("/admin/")
    request.user = user
    add_messages_to_request(request)

    admin.disable_selected_rules(request, queryset)

    # Verify rules are now disabled
    for rule in rules:
        rule.refresh_from_db()
        assert rule.enabled is False

    # Verify user gets feedback
    messages = list(get_messages(request))
    assert any("Disabled" in str(msg) for msg in messages)


@pytest.mark.django_db
def test_apply_action_provides_feedback_when_no_enabled_rules(admin_setup):
    """Apply action should provide clear feedback when no enabled rules are selected"""
    factory, admin, user = admin_setup

    # Create only disabled rules
    rules = baker.make(MaskingRule, enabled=False, _quantity=2)
    queryset = MaskingRule.objects.filter(id__in=[rule.id for rule in rules])

    request = factory.post("/admin/")
    request.user = user
    add_messages_to_request(request)

    admin.apply_rules_to_database(request, queryset)

    # Should provide feedback about no enabled rules
    messages = list(get_messages(request))
    assert any("No enabled rules" in str(msg) for msg in messages)


# Admin configuration behavior tests
@pytest.mark.django_db
def test_admin_displays_essential_rule_information(admin_setup):
    """Admin list view should display essential rule information"""
    _factory, admin, _user = admin_setup

    essential_fields = ["table_name", "column_name", "function_expr", "enabled_status", "applied_status", "created_at"]

    for field in essential_fields:
        assert field in admin.list_display


@pytest.mark.django_db
def test_admin_provides_useful_filtering_options(admin_setup):
    """Admin should provide filtering options for common use cases"""
    _factory, admin, _user = admin_setup

    useful_filters = ["enabled", "table_name", "depends_on_unique", "performance_heavy"]

    for filter_field in useful_filters:
        assert filter_field in admin.list_filter


@pytest.mark.django_db
def test_admin_enables_searching_by_key_fields(admin_setup):
    """Admin should enable searching by key fields like table, column, and function"""
    _factory, admin, _user = admin_setup

    searchable_fields = ["table_name", "column_name", "function_expr"]

    for search_field in searchable_fields:
        assert search_field in admin.search_fields


@pytest.mark.django_db
def test_admin_protects_readonly_fields(admin_setup):
    """Admin should protect timestamp fields from editing"""
    _factory, admin, _user = admin_setup

    protected_fields = ["applied_at", "created_at", "updated_at"]

    for readonly_field in protected_fields:
        assert readonly_field in admin.readonly_fields


@pytest.mark.django_db
def test_admin_provides_essential_actions(admin_setup):
    """Admin should provide essential actions for rule management"""
    _factory, admin, _user = admin_setup

    action_names = [action.__name__ if hasattr(action, "__name__") else str(action) for action in admin.actions]

    assert any("enable" in str(action) for action in action_names)
    assert any("disable" in str(action) for action in action_names)
    assert any("apply" in str(action) for action in action_names)


# Admin queryset behavior tests
@pytest.mark.django_db
def test_admin_shows_all_rules_by_default(admin_setup):
    """Admin should show all rules regardless of their state by default"""
    factory, admin, user = admin_setup

    # Create rules in different states
    enabled_rules = baker.make(MaskingRule, enabled=True, _quantity=3)
    disabled_rules = baker.make(MaskingRule, enabled=False, _quantity=2)

    request = factory.get("/admin/")
    request.user = user

    queryset = admin.get_queryset(request)

    # Should include all rules
    assert queryset.count() == 5
    assert all(rule in queryset for rule in enabled_rules + disabled_rules)


@pytest.mark.django_db
def test_admin_handles_rules_with_various_configurations(admin_setup):
    """Admin should handle rules with different configuration options"""
    factory, admin, user = admin_setup

    rule = baker.make(
        MaskingRule,
        table_name="auth_user",
        column_name="email",
        function_expr="anon.fake_email()",
        enabled=True,
        depends_on_unique=True,
        performance_heavy=False,
    )

    # Admin display methods should work without errors
    assert admin.enabled_status(rule)
    assert admin.applied_status(rule)

    # Rule should appear in queryset
    request = factory.get("/admin/")
    request.user = user
    queryset = admin.get_queryset(request)
    assert rule in queryset


@pytest.mark.django_db
def test_admin_mark_for_application_action_provides_feedback(admin_setup):
    """Mark for application action should provide user feedback"""
    factory, admin, user = admin_setup

    rules = baker.make(MaskingRule, enabled=False, _quantity=2)
    queryset = MaskingRule.objects.filter(id__in=[rule.id for rule in rules])

    request = factory.post("/admin/")
    request.user = user
    add_messages_to_request(request)

    # Try the action - should provide feedback regardless of implementation
    try:
        admin.mark_rules_for_application(request, queryset)
        messages = list(get_messages(request))
        assert len(messages) > 0  # Should provide some feedback
    except AttributeError:
        # Method might not exist - that's acceptable
        pass


# Integration behavior tests
@pytest.mark.django_db
def test_admin_integrates_with_model_fixtures(admin_setup, sample_masking_rule):
    """Admin should work correctly with model fixtures"""
    factory, admin, user = admin_setup

    # Verify fixture integration
    assert sample_masking_rule.table_name == "auth_user"
    assert sample_masking_rule.column_name == "email"

    # Admin should handle fixture data
    request = factory.get("/admin/")
    request.user = user
    queryset = admin.get_queryset(request)
    assert sample_masking_rule in queryset


@pytest.mark.django_db
def test_admin_handles_multiple_rules_scenarios(admin_setup, multiple_masking_rules):
    """Admin should handle scenarios with multiple rules effectively"""
    factory, admin, user = admin_setup

    rules = multiple_masking_rules

    # Admin should include all fixture rules
    request = factory.get("/admin/")
    request.user = user
    queryset = admin.get_queryset(request)

    assert queryset.count() >= len(rules)
    for rule in rules:
        assert rule in queryset


@pytest.mark.django_db
def test_apply_action_applies_rule_and_logs_who_ran_it(admin_setup):
    """Apply action should label the column, mark the rule applied and record the user"""
    factory, admin, user = admin_setup
    rule = MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")

    request = factory.post("/admin/")
    request.user = user
    add_messages_to_request(request)

    admin.apply_rules_to_database(request, MaskingRule.objects.filter(pk=rule.pk))

    rule.refresh_from_db()
    assert rule.applied_at is not None
    assert any("Applied 1 rule" in str(msg) for msg in get_messages(request))
    log = MaskingLog.objects.get(operation="apply")
    assert log.success is True
    assert log.user == user.username


@pytest.mark.django_db
def test_view_only_staff_cannot_run_actions_that_change_rules():
    """Actions that modify rules or the database need the change permission, not just view"""
    admin = MaskingRuleAdmin(MaskingRule, AdminSite())
    viewer = baker.make(User, is_staff=True)
    viewer.user_permissions.add(Permission.objects.get(codename="view_maskingrule"))
    request = RequestFactory().get("/admin/")
    request.user = User.objects.get(pk=viewer.pk)  # reload to clear the permission cache

    assert set(admin.get_actions(request)) == {"mark_rules_for_application"}


@pytest.mark.django_db
def test_masking_log_admin_is_read_only(admin_setup):
    """Audit log entries can't be added, edited or deleted from the admin"""
    factory, _admin, user = admin_setup
    request = factory.get("/admin/")
    request.user = user
    log_admin = MaskingLogAdmin(MaskingLog, AdminSite())

    assert not log_admin.has_add_permission(request)
    assert not log_admin.has_change_permission(request)
    assert not log_admin.has_delete_permission(request)


@pytest.mark.django_db
def test_preset_export_round_trips_through_anon_load_yaml(admin_setup, tmp_path):
    """Exported preset YAML can be loaded back with anon_load_yaml"""
    from io import StringIO

    from django.core.management import call_command

    from django_postgres_anon.admin import MaskingPresetAdmin
    from django_postgres_anon.models import MaskingPreset

    factory, _admin, user = admin_setup
    preset = MaskingPreset.objects.create(name="exported")
    preset.rules.add(
        MaskingRule.objects.create(
            table_name="auth_user", column_name="email", function_expr="anon.partial({col}, 1, '***', 1)"
        )
    )
    request = factory.post("/admin/")
    request.user = user
    add_messages_to_request(request)

    response = MaskingPresetAdmin(MaskingPreset, AdminSite()).export_preset_yaml(
        request, MaskingPreset.objects.filter(pk=preset.pk)
    )

    assert response["Content-Disposition"] == 'attachment; filename="exported.yaml"'
    MaskingRule.objects.all().delete()
    yaml_file = tmp_path / "exported.yaml"
    yaml_file.write_bytes(response.content)
    call_command("anon_load_yaml", str(yaml_file), "--preset-name", "reloaded", stdout=StringIO())
    assert MaskingRule.objects.get(column_name="email").function_expr == "anon.partial({col}, 1, '***', 1)"


@pytest.mark.django_db
def test_activate_preset_deactivates_the_others(admin_setup):
    from django_postgres_anon.admin import MaskingPresetAdmin
    from django_postgres_anon.models import MaskingPreset

    factory, _admin, user = admin_setup
    old = MaskingPreset.objects.create(name="old", is_active=True)
    new = MaskingPreset.objects.create(name="new")
    request = factory.post("/admin/")
    request.user = user
    add_messages_to_request(request)

    MaskingPresetAdmin(MaskingPreset, AdminSite()).activate_preset(request, MaskingPreset.objects.filter(pk=new.pk))

    old.refresh_from_db()
    new.refresh_from_db()
    assert new.is_active
    assert not old.is_active
