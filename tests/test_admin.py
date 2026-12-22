"""Tests for the admin. test_masking.py has those that depend on the masks in the database"""

from io import StringIO

import pytest
from django.contrib.admin.sites import AdminSite, site
from django.contrib.auth.models import Permission, User
from django.contrib.messages import get_messages
from django.core.management import call_command
from django.test import RequestFactory
from model_bakery import baker

from django_postgres_anon.admin import MaskingLogAdmin, MaskingPresetAdmin, MaskingRuleAdmin
from django_postgres_anon.models import MaskingLog, MaskingPreset, MaskingRule

rule_admin = MaskingRuleAdmin(MaskingRule, AdminSite())
preset_admin = MaskingPresetAdmin(MaskingPreset, AdminSite())


def messages_of(request):
    return [str(message) for message in get_messages(request)]


# Lists


def test_status_of_a_rule_that_is_not_applied():
    """test_masking.py covers applied rules"""
    assert "⏳ Ready to Apply" in rule_admin.applied_status(MaskingRule(enabled=True))
    assert "⏸️ Disabled" in rule_admin.applied_status(MaskingRule(enabled=False))


@pytest.mark.django_db
def test_lists_render(admin_client):
    rule = MaskingRule.objects.create(table_name="auth_user", column_name="email", function_expr="anon.fake_email()")
    MaskingPreset.objects.create(name="Q3 audit").rules.add(rule)
    MaskingLog.objects.create(operation="apply", user="ann", details={"errors": ["x" * 200]}, success=False)

    rules = admin_client.get("/admin/django_postgres_anon/maskingrule/").content.decode()
    presets = admin_client.get("/admin/django_postgres_anon/maskingpreset/").content.decode()
    log = admin_client.get("/admin/django_postgres_anon/maskinglog/").content.decode()

    assert "anon.fake_email()" in rules
    assert "Ready to Apply" in rules
    assert "field-enabled" in rules
    assert '<td class="field-rules_count">1</td>' in presets
    assert "ann" in log
    assert "field-operation" in log
    assert "icon-no.svg" in log  # failed
    assert "xxx…" in log
    assert "x" * 100 not in log  # long details are cut


# Actions on rules


@pytest.mark.django_db
def test_enable_and_disable_actions(request_from_admin):
    baker.make(MaskingRule, enabled=False, _quantity=3)
    rules = MaskingRule.objects.all()

    rule_admin.enable_selected_rules(request_from_admin, rules)
    assert rules.filter(enabled=True).count() == 3
    rule_admin.enable_selected_rules(request_from_admin, rules)

    rule_admin.disable_selected_rules(request_from_admin, rules)
    assert rules.filter(enabled=False).count() == 3
    rule_admin.disable_selected_rules(request_from_admin, rules)

    enabled, none_enabled, disabled, none_disabled = messages_of(request_from_admin)
    assert "Enabled 3 rule(s)" in enabled
    assert none_enabled == "No rules were enabled"
    assert "Disabled 3 rule(s)" in disabled
    assert none_disabled == "No rules were disabled"


@pytest.mark.django_db
def test_apply_action_applies_enabled_rules_and_logs_who_ran_it(request_from_admin):
    rule = MaskingRule.objects.create(
        table_name="auth_user", column_name="email", function_expr="anon.fake_email()", enabled=False
    )
    rule_admin.apply_rules_to_database(request_from_admin, MaskingRule.objects.all())
    MaskingRule.objects.update(enabled=True)
    rule_admin.apply_rules_to_database(request_from_admin, MaskingRule.objects.all())

    none_enabled, applied = messages_of(request_from_admin)
    assert "No enabled rules" in none_enabled
    assert "Applied 1 rule" in applied
    rule.refresh_from_db()
    assert rule.applied_at is not None
    log = MaskingLog.objects.get(operation="apply")
    assert (log.success, log.user) == (True, request_from_admin.user.username)


# Permissions


