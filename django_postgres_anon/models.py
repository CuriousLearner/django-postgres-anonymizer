import logging

from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, models, transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.utils import (
    _is_local_name,
    _table_ref,
    column_labels,
    create_operation_log,
    generate_anonymization_sql,
    generate_remove_anonymization_sql,
    label_targets,
    mask_label,
    quote_ident,
    validate_function_syntax,
)


class MaskingRule(models.Model):
    """Store masking rules for database columns"""

    table_name = models.CharField(max_length=128, help_text="Database table name")
    column_name = models.CharField(max_length=128, help_text="Column to mask")
    function_expr = models.CharField(
        max_length=512,
        help_text='Anonymization function (e.g., "anon.fake_email()" or "anon.partial({col}, 2, \'***\', 2)")',
    )
    enabled = models.BooleanField(default=True)
    notes = models.TextField(blank=True, help_text="Internal notes about this rule")

    # Tracking
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    applied_at = models.DateTimeField(null=True, blank=True, help_text="When rule was last applied")

    class Meta:
        unique_together = ("table_name", "column_name")
        ordering = ["table_name", "column_name"]

    def __str__(self) -> str:
        return f"{self.table_name}.{self.column_name}"

    def clean(self) -> None:
        """Validate the masking rule"""
        # Check for problematic column names that could cause SQL issues
        if not self.column_name or not self.column_name.strip():
            raise ValidationError("Column name cannot be empty or whitespace only")
        # Same check as loading and applying rules, so the admin form rejects what apply would refuse
        if get_anon_setting("VALIDATE_FUNCTIONS") and not validate_function_syntax(self.function_expr):
            raise ValidationError({"function_expr": "Invalid anonymization function expression"})

    def get_rendered_function(self) -> str:
        """Get function expression with {col} placeholder replaced"""
        return self.function_expr.replace("{col}", quote_ident(self.column_name))

    def mark_applied(self) -> None:
        """Mark rule as applied"""
        self.applied_at = timezone.now()
        self.save(update_fields=["applied_at"])

    def is_masked(self) -> bool:
        """Whether the column carries this rule's label right now, in this table and in the tables below it.

        applied_at only records the last apply: the label goes with a column that is dropped and
        recreated, a partition added since has none, and a label can be removed or replaced outside
        this app.
        """
        return all(label == mask_label(self) for label in column_labels(self.table_name, self.column_name))


class MaskedRole(models.Model):
    """Database roles for dynamic masking"""

    role_name = models.CharField(max_length=64, unique=True, default="masked_reader")
    is_applied = models.BooleanField(default=False)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.role_name

    class Meta:
        ordering = ["role_name"]


