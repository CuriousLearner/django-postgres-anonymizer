import logging

from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, models, router, transaction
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


class MaskingRuleQuerySet(models.QuerySet):
    """Reads rules from the database they are written to: a replica can be behind, and misses open transactions"""

    @property
    def db(self):
        return self._db or router.db_for_write(self.model, **self._hints)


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

    objects = MaskingRuleQuerySet.as_manager()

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
        return set(column_labels(self.table_name, self.column_name).values()) == {mask_label(self)}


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

    name = models.CharField(max_length=100, unique=True)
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
        ("role", "Masked Role Set Up"),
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
        return f"{self.get_operation_display()}{'' if self.success else ' (failed)'} - {self.timestamp}"


logger = logging.getLogger(__name__)


@receiver(pre_save, sender=MaskingRule)
def track_rule_changes(sender, instance, using, update_fields=None, **kwargs):
    """Remember the rule as it was before the save, and clear applied_at if its target or function changes"""
    old = instance._before_save = (
        MaskingRule.objects.using(using).filter(pk=instance.pk).first() if instance.pk else None
    )
    if not update_fields:
        # The rule can have been applied or disabled since it was read. A copy of a rule brings no mask with it
        instance.applied_at = old and old.applied_at
    # The database keeps the old label until the rule is applied again
    label_fields = {"table_name", "column_name", "function_expr"}
    if update_fields and "applied_at" not in update_fields:  # a rule can be edited while anon_apply applies it
        label_fields.intersection_update(update_fields)
    if old and any(getattr(old, field) != getattr(instance, field) for field in label_fields):
        instance.applied_at = None
        if update_fields:  # this save can leave applied_at out
            MaskingRule.objects.using(using).filter(pk=instance.pk).update(applied_at=None)


@receiver(post_save, sender=MaskingRule)
def handle_rule_disabled(sender, instance, using, **kwargs):
    """Remove the security label of a rule that has just been disabled. Enabling a rule only stages it"""
    old = instance._before_save  # its label is on the column. The same save can edit the rule
    if not (old and old.enabled and using == router.db_for_write(MaskingRule)):  # a copy elsewhere has no label
        return
    # Ask the database: the object can be an older copy that saves other fields
    if MaskingRule.objects.filter(pk=instance.pk, enabled=False).update(applied_at=None):
        _remove_mask(old, "rule_disabled", instance)


@receiver(post_delete, sender=MaskingRule)
def handle_rule_deleted(sender, instance, using, **kwargs):
    """Remove the security label of a deleted rule, as disabling it does"""
    # A disabled rule's label was removed when it was disabled, and a copy in another database has none
    if instance.enabled and using == router.db_for_write(MaskingRule):
        _remove_mask(instance, "rule_deleted", instance)


def _remove_mask(rule, source, instance):
    """Remove the rule's label from its column and log it. A mask with another function stays, such as one set in SQL.

    Another applied rule can cover a table that loses its label: a rule on a table above it, or one that
    names the same table in another way. That rule's label is put there instead, so the column keeps a mask.
    MaskingRuleAdmin reads from ``instance``, the object that is saved or deleted, why a mask stays.
    """
    error, covered_by = "", []
    try:
        # Savepoint: a failed statement must not abort the transaction the rule is saved or deleted in
        with transaction.atomic(), connection.cursor() as cursor:
            labels = column_labels(rule.table_name, rule.column_name)
            if not any(labels.values()):  # a column that was renamed has its mask under the new name
                rule = instance
                labels = column_labels(rule.table_name, rule.column_name)
            unlabeled = [table_ref for table_ref, label in labels.items() if label == mask_label(rule)]
            if any(label and " WITH " in label.upper() and label != mask_label(rule) for label in labels.values()):
                instance._unmask_error = (
                    "the mask with another function stays. If no other rule needs it, remove it with "
                    f"anon_drop --table {rule.table_name} --column {rule.column_name}"
                )
                logger.warning("%s: %s", rule, instance._unmask_error)
            if not unlabeled:
                return
            for table_ref in unlabeled:
                cursor.execute(generate_remove_anonymization_sql(table_ref, rule.column_name))
            covered_by = _relabel(cursor, unlabeled, rule)
    except DatabaseError as e:
        # Don't break the save or the delete. The savepoint undid the removal: the column keeps its mask
        error = instance._unmask_error = str(e)
        logger.error("Failed to remove security label for %s: %s", rule, e)
    details = {"table": rule.table_name, "column": rule.column_name, "source": source}
    if covered_by:
        details["covered_by"] = covered_by
    create_operation_log(
        "drop", user=getattr(instance, "_unmasked_by", None), details=details, success=not error, error_message=error
    )


def _relabel(cursor, unlabeled, removed_rule) -> list[str]:
    """Label the tables that just lost ``removed_rule``'s label for the applied rules that cover them.

    Returns those rules as text. ``unlabeled`` holds quoted table references, as label_targets() returns.
    """
    others = {
        _table_ref(other.table_name): other
        for other in MaskingRule.objects.filter(enabled=True, column_name=removed_rule.column_name)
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
        if not (other.applied_at or any(column_labels(other.table_name, other.column_name).values())):
            continue  # never applied. An edited rule counts as not applied too, but its old label is still there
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
