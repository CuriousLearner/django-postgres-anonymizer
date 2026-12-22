# Security

Django PostgreSQL Anonymizer takes security seriously. This document
outlines security considerations, best practices, and how to report
security issues.

## Security Features

### Function Validation

The PostgreSQL Anonymizer extension validates each masking rule when it
is applied, and refuses rules that chain statements, contain a subquery
or call a function outside a trusted schema. Applying rules reports a
refused rule as failed.

The package also checks function expressions when rules are edited in
the admin, loaded from YAML or applied, to catch mistakes early:

``` python
from django_postgres_anon.utils import validate_function_syntax

validate_function_syntax("anon.fake_email()")  # True
validate_function_syntax("anon.partial(email, 2, '*', 2)")  # True
validate_function_syntax("anon.random_in(ARRAY['CREATED', 'UPDATED'])")  # True
validate_function_syntax("anon.fake_email() -- )")  # False
validate_function_syntax("custom_function()")  # False (unless enabled)
```

**Validation Rules:**

- Functions must be in the `anon` namespace (unless
  `ALLOW_CUSTOM_FUNCTIONS` is enabled)
- Proper PostgreSQL function syntax
- No `--` comments, which the extension accepts but which break masked
  reads of the table

Masking rules decide what masked users see, so editing them is a
privileged action. Only trusted administrators should create or change
rules.

### Role-Based Access Control

Database-level security isolation using PostgreSQL roles:

``` sql
-- What anon_init and the masked role setup do
ALTER DATABASE myapp SET anon.transparent_dynamic_masking = on;
CREATE ROLE masked_reader;
SECURITY LABEL FOR anon ON ROLE masked_reader IS 'MASKED';
GRANT pg_read_all_data TO masked_reader;  -- reads through the masking rules, never writes
```

**What the role gives you:**

- Queries run as the masked role read through the masking rules, and
  the role cannot write
- The role is set with `SET LOCAL ROLE` inside a transaction, so it ends
  with the request, also behind a connection pooler
- If dynamic masking or the role is not set up, the request fails
  instead of returning real data

The masking itself is done by the PostgreSQL Anonymizer extension. Keep
it up to date: its releases fix ways around masking, and this package
refuses to run masked queries on releases older than 3.3.1.

**Views are not masked through their tables.** A view or a materialized
view over a masked table returns the real values to the masked role,
which can read every view. Mask the view's own columns with rules that
name the view as their table.

**Large objects are not masked.** From PostgreSQL 19 on,
`pg_read_all_data` includes them, and masked users read their real
contents. Before that, opening one fails.

**The role does not stop SQL that users write.** A masked user who can
send SQL, for example in a SQL explorer or a report builder, leaves the
role with `RESET ROLE` or `SELECT set_config('role', 'none', true)` and
reads the real data. Keep such pages away from masked users. If they
need SQL, let them connect with a SQL client as a database user of their
own:

``` sql
CREATE ROLE analyst LOGIN PASSWORD '...';
SECURITY LABEL FOR anon ON ROLE analyst IS 'MASKED';
GRANT SELECT ON customers, orders TO analyst;
-- The data behind anon.fake_*(). Repeat this line after upgrading the extension
GRANT SELECT ON ALL TABLES IN SCHEMA anon TO analyst;
```

Use extension 3.4.0 or newer for this. Earlier releases have ways around
the masks for users who write SQL, such as `CREATE TEMP TABLE ... AS
SELECT`.

Do not grant `pg_read_all_data` to such a user. It also opens
PostgreSQL's own catalogs, with samples of the real values in
`pg_statistic` and the password hashes of all database users in
`pg_authid`.

### Audit Logging

The commands that initialize the extension and that apply, drop, dump,
validate or load rules record what they did in `MaskingLog`. Rules
applied from the admin are recorded too, and so is every mask that is
removed by disabling or deleting a rule. When a masked role gets its
read access to every table, that is recorded as well, whether a command
or the first masked request sets the role up. A dry run leaves no entry,
and neither does `anon_apply` without rules or a command that stops
before it starts its work, for example because the extension or a file is
missing, so let scripts check the exit code as well. To read the log:

``` python
from django_postgres_anon.models import MaskingLog

# Removed masks, newest first
MaskingLog.objects.filter(operation="drop")

# Operations that failed
MaskingLog.objects.filter(success=False)
```

**Logged Information:**

- Operation type (see `MaskingLog.OPERATION_CHOICES`) and its details
- Timestamp
- Success or failure, with the database's error message
- The staff user, when a rule is applied, disabled or deleted in the admin

Requests that run as the masked role are not recorded, and neither is a
masked role that cannot be set up: the `django_postgres_anon` logger
warns about it. A request that cannot be masked raises
`AnonymizationError`, or a database error when the database user may not
switch to the masked role. Both show up in your error reporting like any
other exception.

The log is an ordinary table. The admin shows it read-only, but anyone
who can write to the database can change it. When a mask fails on a row,
the database's message quotes the real value, so `anon_dump` and
`anon_validate` neither log nor print that message.

## Security Best Practices

### Configuration Security

**1. Validate Configuration:**

``` python
# settings.py - Production configuration
POSTGRES_ANON = {
    "ENABLED": True,
    "VALIDATE_FUNCTIONS": True,  # Always validate functions
    "ALLOW_CUSTOM_FUNCTIONS": False,  # Restrict to anon namespace
    "ENABLE_LOGGING": True,  # Record operations in MaskingLog
}
```

**2. Environment Variables:**

``` bash
# Use environment variables for sensitive settings
export POSTGRES_ANON_ENABLED=true
export POSTGRES_ANON_VALIDATE_FUNCTIONS=true
export POSTGRES_ANON_ALLOW_CUSTOM_FUNCTIONS=false
```

**3. Secret Management:**

``` python
# Don't commit database credentials
DATABASES = {
    "default": {
        "PASSWORD": os.environ.get("DB_PASSWORD"),  # From environment
        "USER": os.environ.get("DB_USER"),
    }
}
```

### Database Security

**1. Role Permissions:**

``` sql
-- The masked role cannot log in; the application switches to it with SET ROLE
CREATE ROLE masked_reader NOLOGIN;
SECURITY LABEL FOR anon ON ROLE masked_reader IS 'MASKED';
GRANT pg_read_all_data TO masked_reader;
```

**2. Connection Security:**

``` python
# Use SSL connections
DATABASES = {
    "default": {
        "OPTIONS": {
            "sslmode": "require",
            "sslcert": "/path/to/client-cert.pem",
            "sslkey": "/path/to/client-key.pem",
            "sslrootcert": "/path/to/ca-cert.pem",
        }
    }
}
```

**3. Network Security:**

``` bash
# PostgreSQL configuration (postgresql.conf)
listen_addresses = 'localhost'  # Restrict network access
ssl = on                        # Enable SSL

# Host-based authentication (pg_hba.conf): the application user, since masked_reader cannot log in
hostssl all myapp_user 10.0.0.0/8 scram-sha-256  # SSL required
```

### Application Security

**1. User Authentication:**

``` python
# Ensure proper authentication before anonymization
@login_required
def sensitive_view(request):
    if request.user.groups.filter(name="analysts").exists():
        # Only authenticated users in specific groups
        pass
```

**2. Group Management:**

``` python
# Regularly audit group membership
from django.contrib.auth.models import Group, User


def audit_group_membership():
    analysts = Group.objects.get(name="analysts")
    members = analysts.user_set.all()

    # Log and review membership
    for user in members:
        logger.info(f"User {user.username} has analyst access")
```

**3. Session Security:**

``` python
# settings.py - Secure session configuration
SESSION_COOKIE_SECURE = True  # HTTPS only
SESSION_COOKIE_HTTPONLY = True  # No JavaScript access
SESSION_COOKIE_SAMESITE = "Strict"  # CSRF protection
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
```

### Deployment Security

**1. Environment Separation:**

