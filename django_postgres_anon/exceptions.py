"""Custom exceptions for django-postgres-anonymizer"""


class AnonymizationError(Exception):
    """Raised when anonymized data access cannot be guaranteed"""
