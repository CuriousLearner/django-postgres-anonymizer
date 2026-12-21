import logging

from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, models, transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.utils import (
    column_labels,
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

    try:
        # Savepoint: a failed statement must not abort the transaction the rule is saved in
        with transaction.atomic(), connection.cursor() as cursor:
            for table_ref in label_targets(cursor, instance.table_name, instance.column_name):
                cursor.execute(generate_remove_anonymization_sql(instance.table_name, instance.column_name, table_ref))
        logger.info("Removed security label for disabled rule %s", instance)
    except DatabaseError as e:
        # Don't break the save; the table or column may no longer exist
        logger.error("Failed to remove security label for disabled rule %s: %s", instance, e)
