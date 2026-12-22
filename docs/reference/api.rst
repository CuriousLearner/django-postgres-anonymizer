API Reference
=============

This page documents the public API of Django PostgreSQL Anonymizer.

Context Managers
----------------

.. autofunction:: django_postgres_anon.context_managers.anonymized_data

Decorators
----------

.. autofunction:: django_postgres_anon.decorators.use_anonymized_data

Mixins
------

.. autoclass:: django_postgres_anon.mixins.AnonymizedDataMixin
   :members:

.. autoclass:: django_postgres_anon.mixins.MaskedGroupsMixin

Models
------

MaskingRule
~~~~~~~~~~~

Defines anonymization rules for database columns.

**Fields:**

* ``table_name`` - Database table name
* ``column_name`` - Column to anonymize
* ``function_expr`` - PostgreSQL Anonymizer function (e.g., ``anon.dummy_safe_email()``). ``{col}`` stands for the
  column, as in ``anon.partial({col}, 2, '***', 2)``
* ``enabled`` - Whether rule is active

Disabling or deleting a rule removes the mask with its function from the column, and ``MaskingLog`` records the removal
as a ``drop`` operation. If another applied rule covers the column, such as a rule on the parent of a partition,
the column takes that rule's mask.

A mask with another function stays, and the admin and the log say so. It can be one that was set in SQL, or the old mask
of a rule whose function was edited and not applied again. If no other rule needs the mask, remove it with
``anon_drop --table TABLE --column COLUMN``. While only a partition or a child table has a mask, masked users get an
error when they read the parent table.

If you change the table or the column of a rule, the mask on the old column stays, and no message says so.

MaskingPreset
~~~~~~~~~~~~~

Pre-configured sets of anonymization rules.

**Fields:**

* ``name`` - Preset identifier
* ``description`` - Human-readable description

MaskedRole
~~~~~~~~~~

PostgreSQL roles with anonymized data access.

**Fields:**

* ``role_name`` - PostgreSQL role name
* ``created_at`` - Creation timestamp

MaskingLog
~~~~~~~~~~

Audit trail for anonymization operations.

**Fields:**

* ``operation`` - Operation type, one of ``MaskingLog.OPERATION_CHOICES``
* ``user`` - User who performed operation
* ``timestamp`` - When operation occurred
* ``success`` - Whether operation succeeded
* ``error_message`` - Error details if failed
* ``details`` - Additional metadata (JSON)

Configuration
-------------

get_anon_setting
~~~~~~~~~~~~~~~~

Get a configuration setting value with environment variable support.

.. code-block:: python

   from django_postgres_anon.config import get_anon_setting

   # Get individual settings
   enabled = get_anon_setting('ENABLED')
   masked_groups = get_anon_setting('MASKED_GROUPS')
   validate = get_anon_setting('VALIDATE_FUNCTIONS')

Available settings: ``ENABLED``, ``MASKED_GROUPS``, ``DEFAULT_MASKED_ROLE``,
``VALIDATE_FUNCTIONS``, ``ALLOW_CUSTOM_FUNCTIONS``, ``ENABLE_LOGGING``

See :doc:`settings` for details.

Utility Functions
-----------------

validate_anon_extension
~~~~~~~~~~~~~~~~~~~~~~~

Check if PostgreSQL Anonymizer extension is installed and available.

.. code-block:: python

   from django_postgres_anon.utils import validate_anon_extension

   if validate_anon_extension():
       print('Extension is installed')
   else:
       print('Extension not available')

Returns ``True`` if extension is installed, ``False`` otherwise.

It does not say whether your rules are applied. ``python manage.py anon_validate`` checks that.

Management Commands
-------------------

anon_init
~~~~~~~~~

Initialize PostgreSQL anonymizer extension.

.. code-block:: bash

   python manage.py anon_init

Performs initial setup:

* Creates the ``anon`` extension in PostgreSQL
* Loads the data behind masks such as ``anon.fake_email()``
* Turns on dynamic masking for the database

Run this once after installation before using any other commands. Running it again does no harm.

Connections that are already open do not get dynamic masking, and masked requests on them fail. After the first run, restart an application that keeps its connections open (``CONN_MAX_AGE`` or a connection pool), and a connection pooler such as PgBouncer.

anon_apply
~~~~~~~~~~

Apply masking rules to the database.

.. code-block:: bash

   python manage.py anon_apply [--table TABLE] [--dry-run]

Options:

* ``--table`` - Apply only the rules with this table name. The command fails when no enabled rule has it
* ``--dry-run`` - Preview changes without applying them

Creates masking labels based on your ``MaskingRule`` configurations.