``` bash
# Development
export POSTGRES_ANON_ALLOW_CUSTOM_FUNCTIONS=true

# Production
export POSTGRES_ANON_ALLOW_CUSTOM_FUNCTIONS=false
export POSTGRES_ANON_VALIDATE_FUNCTIONS=true
```

**2. Access Control:**

``` yaml
# docker-compose.yml - Network isolation
services:
  web:
    networks:
      - frontend
      - backend
  db:
    networks:
      - backend  # Isolated from external access
```

## Common Security Issues

### SQL Injection Prevention

**Issue:** Masking rules built from untrusted input

``` python
# DANGEROUS - Don't do this
function_expr = request.POST.get("function")  # User input
MaskingRule.objects.create(function_expr=function_expr)
```

**Solution:** Treat editing rules as a privileged action, open only to
trusted administrators (for example through the Django admin).
`validate_function_syntax` catches mistakes; it does not make untrusted
input safe. The package quotes rule fields in the SQL it runs, and the
extension validates each rule when it is applied.

### Privilege Escalation

**Issue:** Masked role with excessive permissions

``` sql
-- DANGEROUS
GRANT ALL PRIVILEGES ON ALL TABLES TO masked_reader;
```

**Solution:** Let `anon_fix_permissions` or the automatic setup create
the role. It grants `pg_read_all_data` and nothing else, so the role
reads through the masking rules and cannot write. The production guide
shows grants that open only your own tables.

### Data Leakage

**Issue:** Original data exposed in error messages

When a mask fails on a row, PostgreSQL quotes the real value in its
error, for masked users too:

``` python
# DANGEROUS
try:
    phones = list(Customer.objects.values_list("phone", flat=True))
except DatabaseError as e:
    # invalid input syntax for type bigint: "555-229-3309"
    return JsonResponse({"error": str(e)})
```

**Solution:** Never send the text of a database error to the browser.
Don't catch the error, so that Django answers with its error page. Keep
`DEBUG` off, because the debug page shows the text as well. An error page
of your own must hold no customer data, because Django often builds it
outside the masked block.

Your error reporting gets the text with the real value, for example the
mail to `ADMINS`. Keep masked users out of it.

## Security Testing

### Penetration Testing

Test these scenarios:

1. **Privilege Escalation:**

    ``` python
    # Test role permissions
    try:
        with anonymized_data():
            User.objects.create(is_superuser=True)  # Should fail
    except DatabaseError:
        pass  # Expected behavior
    ```

2. **Data Extraction:**

    ``` python
    # Test for data leakage
    real_email = User.objects.first().email
    with anonymized_data():
        user = User.objects.first()
        assert user.email != real_email  # Should be anonymized
    ```

## Compliance

Masking real values for people who do not need them supports data
minimization, but this package does not make a system compliant with
GDPR, HIPAA, SOX or any other regulation on its own:

- Masking is not erasure. The real values stay in the database, and
  unmasked users and the database owner still read them.
- Nothing is encrypted by this package.
- The audit log can be changed by anyone with write access to the
  database.

## Reporting Security Issues

**Do NOT** open public GitHub issues for security vulnerabilities.

**Instead, email:** <sanyam@sanyamkhurana.com>

**Include:**

- Detailed vulnerability description
- Steps to reproduce
- Potential impact assessment
- Suggested mitigation (if any)

**Response Timeline:**

- **Initial Response:** Within 24 hours
- **Triage:** Within 72 hours
- **Fix Development:** Varies by severity
- **Coordinated Disclosure:** After fix is available

**Severity Levels:**

- **Critical:** Immediate data exposure risk
- **High:** Privilege escalation or significant data risk
- **Medium:** Limited data exposure or DoS
- **Low:** Information disclosure or minor issues

## Security Updates

Security patches are released as soon as possible after discovery.

**Update Process:**

1. Security fix developed and tested
2. Security advisory published
3. Patch released with security note
4. Users notified through multiple channels

**Stay Informed:**

- Watch the GitHub repository for security advisories
- Subscribe to security notifications
- Monitor the changelog for security updates
- Follow \@CuriousLearner for announcements

Thank you for helping keep Django PostgreSQL Anonymizer secure!
