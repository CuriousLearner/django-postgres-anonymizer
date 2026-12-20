def suggest_anonymization_functions(data_type: str, column_name: str) -> list[str]:
    """Suggest appropriate anonymization functions based on column type and name."""
    suggestions = []
    column_lower = column_name.lower()

    # Get column-name based suggestions
    name_suggestion = _get_suggestion_by_column_name(column_lower)
    if name_suggestion:
        suggestions.append(name_suggestion)

    # Get data-type based suggestions if no name-based suggestion found
    if not suggestions or data_type in [
        "integer",
        "bigint",
        "smallint",
        "numeric",
        "decimal",
        "real",
        "double precision",
        "date",
        "timestamp",
        "timestamptz",
    ]:
        type_suggestions = _get_suggestions_by_data_type(data_type, column_lower)
        suggestions.extend(type_suggestions)

    # Always add hash option as fallback
    suggestions.append("anon.hash({col})")

    return suggestions


def _get_suggestion_by_column_name(column_lower: str) -> str | None:
    """Get anonymization suggestion based on column name patterns."""
    # Personal information patterns
    if suggestion := _check_personal_info_patterns(column_lower):
        return suggestion

    # Contact information patterns
    if suggestion := _check_contact_patterns(column_lower):
        return suggestion

    # Location patterns
    if suggestion := _check_location_patterns(column_lower):
        return suggestion

    # Financial patterns
    if suggestion := _check_financial_patterns(column_lower):
        return suggestion

    # Business patterns
    if "company" in column_lower or "organization" in column_lower:
        return "anon.fake_company()"

    return None


def _check_personal_info_patterns(column_lower: str) -> str | None:
    """Check for personal information column patterns."""
    if "email" in column_lower:
        return "anon.fake_email()"

    # Name-related patterns
    if any(x in column_lower for x in ["first_name", "fname", "given_name"]):
        return "anon.fake_first_name()"
    if any(x in column_lower for x in ["last_name", "lname", "surname", "family_name"]):
        return "anon.fake_last_name()"
    if "name" in column_lower and "user" in column_lower:
        return "anon.dummy_username()"
    if "name" in column_lower:
        return "anon.dummy_name()"

    return None


def _check_contact_patterns(column_lower: str) -> str | None:
    """Check for contact information column patterns."""
    if any(x in column_lower for x in ["phone", "tel", "mobile", "cell"]):
        return "anon.dummy_phone_number()"
    return None


def _check_location_patterns(column_lower: str) -> str | None:
    """Check for location-related column patterns."""
    if "address" in column_lower:
        return "anon.fake_address()"
    if "city" in column_lower:
        return "anon.fake_city()"
    if "state" in column_lower:
        return "anon.dummy_state_name()"
    if any(x in column_lower for x in ["zip", "postal"]):
        return "anon.dummy_zip_code()"
    if "country" in column_lower:
        return "anon.fake_country()"
    return None


def _check_financial_patterns(column_lower: str) -> str | None:
    """Check for financial information column patterns."""
    if "ssn" in column_lower or "social_security" in column_lower:
        return "anon.random_number_with_format('###-##-####')"
    if any(x in column_lower for x in ["card", "credit", "debit"]):
        return "anon.dummy_credit_card_number()"
    if "iban" in column_lower:
        return "anon.fake_iban()"
    return None


def _get_suggestions_by_data_type(data_type: str, column_lower: str) -> list[str]:
    """Get anonymization suggestions based on data type."""
    suggestions = []

    if data_type in ["text", "varchar", "character varying"]:
        # For text fields, provide content-aware suggestions
        if any(x in column_lower for x in ["note", "comment", "description", "message"]):
            suggestions.append("anon.lorem_ipsum()")
        else:
            suggestions.append("anon.random_string(10)")
            suggestions.append("anon.partial({col}, 2, '***', 2)")

    elif data_type in ["integer", "bigint", "smallint"]:
        suggestions.append("anon.random_int_between(1, 1000)")
        suggestions.append("anon.noise({col}, 0.1)")

    elif data_type in ["numeric", "decimal", "real", "double precision"]:
        suggestions.append("anon.noise({col}, 0.05)")

    elif data_type in ["date", "timestamp", "timestamptz"]:
        suggestions.append("anon.random_date_between('2020-01-01', '2026-12-31')")

    return suggestions