A rule on a partitioned table, or on a table that other tables inherit from, also labels every partition
and child table. A child table with its own enabled rule for the column keeps that rule's label. A partition
added later is labeled the next time the command runs.

anon_status
~~~~~~~~~~~

Show anonymizer status and configuration.

.. code-block:: bash

   python manage.py anon_status

Displays:

* Whether the extension is installed and dynamic masking is on
* Active masking rules
* Database role configurations
* Current anonymization state

It exits with an error when it cannot read the database.

anon_validate
~~~~~~~~~~~~~

Validate anonymization rules and database setup.

.. code-block:: bash

   python manage.py anon_validate [--table TABLE] [--fix] [--strict]

Options:

* ``--table`` - Validate only the rules with this table name. The command fails when no rule has it
* ``--fix`` - Disable rules whose table or column doesn't exist. This run still fails, and later runs only warn
  about them. In a pipeline add ``--strict``, or a second run passes
* ``--strict`` - Also fail on warnings, such as having no rules to validate

Checks:

* PostgreSQL Anonymizer extension is installed, in a release the package supports
* Each rule's table and column exist
* Each rule's function syntax is valid (when ``VALIDATE_FUNCTIONS`` is enabled)
* Masked users can read each table that has an enabled rule or is still masked by a disabled one. The
  extension accepts a rule whose function does not exist or does not fit the column, such as
  ``anon.hash({col})`` on a number, and then every masked read of the table fails
* As a warning, without ``--table``: no view or materialized view can show a masked column unmasked. The
  extension does not mask a table through a view, so masked users read real values there until the view's own
  columns have rules
* As a warning, without ``--table``: a masked column is masked in every schema that has the same table and that the
  masked role can use. A rule without a schema masks only the table that the ``search_path`` finds, for example that
  of one tenant
* No enabled rule uses a mask that needs the data ``anon.init()`` loads while it has not run. Without that
  data, masks such as ``anon.fake_email()``, ``anon.pseudo_email()`` and ``anon.lorem_ipsum()`` return NULL,
  and masks such as ``anon.seeded_email()`` fail
* Each applied rule's column still carries the rule's mask, in the rule's table and in its partitions and
  child tables. A migration that drops and recreates a column removes its mask, and a partition created
  since the rule was applied has none
* As a warning: each enabled rule is applied. Before that, and after ``anon_drop --table``, masked users see the
  real values. After a change to the rule's function they see the previous mask
* As a warning, without ``--table``: each name in ``MASKED_GROUPS`` belongs to a group, while ``ENABLED`` is on. A
  misspelt name masks nobody

For a disabled rule, a missing table or column, an invalid function or a lost mask is only a warning.

Reading the tables, checking the views and comparing the schemas cover only the masks that are applied, so run
``anon_apply`` first. With a schema for each tenant, run it for every tenant first.

The command reads one row of each table as the ``DEFAULT_MASKED_ROLE``. Run it as the database user your
application connects with, because it also fails when that user may not switch to the role, or while dynamic
masking is off.

* To check another role, set ``POSTGRES_ANON_DEFAULT_MASKED_ROLE`` for the run
* If row-level security policies read a setting, set it for the run, for example with
  ``PGOPTIONS='-c app.tenant_id=7'``. If your database's ``OPTIONS`` already have ``options``, add it there,
  because they replace ``PGOPTIONS``
* In a table that is empty, or whose rows a policy hides, the command finds only functions that do not exist
* To read one row of a view, the database can have to compute the whole view, which takes long for a view that
  groups many rows

The view check cannot tell what a computed column such as ``count(*)`` holds. When every column that shows
masked data has a rule and the warning stays, label the view's other columns:

.. code-block:: sql

   SECURITY LABEL FOR anon ON COLUMN my_view.total IS 'NOT MASKED';

Put the statement in the migration that creates the view, because recreating a view drops its labels. If everybody may
see a column that is masked in another schema, label it in the same way, but with its schema in the name, as in
``tenant_b.shop_product.price``. Without the schema, the statement can replace the mask of another tenant.

anon_dump
~~~~~~~~~

Create anonymized database dump.

.. code-block:: bash

   python manage.py anon_dump <output_file> [--tables TABLE ...] [--exclude-tables TABLE ...] [--masked-role ROLE] [--format=plain]

Options:

* ``output_file`` - Path to dump file (required). The command cannot write to standard output
* ``--tables`` - Dump only these tables, with their partitions and child tables
* ``--exclude-tables`` - Leave these tables out of the dump, with their partitions and child tables. ``migrate``
  does not create them in the restored database, because ``django_migrations`` lists their migrations as applied