class MaskingPreset(models.Model):
    """Pre-defined rule sets for common scenarios"""

    PRESET_CHOICES = [
        ("django_auth", "Django Auth User"),
        ("ecommerce", "E-commerce"),
        ("finance", "Financial Data"),
        ("healthcare", "Healthcare/Medical"),
        ("education", "Education"),
        ("social_media", "Social Media"),
        ("custom", "Custom"),
    ]

    name = models.CharField(max_length=100, unique=True)
    preset_type = models.CharField(max_length=50, choices=PRESET_CHOICES, default="custom")
    description = models.TextField(blank=True)
    rules = models.ManyToManyField(MaskingRule, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.name

    class Meta:
        ordering = ["name"]


class MaskingLog(models.Model):
    """Log of anonymization operations"""

    OPERATION_CHOICES = [
        ("init", "Extension Initialization"),
        ("apply", "Rules Applied"),
        ("drop", "Rules Dropped"),
        ("dump", "Anonymous Dump Created"),
        ("validate", "Rules Validated"),
        ("load_yaml", "Rules Loaded from YAML"),
    ]

    operation = models.CharField(max_length=20, choices=OPERATION_CHOICES)
    details = models.JSONField(default=dict, help_text="JSON details about the operation")
    success = models.BooleanField(default=True)
    error_message = models.TextField(blank=True)
    user = models.CharField(max_length=150, blank=True)  # Username who performed operation
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-timestamp"]

    def __str__(self) -> str:
        status = "✅" if self.success else "❌"
        return f"{status} {self.get_operation_display()} - {self.timestamp}"


logger = logging.getLogger(__name__)


@receiver(pre_save, sender=MaskingRule)
def track_rule_enabled_change(sender, instance, **kwargs):
    """Track if the enabled field is changing, and clear applied_at if the rule's target or function changes"""
    if instance.pk:
        try:
            old_instance = MaskingRule.objects.get(pk=instance.pk)
            instance._enabled_changed = old_instance.enabled != instance.enabled
            instance._was_enabled = old_instance.enabled
            # The database keeps the old label until the rule is applied again
            label_fields = ("table_name", "column_name", "function_expr")
            if any(getattr(old_instance, f) != getattr(instance, f) for f in label_fields):
                instance.applied_at = None
        except MaskingRule.DoesNotExist:
            instance._enabled_changed = False
            instance._was_enabled = False
    else:
        instance._enabled_changed = False
        instance._was_enabled = False


@receiver(post_save, sender=MaskingRule)
def handle_rule_disabled(sender, instance, created, **kwargs):
    """Remove security labels when rule is disabled (if it was applied)"""
    if created or not hasattr(instance, "_enabled_changed") or not instance._enabled_changed:
        return

    # Only handle disable operations (not enable - that should be staging only)
    if not (not instance.enabled and instance._was_enabled):
        return

    # Clear applied_at when rule is disabled since it's no longer applied
    if instance.applied_at:
        MaskingRule.objects.filter(pk=instance.pk).update(applied_at=None)

    _remove_mask(instance, "rule_disabled")


@receiver(post_delete, sender=MaskingRule)
def handle_rule_deleted(sender, instance, **kwargs):
    """Remove the security label of a deleted rule, as disabling it does"""
    # A disabled rule's label was removed when it was disabled
    if instance.enabled:
        _remove_mask(instance, "rule_deleted")


def _remove_mask(rule, source):
    """Remove the rule's label from its column, where it has one, and log it.

    Another applied rule can cover a table that loses its label: a rule on a table above it, or one that
    names the same table in another way. That rule's label is put there instead, so the column keeps a mask.
    """
    error, covered_by = "", []
    try:
        # Savepoint: a failed statement must not abort the transaction the rule is saved or deleted in
        with transaction.atomic(), connection.cursor() as cursor:
            if not any(column_labels(rule.table_name, rule.column_name)):
                return
            unlabeled = label_targets(cursor, rule.table_name, rule.column_name)
            for table_ref in unlabeled:
                cursor.execute(generate_remove_anonymization_sql(rule.table_name, rule.column_name, table_ref))
            covered_by = _relabel(cursor, unlabeled, rule)
    except DatabaseError as e:
        # Don't break the save or the delete. The savepoint undid the removal: the column keeps its mask
        error = str(e)
        logger.error("Failed to remove security label for %s: %s", rule, e)
    details = {"table": rule.table_name, "column": rule.column_name, "source": source}
    if covered_by:
        details["covered_by"] = covered_by
    create_operation_log(
        "drop", user=getattr(rule, "_unmasked_by", None), details=details, success=not error, error_message=error
    )


def _relabel(cursor, unlabeled, removed_rule) -> list[str]:
    """Label the tables that just lost ``removed_rule``'s label for the applied rules that cover them.

    Returns those rules as text. ``unlabeled`` holds quoted table references, as label_targets() returns.
    """
    applied = MaskingRule.objects.filter(enabled=True, column_name=removed_rule.column_name).exclude(applied_at=None)
    others = {
        _table_ref(other.table_name): other
        for other in applied.exclude(pk=removed_rule.pk)
        if _is_local_name(other.table_name)
    }
    if not others:
        return []
    # Only a rule on one of the tables, or on a table above one of them, can cover it
    cursor.execute(
        """
        WITH RECURSIVE above AS (
            SELECT to_regclass(name)::oid AS oid FROM unnest(%s::text[]) AS name
            UNION
            SELECT i.inhparent FROM pg_inherits i JOIN above a ON i.inhrelid = a.oid
        )
        SELECT name FROM unnest(%s::text[]) AS name WHERE to_regclass(name)::oid IN (SELECT oid FROM above)
        """,
        [unlabeled, list(others)],
    )
    covered_by = []
    for (name,) in cursor.fetchall():
        other = others[name]
        cursor.execute(
            """
            SELECT lost FROM unnest(%s::text[]) AS lost
            WHERE to_regclass(lost) IN (SELECT to_regclass(target) FROM unnest(%s::text[]) AS target)
            """,
            [unlabeled, label_targets(cursor, other.table_name, other.column_name)],
        )
        covered = [row[0] for row in cursor.fetchall()]
        for table_ref in covered:
            cursor.execute(generate_anonymization_sql(other, table_ref))
        if covered:
            covered_by.append(str(other))
    return covered_by
