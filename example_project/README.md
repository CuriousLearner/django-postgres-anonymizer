# Django PostgreSQL Anonymizer Example Project

This example project demonstrates how to integrate and use django-postgres-anonymizer in a Django application.

## Features Demonstrated

- **Sample Models**: Customer, Order, Payment, SupportTicket, and UserActivity models with realistic PII data
- **Anonymization Rules**: Examples of creating and applying masking rules
- **Presets**: Loading and using pre-built anonymization presets
- **Admin Integration**: Django admin interface with anonymization actions
- **Interactive Demo**: Web interface to explore anonymization features
- **Context Managers**: Temporary anonymized data access with `anonymized_data()`
- **Decorators**: Function and class-based view decorators for automatic anonymization
- **Function Validation**: Checking the syntax of anonymization functions
- **Data Comparison**: Side-by-side comparison of original vs anonymized data
- **Environment Configuration**: Environment-based settings for different deployment scenarios

## Setup Instructions

### Prerequisites

1. **PostgreSQL with Anonymizer Extension**

   ```bash
   # Install PostgreSQL and the anonymizer extension
   # See https://postgresql-anonymizer.readthedocs.io/en/latest/installation/
   ```

2. **Python Dependencies**

   ```bash
   pip install -e .. "psycopg[binary]"  # Install django-postgres-anonymizer and a PostgreSQL driver
   ```

### Database Setup

1. **Create Database**

   ```bash
   createdb postgres_anon_example
   ```

2. **Configure Environment Variables** (optional)

   ```bash
   export DB_NAME=postgres_anon_example
   export DB_USER=postgres
   export DB_PASSWORD=your_password
   export DB_HOST=localhost
   export DB_PORT=5432
   ```

3. **Run Migrations**

   ```bash
   python manage.py migrate
   ```

4. **Create Superuser**

   ```bash
   python manage.py createsuperuser
   ```

### Initialize Anonymizer

1. **Initialize PostgreSQL Anonymizer Extension**

   ```bash
   python manage.py anon_init
   ```

2. **Load Sample Presets** (optional)

   ```bash
   python manage.py anon_load_yaml django_auth
   ```

### Run the Demo

1. **Start Development Server**

   ```bash
   python manage.py runserver
   ```

2. **Access the Application**
   - Demo homepage: <http://localhost:8000/>
   - Django Admin: <http://localhost:8000/admin/>
   - Sample data: <http://localhost:8000/sample/>
   - Anonymization demo: <http://localhost:8000/sample/anonymization-demo/>

## Demo Workflow

### 1. Create Sample Data

Log in as a superuser, visit `/sample/demo-data/` and submit the form.

### 2. Explore the Data

- Browse customers at `/sample/customers/`
- View orders at `/sample/orders/`
- Check the Django admin at `/admin/`

### 3. Set Up Anonymization

Visit `/sample/anonymization-demo/` to:

- Create sample masking rules
- See the presets you loaded
- View schema information

Compare real and masked data at `/sample/masking-comparison/`.

### 4. Apply Anonymization

```bash
# Dry run to see what would be anonymized
python manage.py anon_apply --dry-run

# Apply anonymization rules
python manage.py anon_apply

# Check status
python manage.py anon_status
```

### 5. Export Anonymized Data

```bash
# Create anonymized database dump
python manage.py anon_dump anonymized_data.sql

# View the generated SQL file
head -n 50 anonymized_data.sql
```

## Key Features Demonstrated

### Models with PII Data

The sample app includes models with various types of sensitive data:

- **Customer**: SSN, address, phone, financial information
- **Order**: Shipping addresses, notes with potential PII
- **Payment**: Card information, billing addresses
- **SupportTicket**: Customer communications, internal notes
- **UserActivity**: IP addresses, session data, location info

### Anonymization Strategies

1. **Email Masking**: Replace with fake emails
2. **SSN Anonymization**: Generate fake SSNs
3. **Address Scrambling**: Use fake addresses
4. **Text Replacement**: Replace notes with random words
5. **Numeric Noise**: Add statistical noise to financial data
6. **Partial Masking**: Show only first/last characters

### Management Commands

All django-postgres-anonymizer management commands are available:

```bash
# Initialize extension
python manage.py anon_init

# Apply anonymization rules
python manage.py anon_apply [--table TABLE] [--dry-run]

# Check anonymization status
python manage.py anon_status [-v 2]

# Create anonymized dump
python manage.py anon_dump output.sql [--format FORMAT]

# Load rules from YAML
python manage.py anon_load_yaml preset.yaml [--preset-name NAME]

# Validate existing rules
python manage.py anon_validate

# Drop anonymization
python manage.py anon_drop [--confirm]
```

### Admin Interface

The Django admin provides:

- Rule management with bulk actions
- Preset creation and YAML export
- The log of anonymization operations

## Security Considerations

This example project demonstrates security best practices:

1. **Function Validation**: Masking functions are checked for syntax mistakes
2. **SQL Injection Prevention**: Rule fields are quoted in generated SQL and the extension validates each masking rule. Editing rules is a privileged action.
3. **Role-Based Access**: Separate roles for anonymized data access
4. **Audit Logging**: Commands and admin actions that change masks are recorded in `MaskingLog`

## Customization

### Adding Custom Models

1. Create your models with PII data
2. Add them to `INSTALLED_APPS`
3. Create anonymization rules in the admin or via YAML
4. Test with `anon_apply --dry-run`

### Custom Anonymization Functions

Put your own masking functions in a schema of your own, and tell the extension to trust it:

```sql
CREATE SCHEMA masks;
SECURITY LABEL FOR anon ON SCHEMA masks IS 'TRUSTED';

CREATE FUNCTION masks.department_code()
RETURNS TEXT AS $$
SELECT 'DEPT-' || lpad((random() * 999)::INT::TEXT, 3, '0');
$$ LANGUAGE SQL;
```

Set `"ALLOW_CUSTOM_FUNCTIONS": True` in `POSTGRES_ANON` to use `masks.department_code()` in a rule. Don't create functions in the `anon` schema: PostgreSQL then refuses `DROP EXTENSION anon`, which upgrading the extension needs.

### Environment-Specific Settings

Use different settings for development, staging, and production:

```python
# settings_production.py
POSTGRES_ANON = {
    "ENABLED": True,  # Without this the middleware masks nobody
    "VALIDATE_FUNCTIONS": True,  # Always validate
    "ALLOW_CUSTOM_FUNCTIONS": False,  # Restrict to built-in functions
    "MASKED_GROUPS": ["qa_team", "external_auditors"],  # Multiple groups for production
}
```

## Troubleshooting

### Common Issues

1. **Extension Not Found**

   ```
   ERROR: extension "anon" is not available
   ```

   Solution: Install postgresql-anonymizer extension

2. **Permission Errors**

   ```
   ERROR: permission denied to create extension "anon"
   ```

   Solution: Run as superuser or grant necessary permissions

## Next Steps

- Explore the source code in `../django_postgres_anon/`
- Read the full documentation
- Try creating custom anonymization rules
- Test with your own data models
- Consider security implications for your use case

## Support

For issues and questions:

- Check the main project README
- Review the test suite for examples
- Open issues on GitHub
