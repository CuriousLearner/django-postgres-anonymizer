import logging

import yaml
from django.contrib import admin, messages
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils.html import format_html

from django_postgres_anon.models import MaskedRole, MaskingLog, MaskingPreset, MaskingRule
from django_postgres_anon.utils import apply_rules, create_operation_log, validate_anon_extension

logger = logging.getLogger(__name__)

# Number of failed rules listed in the admin message; the rest are summarised
MAX_ERRORS_SHOWN = 3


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

    list_display = ("table_name", "column_name", "function_expr", "enabled_status", "applied_status", "created_at")
    list_filter = ("enabled", "depends_on_unique", "performance_heavy", "table_name")
    search_fields = ("table_name", "column_name", "function_expr")
    readonly_fields = ("applied_at", "created_at", "updated_at")
    actions = (
        "enable_selected_rules",
        "disable_selected_rules",
        "apply_rules_to_database",
        "mark_rules_for_application",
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
                "fields": ("notes", "depends_on_unique", "performance_heavy"),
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

    @admin.display(description="Rule Status")
    def enabled_status(self, obj: MaskingRule) -> str:
        if obj.enabled:
            return format_html('<span style="color: green;">{}</span>', "✅ Enabled")
        return format_html('<span style="color: orange;">{}</span>', "⏸️ Disabled")

    @admin.display(description="Database Status")
    def applied_status(self, obj: MaskingRule) -> str:
        if obj.applied_at:
            return format_html(
                '<span style="color: blue;">✅ Applied {}</span>', obj.applied_at.strftime("%Y-%m-%d %H:%M")
            )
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
        disabled_count = 0
        failed_count = 0

        for rule in queryset.filter(enabled=True):
            try:
                rule.enabled = False
                rule.save()  # This triggers the signal to remove security label
                disabled_count += 1
            except Exception as e:
                failed_count += 1
                logger.error(f"Failed to disable rule {rule}: {e}")

        if disabled_count > 0:
            message = f"⏸️ Disabled {disabled_count} rule(s) (removed from database if applied)"
            if failed_count > 0:
                message += f" ({failed_count} failed)"
            self.message_user(request, message)
        else:
            self.message_user(request, "No rules were disabled", level=messages.WARNING)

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
        if errors:
            summary = "; ".join(errors[:MAX_ERRORS_SHOWN])
            if len(errors) > MAX_ERRORS_SHOWN:
                summary += f"; and {len(errors) - MAX_ERRORS_SHOWN} more"
            self.message_user(request, f"❌ Failed to apply {len(errors)} rule(s): {summary}", level=messages.ERROR)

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

    @admin.action(description="Check rules ready for database application")
    def mark_rules_for_application(self, request: HttpRequest, queryset: QuerySet) -> None:
        enabled_count = queryset.filter(enabled=True).count()
        total_count = queryset.count()

        if enabled_count == 0:
            self.message_user(
                request,
                "❌ No enabled rules selected. Please enable rules first, then use the 'Apply selected rules to database' action.",
                level=messages.WARNING,
            )
        else:
            self.message_user(
                request,
                f"Info: {enabled_count} of {total_count} selected rules are enabled and ready for application. "
                f"Use the 'Apply selected rules to database' action or run 'python manage.py anon_apply'.",
                level=messages.INFO,
            )


@admin.register(MaskedRole)
class MaskedRoleAdmin(admin.ModelAdmin):
    list_display = ("role_name", "is_applied", "created_at")
    list_filter = ("is_applied",)
    readonly_fields = ("created_at",)


@admin.register(MaskingPreset)
class MaskingPresetAdmin(admin.ModelAdmin):
    list_display = ("name", "preset_type", "rules_count", "is_active", "created_at")
    list_filter = ("preset_type", "is_active")
    filter_horizontal = ("rules",)
    readonly_fields = ("created_at",)
    actions = ("export_preset_yaml", "activate_preset")

    @admin.display(description="Rules")
    def rules_count(self, obj: MaskingPreset) -> int:
        return obj.rules.count()

    @admin.action(description="Export preset as YAML")
    def export_preset_yaml(self, request: HttpRequest, queryset: QuerySet) -> HttpResponse | None:
        if not self._require_single_selection(request, queryset, "export"):
            return None

        preset = queryset.first()
        yaml_content = self._generate_preset_yaml(preset)
        return self._create_yaml_response(yaml_content, preset.name)

    @admin.action(description="Activate preset (deactivates others)", permissions=["change"])
    def activate_preset(self, request: HttpRequest, queryset: QuerySet) -> None:
        if not self._require_single_selection(request, queryset, "activate"):
            return

        preset = self._activate_single_preset(queryset.first())
        self.message_user(request, f"Activated preset: {preset.name}")

    def _require_single_selection(self, request: HttpRequest, queryset: QuerySet, action: str) -> bool:
        """Validate that exactly one preset is selected for the given action"""
        if queryset.count() > 1:
            self.message_user(request, f"Please select only one preset to {action}", level=messages.ERROR)
            return False
        return True

    def _generate_preset_yaml(self, preset: MaskingPreset) -> str:
        """Generate YAML content for a preset's rules"""
        rules_data = [self._serialize_rule(rule) for rule in preset.rules.all()]
        return yaml.dump(rules_data, default_flow_style=False)

    def _serialize_rule(self, rule: MaskingRule) -> dict:
        """Serialize a masking rule to dictionary format for export"""
        return {
            "table": rule.table_name,
            "column": rule.column_name,
            "function": rule.function_expr,
            "enabled": rule.enabled,
            "notes": rule.notes,
            "depends_on_unique": rule.depends_on_unique,
            "performance_heavy": rule.performance_heavy,
        }

    def _create_yaml_response(self, yaml_content: str, filename: str) -> HttpResponse:
        """Create HTTP response for YAML file download"""
        response = HttpResponse(yaml_content, content_type="application/x-yaml")
        response["Content-Disposition"] = f'attachment; filename="{filename}.yaml"'
        return response

    def _activate_single_preset(self, preset: MaskingPreset) -> MaskingPreset:
        """Activate a single preset and deactivate all others"""
        # Deactivate all presets first
        MaskingPreset.objects.update(is_active=False)

        # Activate selected preset
        preset.is_active = True
        preset.save()
        return preset


@admin.register(MaskingLog)
class MaskingLogAdmin(admin.ModelAdmin):
    """Read-only audit log: entries are created by operations and never edited or deleted"""

    list_display = ("timestamp", "operation_display", "success_status", "user", "short_details")
    list_filter = ("operation", "success", "timestamp")
    readonly_fields = ("operation", "details", "success", "error_message", "user", "timestamp")
    search_fields = ("user", "error_message")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Operation")
    def operation_display(self, obj: MaskingLog) -> str:
        """Display operation with appropriate icon for better UX"""
        # Simple icon mapping
        icons = {"init": "🔧", "apply": "✅", "drop": "🗑️", "dump": "📁", "validate": "🔍", "load_yaml": "📥"}
        icon = icons.get(obj.operation, "❓")
        return f"{icon} {obj.get_operation_display()}"

    @admin.display(description="Status")
    def success_status(self, obj: MaskingLog) -> str:
        """Display success status with colored indicators"""
        if obj.success:
            return format_html('<span style="color: green;">{}</span>', "✅ Success")
        return format_html('<span style="color: red;">{}</span>', "❌ Failed")

    @admin.display(description="Details")
    def short_details(self, obj: MaskingLog) -> str:
        """Display truncated details for list view readability"""
        if obj.details:
            details_str = str(obj.details)[:100]
            if len(str(obj.details)) > 100:
                details_str += "..."
            return details_str
        return "-"