* ``--masked-role`` - Role to dump as (default: the ``DEFAULT_MASKED_ROLE`` setting)
* ``--format`` - Dump format: only ``plain`` is supported for anonymized dumps (default: ``plain``)

Write table names as they are in the database, with capital letters and without quotes. In a name, ``*`` stands for any characters and ``?`` for one. A name without a schema finds only tables on the ``search_path``. Write ``acme.billing_card`` for a table in another schema, or ``'*.billing_card'`` for that table in every schema. The command stops when a name matches no table.

Applies every enabled rule, as ``anon_apply`` does, and then creates a PostgreSQL dump with the masked data. The masks stay in the database. The dump has the tables of every schema, and the command prints a warning when a column is masked in only some of the schemas that have the table.

The command needs ``pg_dump`` and ``psql``. Never run it through a connection pooler: use the ``HOST`` and ``PORT`` of the database server itself. A pooler can run ``pg_dump``'s queries on a connection that does not have the masked role, or give a connection that has it to your application. The command stops when it sees that its connection is not masked, as with PgBouncer, but it cannot recognize every pooler. It also stops in a transaction that has not committed its masks, because ``pg_dump`` does not see them.

A table with row-level security stops the dump with ``query would be affected by row-level security policy``, because the policies would hide rows from the masked role. Create a second masked role that bypasses the policies, only for dumps. Run all three commands as a database superuser:

.. code-block:: bash

   python manage.py anon_fix_permissions --role masked_dumper
   psql -c "ALTER ROLE masked_dumper BYPASSRLS"
   python manage.py anon_dump anonymized.sql --masked-role masked_dumper

Do not give ``BYPASSRLS`` to the ``DEFAULT_MASKED_ROLE``, because your masked users could then read every row.

The dump keeps these tables of every schema but leaves out their rows:

* Live logins on the source database: the session keys of Django (``django_session``) and django-allauth
  (``usersessions_usersession``), and the tokens of Django REST framework (``authtoken_token``), simplejwt
  (``token_blacklist_outstandingtoken``, ``token_blacklist_blacklistedtoken``) and django-oauth-toolkit
  (``oauth2_provider_accesstoken``, ``oauth2_provider_refreshtoken``)
* ``django_admin_log``, because its entries name the real objects they changed
* The tables of this package. ``MaskingLog`` holds staff usernames and server paths, and a rule can contain a salt,
  as in ``anon.digest({col}, 'salt', 'sha256')``. Whoever has the salt can find the value behind a hash by hashing
  guesses. The restored database has no rules. If you need them there, load them with ``anon_load_yaml`` and use
  another salt

A table of your own with a foreign key to one of these makes the restore fail. Leave it out with ``--exclude-tables``.

The dump has no large objects either, because the extension cannot mask them. These are files that PostgreSQL keeps outside your tables, under a number. A column that refers to one keeps the number, which leads to nothing in the restored database, and a row with the ``lo_manage`` trigger cannot be deleted there. A ``BinaryField`` is not a large object: its contents are in the dump until a rule masks them. ``anon.ternary(true, NULL, photo)`` empties either kind of column, here one named ``photo``.

Rules mask values, not names. The names of schemas, tables, partitions and database users are in the dump, and so are the values that a partition is made for. A schema or a partition for each customer shows who your customers are.

Other secrets are in the dump until you add rules for them, for example those that django-allauth stores in ``socialaccount_socialapp``, ``socialaccount_socialtoken`` and ``mfa_authenticator``, and django-otp in ``otp_totp_totpdevice``. ``anon.random_string(40)`` masks a text column, and ``anon.ternary(true, '{}'::jsonb, data)`` a JSON column named ``data``.

The source of your own functions is in the dump too. Pass a salt to a masking function from the rule, as in ``masks.hash_email({col}, 'salt')``, and do not write it into the function.

Rows of a partitioned table are written to load through the parent table, because a masked partition key may no longer fit the partition the row came from. A dump of a single partition therefore needs the parent table when it is restored.

When the command fails, delete its file. The file can be incomplete, and ``psql`` restores such a file without an error.

Restore the dump into an empty database, on a server that has the same database users and roles. The dump names the owners of your tables and everyone who has rights on them, such as ``masked_reader``:

.. code-block:: bash

   psql --set ON_ERROR_STOP=1 --single-transaction --dbname staging --file anonymized.sql

With these options ``psql`` stops at the first error and restores nothing. Without them it goes on after an error and exits with 0, and then a unique constraint can be missing. These make a restore fail:

* A masked column is unique, but its mask returns the same value twice. ``anon.dummy_safe_email()`` picks from about
  9,000 values, so a few hundred rows already repeat one. Use ``anon.random_string(20)`` for a unique text column, and
  ``anon.concat(anon.random_string(20), '@example.com')`` for a unique email address
