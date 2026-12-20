"""Comprehensive tests for anonymization functionality: utils, context managers, decorators"""

from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError
from django.test import TestCase

from django_postgres_anon.decorators import use_anonymized_data
from django_postgres_anon.mixins import AnonymizedDataMixin
from django_postgres_anon.utils import (
    check_table_exists,
    generate_anonymization_sql,
    generate_remove_anonymization_sql,
    get_table_columns,
    quote_ident,
    suggest_anonymization_functions,
    validate_anon_extension,
    validate_function_syntax,
)

# =============================================================================
# UTILITY FUNCTIONS TESTS
# =============================================================================


class TestAnonymizationUtilities(TestCase):
    """Test core anonymization utility functions"""

    def test_validates_common_anon_functions(self):
        """Users need to know their function syntax is valid"""
        # Valid functions
        assert validate_function_syntax("anon.fake_email()")
        assert validate_function_syntax("anon.fake_first_name()")
        assert validate_function_syntax("anon.partial(col, 2, '***', 2)")
        assert validate_function_syntax("anon.hash(column_name)")

        # Invalid functions
        assert not validate_function_syntax("")
        assert not validate_function_syntax("not_anon_function()")
        assert not validate_function_syntax("anon.fake_email")  # Missing parentheses
        assert not validate_function_syntax("DROP TABLE users")

    def test_function_validation_security_checks(self):
        """Function validation rejects dangerous patterns"""
        dangerous_patterns = [
            "anon.fake_email();DROP",
            "anon.fake_email()--comment",
            "anon.fake_email()/*comment*/",
            "anon.fake_email()DELETE",
            "anon.fake_email(args) extra",  # doesn't end with )
        ]

        for pattern in dangerous_patterns:
            assert not validate_function_syntax(pattern)

    def test_suggests_appropriate_functions_for_data_types(self):
        """Users want smart suggestions for their data"""
        # Email fields
        suggestions = suggest_anonymization_functions("varchar", "email")
        assert any("email" in s.lower() for s in suggestions)

        # Name fields
        suggestions = suggest_anonymization_functions("text", "first_name")
        assert any("first_name" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("varchar", "last_name")
        assert any("last_name" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("text", "username")
        assert any("username" in s.lower() or "name" in s.lower() for s in suggestions)

        # Phone fields
        suggestions = suggest_anonymization_functions("varchar", "phone_number")
        assert any("phone" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("text", "tel")
        assert any("phone" in s.lower() for s in suggestions)

        # Location fields
        suggestions = suggest_anonymization_functions("varchar", "address")
        assert any("address" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("text", "city")
        assert any("city" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("varchar", "state")
        assert any("state" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("text", "zip_code")
        assert any("zip" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("varchar", "country")
        assert any("country" in s.lower() for s in suggestions)

        # Financial fields
        suggestions = suggest_anonymization_functions("varchar", "ssn")
        assert "anon.random_number_with_format('###-##-####')" in suggestions

        suggestions = suggest_anonymization_functions("text", "credit_card")
        assert any("card" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("varchar", "iban")
        assert any("iban" in s.lower() for s in suggestions)

        # Various data types for coverage
        suggestions = suggest_anonymization_functions("date", "birth_date")
        assert any("date" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("timestamp", "created_at")
        assert any("date" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("text", "company")
        assert any("company" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("text", "description")
        assert any("lorem" in s.lower() for s in suggestions)

        # Numeric types
        suggestions = suggest_anonymization_functions("integer", "user_id")
        assert len(suggestions) > 0

        suggestions = suggest_anonymization_functions("bigint", "count")
        assert any("int" in s.lower() or "noise" in s.lower() for s in suggestions)

        suggestions = suggest_anonymization_functions("decimal", "price")
        assert any("noise" in s.lower() for s in suggestions)

    def test_generates_correct_sql(self):
        """Identifiers are quoted and the masking expression is escaped inside the label literal"""
        rule = MagicMock()
        rule.table_name = "users"
        rule.column_name = "email"
        rule.get_rendered_function.return_value = "anon.partial(\"email\", 2, '***', 2)"

        assert generate_anonymization_sql(rule) == (
            'SECURITY LABEL FOR anon ON COLUMN "users"."email" '
            "IS 'MASKED WITH FUNCTION anon.partial(\"email\", 2, ''***'', 2)'"
        )
        assert generate_remove_anonymization_sql("users", "email") == (
            'SECURITY LABEL FOR anon ON COLUMN "users"."email" IS NULL'
        )
        assert generate_remove_anonymization_sql("app.users", "email") == (
            'SECURITY LABEL FOR anon ON COLUMN "app"."users"."email" IS NULL'
        )

    def test_quote_ident_escapes_embedded_quotes(self):
        assert quote_ident("email") == '"email"'
        assert quote_ident('we"ird') == '"we""ird"'


class TestDatabaseOperations(TestCase):
    """Test database operation utilities"""

    def test_checks_extension_availability(self):
        """Users need to know if PostgreSQL anonymizer is available"""
        assert validate_anon_extension() is True

    def test_table_operations_error_handling(self):
        """Database operations handle errors gracefully"""
        # Test with non-existent table - should return empty list
        result = get_table_columns("nonexistent_table_xyz123")
        assert result == []

    def test_get_table_columns_raises_db_error(self):
        """A database error surfaces instead of looking like a table without columns"""
        with patch("django_postgres_anon.utils.connection.cursor") as mock_cursor:
            mock_cursor.side_effect = DatabaseError("Database error")
            with pytest.raises(DatabaseError, match="Database error"):
                get_table_columns("any_table")

    def test_validate_anon_extension_handles_db_error(self):
        """validate_anon_extension handles database errors gracefully"""
        with patch("django_postgres_anon.utils.connection.cursor") as mock_cursor:
            mock_cursor.side_effect = Exception("Database error")
            result = validate_anon_extension()
            assert result is False  # Should return False on exception

    def test_table_operations(self):
        """Users can check table existence and get columns"""
        # Test with real database tables
        # auth_user table should exist in Django
        assert check_table_exists("auth_user") is True

        # Test non-existent table
        result = check_table_exists("nonexistent_table_xyz")
        assert result is False

        # Test get columns - auth_user should have columns
        columns = get_table_columns("auth_user")
        assert "email" in [column["column_name"] for column in columns]

    def test_check_table_exists_raises_db_error(self):
        """A database error surfaces instead of looking like a missing table"""
        with patch("django_postgres_anon.utils.connection.cursor") as mock_cursor:
            mock_cursor.side_effect = DatabaseError("Database error")
            with pytest.raises(DatabaseError, match="Database error"):
                check_table_exists("any_table")

    def test_function_suggestions_for_username_columns(self):
        """System suggests appropriate functions for username patterns"""
        suggestions = suggest_anonymization_functions("varchar", "user_name")
        assert "anon.dummy_username()" in suggestions

    def test_function_suggestions_for_generic_name_columns(self):
        """System suggests name functions for generic name columns"""
        suggestions = suggest_anonymization_functions("varchar", "full_name")
        assert "anon.dummy_name()" in suggestions

    def test_function_suggestions_for_text_fields_with_generic_content(self):
        """System suggests appropriate functions for generic text fields"""
        suggestions = suggest_anonymization_functions("text", "content")
        assert "anon.random_string(10)" in suggestions
        assert "anon.partial({col}, 2, '***', 2)" in suggestions

    @pytest.mark.django_db
    def test_operation_log_creation_with_defaults(self):
        """Operation logging works with default parameters"""
        from django_postgres_anon.utils import create_operation_log

        log = create_operation_log("test_operation")
        assert log.operation == "test_operation"
        assert log.user == ""  # Default empty string
        assert log.success is True  # Default True
        assert log.error_message == ""  # Default empty string

    @pytest.mark.django_db
    def test_operation_log_creation_with_custom_parameters(self):
        """Operation logging works with custom parameters"""
        from django_postgres_anon.utils import create_operation_log

        log = create_operation_log(
            operation="apply",
            user="testuser",
            details={"rules": 5},
            success=False,
            error_message="Something went wrong",
        )
        assert log.operation == "apply"
        assert log.user == "testuser"
        assert log.details == {"rules": 5}
        assert log.success is False
        assert log.error_message == "Something went wrong"

    @pytest.mark.django_db
    def test_operation_log_with_none_user_parameter(self):
        """Operation logging handles None user parameter correctly"""
        from django_postgres_anon.utils import create_operation_log

        log = create_operation_log("test_operation", user=None)
        assert log.user == ""  # None should be converted to empty string


# =============================================================================
# DECORATORS TESTS
# =============================================================================


class TestAnonymizationDecorators(TestCase):
    """Test anonymization decorators"""

    @patch("django_postgres_anon.decorators.anonymized_data")
    def test_use_anonymized_data_decorator_wraps_function(self, mock_context):
        """Decorator automatically wraps function execution"""
        mock_context.return_value.__enter__.return_value = None
        mock_context.return_value.__exit__.return_value = None

        @use_anonymized_data
        def test_function():
            return "result"

        result = test_function()
        assert result == "result"
        mock_context.assert_called_once()

    @patch("django_postgres_anon.decorators.anonymized_data")
    def test_use_anonymized_data_with_custom_role(self, mock_context):
        """Decorator accepts custom role names"""
        mock_context.return_value.__enter__.return_value = None
        mock_context.return_value.__exit__.return_value = None

        @use_anonymized_data("custom_role")
        def test_function():
            return "result"

        result = test_function()
        assert result == "result"
        mock_context.assert_called_once_with(role_name="custom_role", auto_create=True)

    def test_decorator_preserves_function_metadata(self):
        """Decorators preserve original function names and docstrings"""

        @use_anonymized_data
        def documented_function():
            """This function has documentation"""
            return "result"

        assert documented_function.__name__ == "documented_function"
        assert "documentation" in documented_function.__doc__


class TestAnonymizedDataMixin(TestCase):
    """Test the mixin for class-based views"""

    @patch("django_postgres_anon.mixins.anonymized_data")
    def test_mixin_wraps_dispatch_method(self, mock_context):
        """Mixin automatically anonymizes data for all view methods"""
        mock_context.return_value.__enter__.return_value = None
        mock_context.return_value.__exit__.return_value = None

        class BaseView:
            def dispatch(self, request, *args, **kwargs):
                return "view_result"

        class TestView(AnonymizedDataMixin, BaseView):
            pass

        view = TestView()
        request = MagicMock()
        result = view.dispatch(request)

        assert result == "view_result"
        mock_context.assert_called_once_with(role_name=None, auto_create=True)

    @patch("django_postgres_anon.mixins.anonymized_data")
    def test_mixin_uses_custom_role_if_specified(self, mock_context):
        """Mixin uses custom role names when specified"""
        mock_context.return_value.__enter__.return_value = None
        mock_context.return_value.__exit__.return_value = None

        class BaseView:
            def dispatch(self, request, *args, **kwargs):
                return "view_result"

        class TestView(AnonymizedDataMixin, BaseView):
            anonymized_role = "custom_view_role"

        view = TestView()
        request = MagicMock()
        view.dispatch(request)

        mock_context.assert_called_once_with(role_name="custom_view_role", auto_create=True)


# =============================================================================
# INTEGRATION TESTS
# =============================================================================


class TestAnonymizationIntegration(TestCase):
    """Test integration between anonymization components"""

    @patch("django_postgres_anon.decorators.anonymized_data")
    def test_decorator_works_with_class_methods(self, mock_context):
        """Decorator works on class methods"""
        mock_context.return_value.__enter__.return_value = None
        mock_context.return_value.__exit__.return_value = None

        class DataProcessor:
            @use_anonymized_data
            def process_sensitive_data(self):
                return "processed"

        processor = DataProcessor()
        result = processor.process_sensitive_data()
        assert result == "processed"
        mock_context.assert_called_once()