@pytest.mark.django_db
def test_view_only_staff_cannot_run_actions_that_change_rules(request_from_admin):
    """Actions that modify rules or the database need the change permission, not just view"""
    viewer = baker.make(User, is_staff=True)
    viewer.user_permissions.add(Permission.objects.get(codename="view_maskingrule"))
    request = RequestFactory().get("/admin/")
    request.user = viewer

    assert rule_admin.get_actions(request) == {}
    assert {"enable_selected_rules", "disable_selected_rules", "apply_rules_to_database"} <= set(
        rule_admin.get_actions(request_from_admin)
    )


@pytest.mark.django_db
def test_only_staff_who_may_view_rules_can_export_a_preset(client, monkeypatch):
    """The file has the function of each rule, and that can contain a salt"""
    preset = MaskingPreset.objects.create(name="salted")
    staff = baker.make(User, is_staff=True)
    client.force_login(staff)
    data = {"action": "export_preset_yaml", "_selected_action": preset.pk}

    for codename, content_type in (("view_maskingpreset", "text/html"), ("view_maskingrule", "application/x-yaml")):
        staff.user_permissions.add(Permission.objects.get(codename=codename))
        response = client.post("/admin/django_postgres_anon/maskingpreset/", data, follow=True)
        assert response["Content-Type"].startswith(content_type)

    # A project can register an admin class of its own that shows rules to fewer people
    monkeypatch.setattr(site.get_model_admin(MaskingRule), "has_view_permission", lambda request: False)
    response = client.post("/admin/django_postgres_anon/maskingpreset/", data, follow=True)
    assert response["Content-Type"].startswith("text/html")


@pytest.mark.django_db
def test_masking_log_admin_is_read_only(request_from_admin):
    """Audit log entries can't be added, edited or deleted from the admin"""
    log_admin = MaskingLogAdmin(MaskingLog, AdminSite())

    assert not log_admin.has_add_permission(request_from_admin)
    assert not log_admin.has_change_permission(request_from_admin)
    assert not log_admin.has_delete_permission(request_from_admin)


# Preset export


@pytest.mark.django_db
def test_preset_export_round_trips_through_anon_load_yaml(request_from_admin, tmp_path):
    """Exported preset YAML can be loaded back with anon_load_yaml"""
    MaskingPreset.objects.create(name="exported").rules.add(
        MaskingRule.objects.create(
            table_name="auth_user", column_name="email", function_expr="anon.partial({col}, 1, '***', 1)"
        )
    )

    response = preset_admin.export_preset_yaml(request_from_admin, MaskingPreset.objects.all())

    assert response["Content-Disposition"] == 'attachment; filename="exported.yaml"'
    MaskingRule.objects.all().delete()
    yaml_file = tmp_path / "exported.yaml"
    yaml_file.write_bytes(response.content)
    call_command("anon_load_yaml", str(yaml_file), "--preset-name", "reloaded", stdout=StringIO())
    assert MaskingRule.objects.get(column_name="email").function_expr == "anon.partial({col}, 1, '***', 1)"
    assert MaskingPreset.objects.get(name="reloaded").description == "Loaded from exported.yaml"


@pytest.mark.django_db
def test_preset_export_escapes_the_file_name(request_from_admin):
    """A quote or a non-ASCII letter in the preset name must not break the download header"""
    MaskingPreset.objects.create(name='Q3 "audit" préset')

    response = preset_admin.export_preset_yaml(request_from_admin, MaskingPreset.objects.all())

    assert response["Content-Disposition"] == "attachment; filename*=utf-8''Q3%20%22audit%22%20pr%C3%A9set.yaml"


@pytest.mark.django_db
def test_preset_export_takes_one_preset_at_a_time(request_from_admin):
    baker.make(MaskingPreset, _quantity=2)

    assert preset_admin.export_preset_yaml(request_from_admin, MaskingPreset.objects.all()) is None
    assert messages_of(request_from_admin) == ["Please select only one preset to export"]
