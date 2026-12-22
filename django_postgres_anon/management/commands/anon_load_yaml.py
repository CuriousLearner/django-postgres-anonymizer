import os
from pathlib import Path

import yaml
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from django_postgres_anon import get_preset_path
from django_postgres_anon.config import get_anon_setting
from django_postgres_anon.models import MaskingPreset, MaskingRule
from django_postgres_anon.utils import create_operation_log, validate_function_syntax


class RulesLoader(yaml.SafeLoader):
    """Refuses a rule with the same key twice. YAML keeps the last one, so a forgotten dash would drop a rule"""

    def construct_mapping(self, node, deep=False):
        keys = [key.value for key, _value in node.value]
        if len(keys) > len(set(keys)):
            raise yaml.constructor.ConstructorError(
                None, None, "The same key twice in one rule. Is a dash missing before the next rule?", node.start_mark
            )
        return super().construct_mapping(node, deep)


class Command(BaseCommand):
    help = "Load anonymization rules from YAML presets"

    def add_arguments(self, parser):
        parser.add_argument("file_path", type=str, help="Path to YAML file or preset name")
        parser.add_argument("--preset-name", type=str, help="Name for the created preset")
        parser.add_argument("--overwrite", action="store_true", help="Overwrite existing rules")
        parser.add_argument("--disable-existing", action="store_true", help="Disable existing rules for same tables")
        parser.add_argument("--dry-run", action="store_true", help="Show what would be loaded without actually loading")

    def handle(self, *args, **options):
        file_path = options["file_path"]
        if not os.path.exists(file_path) or os.path.isdir(file_path):  # an app's folder can have a preset's name
            try:
                file_path = get_preset_path(file_path)
            except FileNotFoundError:
                raise CommandError(f"File not found: {file_path}")

        self.stdout.write(f"📥 Loading rules from: {file_path}")

        try:
            metadata, rules_data = self._read_yaml(file_path)
            rules_data = self._validate_rules(rules_data)
            rules_to_disable = self._rules_to_disable(rules_data) if options["disable_existing"] else []

            if options["dry_run"]:
                created, updated = self._rules_to_save(rules_data, options["overwrite"])
                self._print_dry_run(created + updated, rules_to_disable)
                return

            # One transaction, so a failed load cannot leave rules disabled and their columns unmasked
            with transaction.atomic():
                for rule in rules_to_disable:
                    rule.enabled = False
                    rule.save()  # Triggers the signal that removes the rule's security label
                if rules_to_disable:
                    self.stdout.write(f"🔄 Disabled {len(rules_to_disable)} existing rules")

                preset = self._get_preset(options["preset_name"], metadata, file_path)
                # After the preset: its unique name makes a second load of the same file wait for the first one
                created, updated = self._rules_to_save(rules_data, options["overwrite"])
                rules = created + updated
                for rule in rules:
                    rule.save()
                    preset.rules.add(rule)
                if created:
                    self.stdout.write(f"✅ Created {len(created)} new rules")
                if updated:
                    self.stdout.write(f"🔄 Updated {len(updated)} existing rules")

            create_operation_log(
                operation="load_yaml",
                details={
                    "file_path": file_path,
                    "preset_name": preset.name,
                    "rules_loaded": len(rules),
                    "overwrite": options["overwrite"],
                    "disable_existing": options["disable_existing"],
                },
            )

        except Exception as e:
            if not options["dry_run"]:
                create_operation_log(
                    operation="load_yaml", success=False, error_message=str(e), details={"file_path": file_path}
                )
            raise CommandError(f"Failed to load YAML: {e}")

        enabled = sum(rule.enabled for rule in rules)
        self.stdout.write(
            self.style.SUCCESS(f"🎉 Loaded {len(rules)} rules: {enabled} enabled, {len(rules) - enabled} disabled")
        )

    def _read_yaml(self, file_path):
        """Return the preset's name and description, when the file has them, and its list of rules"""
        with open(file_path, encoding="utf-8") as f:
            try:
                data = RulesLoader(f).get_single_data()
            except yaml.YAMLError as e:
                raise CommandError(f"Invalid YAML syntax: {e}")

        if not data:
            raise CommandError("YAML file is empty")
        metadata, rules_data = (data, data.get("rules")) if isinstance(data, dict) else ({}, data)
        if not isinstance(rules_data, list):
            raise CommandError("YAML must contain either a list of rules or a preset with a list of 'rules'")
        return metadata, rules_data

    def _validate_rules(self, rules_data):
        """Return the rules with the names of the model's fields, or fail with a list of what is wrong"""
        validated, errors = [], []
        for number, data in enumerate(rules_data, 1):
            if not isinstance(data, dict):
                errors.append(f"Rule {number}: Not a rule: {data!r}")
                continue
            rule = {
                "table_name": data.get("table_name") or data.get("table"),
                "column_name": data.get("column_name") or data.get("column"),
                "function_expr": data.get("function_expr") or data.get("function"),
                "enabled": MaskingRule._meta.get_field("enabled").to_python(data.get("enabled", True)),
                "notes": data.get("notes") or "",
            }
            function_expr = rule["function_expr"]
            names = (rule["table_name"], rule["column_name"])
            if not (all(name and isinstance(name, str) for name in names) and function_expr):
                errors.append(
                    f"Rule {number}: Missing required fields "
                    "(table/table_name, column/column_name, function/function_expr). "
                    "A name that YAML does not read as text, such as 2024 or no, needs quotes"
                )
            elif get_anon_setting("VALIDATE_FUNCTIONS") and not validate_function_syntax(str(function_expr)):
                errors.append(f"Rule {number}: Invalid function syntax: {function_expr}")
            else:
                validated.append(rule)

        if errors:
            self.stdout.write(self.style.ERROR("Validation errors:"))
            for error in errors:
                self.stdout.write(f"  ❌ {error}")
            raise CommandError(f"Found {len(errors)} validation errors")

        self.stdout.write(self.style.SUCCESS(f"✅ Validated {len(validated)} rules"))
        return validated

    def _rules_to_disable(self, rules_data):
        """Enabled rules for the tables being loaded, except the columns being loaded"""
        loaded_columns = {(rule["table_name"], rule["column_name"]) for rule in rules_data}
        table_names = {table_name for table_name, _column_name in loaded_columns}
        return [
            rule
            for rule in MaskingRule.objects.filter(table_name__in=table_names, enabled=True)
            if (rule.table_name, rule.column_name) not in loaded_columns
        ]

    def _rules_to_save(self, rules_data, overwrite):
        """Return the new rules, and the existing ones with the values of the file when ``overwrite`` is on"""
        rules = {(rule.table_name, rule.column_name): rule for rule in MaskingRule.objects.all()}
        created, updated, skipped = [], [], 0
        for data in rules_data:
            key = (data["table_name"], data["column_name"])
            if key not in rules:
                rules[key] = MaskingRule(**data)
                created.append(rules[key])
            elif overwrite:
                for field, value in data.items():
                    setattr(rules[key], field, value)
                updated.append(rules[key])
            else:
                skipped += 1
        if skipped:
            self.stdout.write(f"⏭️ Skipped {skipped} existing rules (use --overwrite to update)")
        return created, updated

    def _get_preset(self, name, metadata, file_path):
        """Create the preset, or reuse the one with the same name"""
        # --preset-name wins over the name in the file, and the file's own name is the last resort
        name = name or metadata.get("name") or Path(file_path).stem
        description = metadata.get("description") or f"Loaded from {Path(file_path).name}"
        preset, created = MaskingPreset.objects.get_or_create(name=name, defaults={"description": description})
        self.stdout.write(f"📋 {'Created' if created else 'Using existing'} preset: {preset.name}")
        return preset

    def _print_dry_run(self, rules, rules_to_disable):
        self.stdout.write(self.style.SUCCESS("\n🔍 DRY RUN SUMMARY"))
        self.stdout.write(f"Would load {len(rules)} rules:")
        for rule in rules:
            status = "✅" if rule.enabled else "⏸️"
            self.stdout.write(f"  {status} {rule} -> {rule.function_expr}")
        if rules_to_disable:
            names = ", ".join(map(str, rules_to_disable))
            self.stdout.write(f"\nWould disable {len(rules_to_disable)} existing rules: {names}")
