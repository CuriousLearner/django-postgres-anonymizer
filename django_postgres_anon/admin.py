from contextlib import contextmanager

import yaml
from django.contrib import admin, messages
from django.db import DatabaseError, transaction
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils.html import format_html
from django.utils.http import content_disposition_header
from django.utils.text import Truncator
from django.utils.timezone import template_localtime

from django_postgres_anon.models import MaskedRole, MaskingLog, MaskingPreset, MaskingRule
from django_postgres_anon.utils import (
    apply_rules,
    create_operation_log,
    uninitialized_mask_messages,
    validate_anon_extension,
)

# Number of failed rules listed in the admin message; the rest are summarised
MAX_ERRORS_SHOWN = 3


def _summary(errors: list[str]) -> str:
    more = [f"and {len(errors) - MAX_ERRORS_SHOWN} more"] if len(errors) > MAX_ERRORS_SHOWN else []
    return "; ".join(errors[:MAX_ERRORS_SHOWN] + more)


@admin.register(MaskingRule)
class MaskingRuleAdmin(admin.ModelAdmin):
    """
    Admin interface for managing anonymization rules.

    Workflow:
    1. Create/Edit rules to define which columns to anonymize
    2. Enable rules to mark them ready for application
    3. Select enabled rules and use "Apply selected rules to database" action
    4. Monitor the 'Database Status' column to see which rules are applied

    Alternative: Use 'python manage.py anon_apply' command for batch operations
    """

    list_display = ("table_name", "column_name", "function_expr", "enabled", "applied_status", "created_at")
    list_filter = ("enabled", "table_name")
    search_fields = ("table_name", "column_name", "function_expr")
    readonly_fields = ("applied_at", "created_at", "updated_at")
    actions = (
        "enable_selected_rules",
        "disable_selected_rules",
        "apply_rules_to_database",
    )

    fieldsets = (
        (
            "Basic Info",
            {
                "fields": ("table_name", "column_name", "function_expr", "enabled"),
                "description": "Define which table.column to anonymize and with what function. "
                "Enable rules to make them ready for application.",
            },
        ),
        (
            "Metadata",
            {
                "fields": ("notes",),
                "description": "Additional metadata about the rule for better management.",
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at", "applied_at"),
                "classes": ("collapse",),
                "description": "Tracking when the rule was created, modified, and applied to the database.",
            },
        ),
    )

    @admin.display(description="Database Status")
    def applied_status(self, obj: MaskingRule) -> str:
        if obj.applied_at:
            try:
                # shortcut: three catalog queries per applied rule on the page (100 rows at most), read the
                # page's labels in one query if the list gets slow.
                # Savepoint: the database user may not be allowed into the rule's schema
                with transaction.atomic():
                    masked = obj.is_masked()
            except DatabaseError as e:
                return format_html('<span style="color: red;">⚠️ {}</span>', e)
            if not masked:
                return format_html(
                    '<span style="color: red;">{}</span>', "⚠️ Not masked with this rule's function, apply again"
                )
            applied_at = template_localtime(obj.applied_at).strftime("%Y-%m-%d %H:%M")
            return format_html('<span style="color: blue;">✅ Applied {}</span>', applied_at)
        elif obj.enabled:
            return format_html('<span style="color: orange;">{}</span>', "⏳ Ready to Apply")
        else:
            return format_html('<span style="color: gray;">{}</span>', "⏸️ Disabled")

    @admin.action(description="Enable selected rules (mark as ready to apply)", permissions=["change"])
    def enable_selected_rules(self, request: HttpRequest, queryset: QuerySet) -> None:
        count = queryset.filter(enabled=False).update(enabled=True)
        if count > 0:
            self.message_user(request, f"✅ Enabled {count} rule(s) - ready to apply to database")
        else:
            self.message_user(request, "No rules were enabled", level=messages.WARNING)

    @admin.action(description="Disable selected rules (removes from database if applied)", permissions=["change"])
    def disable_selected_rules(self, request: HttpRequest, queryset: QuerySet) -> None:
        rules = list(queryset.filter(enabled=True))
        if not rules:
            self.message_user(request, "No rules were disabled", level=messages.WARNING)
            return
        with transaction.atomic(), self._removing_masks(request, rules):
            for rule in rules:
                rule.enabled = False
                rule.save()  # This triggers the signal to remove security label
        self.message_user(request, f"⏸️ Disabled {len(rules)} rule(s)")

    def save_model(self, request, obj, form, change):
        with self._removing_masks(request, [obj]):
            super().save_model(request, obj, form, change)

    def delete_model(self, request, obj):
        with self._removing_masks(request, [obj]):
            super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        rules = list(queryset)
        with transaction.atomic(), self._removing_masks(request, rules):
            for rule in rules:
                rule.delete()

    @contextmanager
    def _removing_masks(self, request, rules):
        """Log who removes the masks of these rules, and tell them what the database refused"""
        for rule in rules:
            rule._unmasked_by = request.user.get_username()
        yield
        failures = [(rule, vars(rule).pop("_unmask_error", None)) for rule in rules]
        errors = [f"{rule}: {error}" for rule, error in failures if error]
        if errors:
            message = f"❌ Failed to remove the mask of {len(errors)} rule(s): {_summary(errors)}"
            self.message_user(request, message, level=messages.ERROR)

    @admin.action(
        description="🚀 Apply selected rules to database (⚠️ modifies database - only enabled rules)",
        permissions=["change"],
    )
    def apply_rules_to_database(self, request: HttpRequest, queryset: QuerySet) -> None:
        """Apply selected enabled rules to the database"""
        enabled_rules = queryset.filter(enabled=True)
        if not enabled_rules.exists():
            self.message_user(request, "❌ No enabled rules selected. Please enable rules first.", level=messages.ERROR)
            return

        if not validate_anon_extension():
            self.message_user(
                request,
                "❌ PostgreSQL Anonymizer extension is not available. Please run 'python manage.py anon_init' first.",
                level=messages.ERROR,
            )
            return

        applied, errors = apply_rules(enabled_rules)

        if applied:
            self.message_user(request, f"Applied {len(applied)} rule(s) to the database")
            for message in uninitialized_mask_messages(applied):
                self.message_user(request, message, level=messages.WARNING)
        if errors:
            message = f"❌ Failed to apply {len(errors)} rule(s): {_summary(errors)}"
            self.message_user(request, message, level=messages.ERROR)

        create_operation_log(
            operation="apply",
            user=request.user.get_username(),
            details={
                "applied_count": len(applied),
                "errors": errors,
                "source": "admin_interface",
                "rules_selected": list(enabled_rules.values_list("id", flat=True)),
            },
            success=not errors,
            error_message=errors[0] if errors else "",
        )


