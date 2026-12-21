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

    def test_function_validation_rejects_line_comments_and_trailing_text(self):
        """The extension accepts a -- comment, which would break masked reads of the table"""
        invalid_expressions = [
            "anon.fake_email() -- )",
            "anon.partial(email, 2, '--', 2) -- )",  # the comment follows a string that holds dashes
            "anon.partial(email, 2, 'it''s', 2) -- ')",
            # A quote in a dollar-quoted or escape string, a quoted name or a block comment pairs up with a
            # quote in the trailing comment, so the comment would look like part of a string
            "anon.random_in(ARRAY[$$O'Brien$$, $$Smith$$]) -- it's a demo list (see docs)",
            "anon.partial(email, 2, E'\\'', 2) -- ')",
            "anon.partial(\"we'ird\", 2, 'x', 2) -- ')",
            "anon.fake_email() /* don't */ -- it's )",
            "anon.fake_email(args) extra",  # doesn't end with )
        ]

        for expr in invalid_expressions:
            assert not validate_function_syntax(expr)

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