* A mask returns NULL for a column that is ``NOT NULL``. For a required ``BinaryField`` use
  ``anon.ternary(true, ''::bytea, photo)``
* A masked column is a foreign key, or has a check constraint that the masked value does not meet
* The dump leaves something out. With ``--tables`` it does not create the schemas, and with ``--tables`` or
  ``--exclude-tables`` it can miss a table that a foreign key points to
* The versions of PostgreSQL differ. ``pg_dump`` 17 and newer write ``SET transaction_timeout = 0;``, which
  PostgreSQL 14 to 16 do not know. Older ones write lines about the ``anon`` extension, which fail on a server
  without it. Delete the lines that your server refuses

anon_drop
~~~~~~~~~

Remove the masks from the database, and optionally the rules and the extension.

.. code-block:: bash

   python manage.py anon_drop [--table TABLE [--column COLUMN]] [--remove-data] [--remove-extension] [--dry-run] [--confirm]

Options:

* ``--table``, ``--column`` - Remove anonymization only for this table, or this column of it. This includes the
  labels that the table's rules put on its partitions and child tables
* ``--remove-data`` - Also delete the masking rules from Django, and without ``--table`` the presets and masked
  roles too. With ``--table customers`` it keeps a rule that names the table ``public.customers``
* ``--remove-extension`` - Also drop the ``anon`` extension. When views or other objects of yours depend on
  the extension, the command fails, names them and changes nothing; drop those first. The command keeps labels on
  anything but columns. Remove them before, for example with ``SECURITY LABEL FOR anon ON SCHEMA masks IS NULL``. A dump
  with such a label can't be restored on a server without the extension
* ``--dry-run`` - Show what would be removed without removing it
* ``--confirm`` - Required for a database-wide run, ``--remove-data`` or ``--remove-extension``

**Warning:** Masked users see the real values after this, or an error when the extension is gone. The rules stay unless
you add ``--remove-data``, and ``anon_apply`` puts their masks back. A mask that you set in SQL is gone. ``NOT MASKED``
labels stay, because no rule could put them back. To remove one, name its column with ``--column``.
``--remove-extension`` without ``--table`` removes them all, also when the extension is gone already.

The command fails when neither a table nor a rule has the name in ``--table``, and when a name is empty. It also fails when it cannot remove a mask, for example because another database user owns the table. Then it still removes everything else.

anon_load_yaml
~~~~~~~~~~~~~~

Load masking rules from a preset or from a YAML file of your own.

.. code-block:: bash

   python manage.py anon_load_yaml <preset> [--preset-name=NAME] [--overwrite] [--disable-existing] [--dry-run]

Options:

* ``preset`` - Preset name or path to YAML file
* ``--preset-name`` - Name for the created preset
* ``--overwrite`` - Replace existing rules. Without it they stay as they are
* ``--disable-existing`` - Disable the other rules for the same tables. This removes their masks, so masked users see
  the real values of those columns at once
* ``--dry-run`` - Preview what would be loaded

Built-in presets: ``django_auth``, ``ecommerce``, ``healthcare``, ``finance``, ``social_media``, ``education``

Only ``django_auth`` has the table names of a Django project, one that uses Django's own user model. The others use names
such as ``customers``. In Django, the table of a ``Customer`` model in the app ``shop`` is ``shop_customer``. Copy the
rules that you need into a file of your own and change the names. The command prints the path of a preset's file, also
with ``--dry-run``.

.. code-block:: yaml

   - table: shop_customer
     column: email
     function: anon.dummy_safe_email()

   - table: shop_customer
     column: card_number
     function: anon.partial({col}, 0, 'XXXX-XXXX-XXXX-', 4)
     enabled: true  # optional, and true by default
     notes: Shows the last four digits  # optional

Load the file by its path, as in ``anon_load_yaml rules.yaml``. ``anon_validate`` then names the tables and columns that
do not exist.

anon_fix_permissions
~~~~~~~~~~~~~~~~~~~~

Create a masked role, or repair the permissions of one.

.. code-block:: bash

   python manage.py anon_fix_permissions --role <name>
   python manage.py anon_fix_permissions --all

Options:

* ``--role`` - Role to set up. If it does not exist, for example because the name is misspelt, the command creates it
  and says so. The new role can read every table through the masks
* ``--all`` - Every role recorded in ``MaskedRole``. A role that you created in SQL is not, so use ``--role`` for it

Run it as a database superuser. It exits with an error if any role can't be set up.

See Also
--------

- :doc:`../getting-started/index` - Getting started
- :doc:`../guides/usage-patterns` - Usage patterns
- :doc:`settings` - Configuration reference