@admin.register(MaskedRole)
class MaskedRoleAdmin(admin.ModelAdmin):
    list_display = ("role_name", "is_applied", "created_at")
    list_filter = ("is_applied",)
    readonly_fields = ("is_applied", "created_at")


@admin.register(MaskingPreset)
class MaskingPresetAdmin(admin.ModelAdmin):
    list_display = ("name", "rules_count", "created_at")
    filter_horizontal = ("rules",)
    readonly_fields = ("created_at",)
    actions = ("export_preset_yaml",)

    @admin.display(description="Rules")
    def rules_count(self, obj: MaskingPreset) -> int:
        return obj.rules.count()

    def has_view_rules_permission(self, request: HttpRequest) -> bool:
        site = self.admin_site  # a project can register its own class for rules
        return site.is_registered(MaskingRule) and site.get_model_admin(MaskingRule).has_view_permission(request)

    @admin.action(description="Export preset as YAML", permissions=["view_rules"])  # a rule can contain a salt
    def export_preset_yaml(self, request: HttpRequest, queryset: QuerySet) -> HttpResponse | None:
        """Download one preset in the format that anon_load_yaml reads"""
        if queryset.count() != 1:
            self.message_user(request, "Please select only one preset to export", level=messages.ERROR)
            return None

        preset = queryset.first()
        rules = [
            {
                "table": rule.table_name,
                "column": rule.column_name,
                "function": rule.function_expr,
                "enabled": rule.enabled,
                "notes": rule.notes,
            }
            for rule in preset.rules.all()
        ]
        response = HttpResponse(yaml.dump(rules), content_type="application/x-yaml")
        response["Content-Disposition"] = content_disposition_header(True, f"{preset.name}.yaml")
        return response


@admin.register(MaskingLog)
class MaskingLogAdmin(admin.ModelAdmin):
    """Read-only audit log: entries are created by operations and never edited or deleted"""

    list_display = ("timestamp", "operation", "success", "user", "short_details")
    list_filter = ("operation", "success", "timestamp")
    readonly_fields = ("operation", "details", "success", "error_message", "user", "timestamp")
    search_fields = ("user", "error_message")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Details")
    def short_details(self, obj: MaskingLog) -> str:
        return Truncator(obj.details or "-").chars(100)
