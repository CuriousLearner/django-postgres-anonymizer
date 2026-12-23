Usage Patterns
==============

Django PostgreSQL Anonymizer provides three ways to access anonymized data. Choose the pattern that fits your use case.

Quick Reference
---------------

.. list-table::
   :header-rows: 1
   :widths: 20 30 25 25

   * - Pattern
     - When to Use
     - Scope
     - Setup Required
   * - **Middleware**
     - Automatic for user groups
     - Entire request
     - Minimal (settings)
   * - **Context Manager**
     - Manual, specific queries
     - Code block
     - None
   * - **Decorator**
     - Entire view/function
     - Function scope
     - None

Pattern 1: Middleware (Automatic)
----------------------------------

**Best for:** Production apps where certain user groups should always see anonymized data.

**Configuration:**

.. code-block:: python

   # settings.py
   MIDDLEWARE = [
       # ...
       'django.contrib.auth.middleware.AuthenticationMiddleware',
       'django_postgres_anon.middleware.AnonRoleMiddleware',  # directly after the last middleware that sets request.user
       # ...
   ]

   POSTGRES_ANON = {
       'ENABLED': True,
       'MASKED_GROUPS': ['analysts', 'qa_team', 'external_auditors'],
   }

**How it works:**

1. User logs in
2. Middleware checks if user is in ``MASKED_GROUPS``
3. If yes, switches to anonymized role for the entire request
4. All queries automatically return anonymized data. `How Masked Access Works`_ lists the exceptions

The order in ``MIDDLEWARE`` matters. List ``AnonRoleMiddleware``

- after every middleware that sets ``request.user``, such as ``RemoteUserMiddleware``. The requests of masked users
  fail otherwise. Under ASGI with Django 5.2 or 6.0, use a subclass of ``RemoteUserMiddleware`` that has
  ``header = 'HTTP_REMOTE_USER'``, because it finds no user in this order otherwise.
- after every middleware that writes to the database, because masked roles can't write. With a cache in the database,
  ``FetchFromCacheMiddleware`` is one.
- before all others. What an earlier middleware reads is real, for example an object that it puts into
  ``request.account``, or a page from ``FlatpageFallbackMiddleware``.

Masked roles can't write, so views that save data fail for users in ``MASKED_GROUPS``. Logging in and out
still works. The middleware doesn't mask a URL named ``logout``, or a ``POST`` to one named ``login``. Django
and its admin use these names, and the middleware also knows the ones of django-allauth, dj-rest-auth,
django-rest-knox and mozilla-django-oidc. If you write such a view yourself, give its URL one of the two names. Pages at
these URLs are not masked either, such as a login page after a wrong password or a failure page of your own, so keep
customer data out of the templates they extend.

For another package, list the URL that signs users in or out once more. Name it ``login`` when it takes a ``POST``, so
that a ``GET`` stays masked, and ``logout`` otherwise. Put the line above your own login and logout URLs, at the top of
the root URLconf, or first inside ``i18n_patterns()`` when the package is in there. With django-hijack, a superuser who
looks at the site as a masked user can go back only with this line:

.. code-block:: python

   from hijack.views import ReleaseUserView

   urlpatterns = [
       path('hijack/release/', ReleaseUserView.as_view(), name='login'),
       path('hijack/', include('hijack.urls')),
       # ...
   ]

With django-allauth and dj-rest-auth, masked users cannot log out with a ``GET``. Leave ``ACCOUNT_LOGOUT_ON_GET`` off,
which both read. If a masked user logs out through a link there, the page fails and they stay logged in.

**Example:**

.. code-block:: python

   # No code changes needed!
   # Users in 'analysts' group automatically see anonymized data

   def dashboard(request):
       users = User.objects.all()  # Anonymized for analysts
       return render(request, 'dashboard.html', {'users': users})

Django REST framework views
~~~~~~~~~~~~~~~~~~~~~~~~~~~

A REST framework view authenticates the user itself, with a token or a JWT for example. By then the
middleware has already chosen the database role. Make ``MaskedGroupsMixin`` the first base class of the view,
and it masks its data for users in ``MASKED_GROUPS``:

.. code-block:: python

   from django_postgres_anon.mixins import MaskedGroupsMixin

   class CustomerViewSet(MaskedGroupsMixin, viewsets.ReadOnlyModelViewSet):
       queryset = Customer.objects.all()
       serializer_class = CustomerSerializer

To cover every view at once, put the mixin on your project's base view.

Masking starts after authentication, so a token class can still write to the database. Load data after
``super().initial()``: what the view reads before it, or in ``dispatch()``, is real. So is what a middleware reads,
even one listed after ``AnonRoleMiddleware``.

Without the mixin the view reads real data, so the middleware raises ``AnonymizationError`` instead of sending
the response to a user in ``MASKED_GROUPS``. The view has run by then, and what it wrote stays written. These
responses go through:

- Responses without a body, such as a 204
- Responses from the login and logout URLs above, and from a view that calls Django's ``login()`` for the user
- Responses that come unchanged from a view that ``AnonymizedDataMixin`` or ``@use_anonymized_data`` masks for
  everyone. List a middleware that puts them into a new response before ``AnonRoleMiddleware``

An ``anonymized_data()`` block inside the view is not enough, and neither is a decorated function that returns data to
the view: the view could read more data outside them. The response of a decorated function that gets the request goes
through, so read all data inside that function.

The middleware can't recognize a user that the view doesn't store in ``request.user``, or a user object
without Django groups. An object that a JWT library builds from the token alone has no groups.

A function with ``@api_view`` can't use the mixin. Write it as a class, or set ``request.user`` in a middleware
that runs before ``AnonRoleMiddleware``. The view then authenticates inside the masked block: basic
authentication fails while ``auth_user.password`` is masked, and a token class can't write.

The framework counts requests for its rate limits in Django's cache, inside the masked block. Keep that cache
outside the database. The masked role can't save the counts there, so masked users would never reach the limit.

Pattern 2: Context Manager (Manual)
------------------------------------

**Best for:** Specific code blocks that need anonymized data, regardless of user.

**Usage:**

.. code-block:: python

   from django_postgres_anon.context_managers import anonymized_data

   def generate_report(request):
       # Regular data
       total_users = User.objects.count()

       # Anonymized data for export
       with anonymized_data():
           users = User.objects.all()
           export_to_csv(users)

       return JsonResponse({'total': total_users})

When ``auth_user.password`` is masked, as the ``django_auth`` preset does, read ``request.user`` before entering the block: Django checks the session against the password hash, so the check fails for a user first loaded inside it. Django loads ``request.auser()`` separately: if async code in the block calls it, await it before the block too.

**Advanced - Custom Role:**

.. code-block:: python

   # Use a specific masked role
   with anonymized_data('custom_masked_role'):
       sensitive_data = list(SensitiveModel.objects.all())

Pattern 3: Decorator (View-Level)
----------------------------------

**Best for:** Entire views or functions that should always use anonymized data.

**Usage:**

.. code-block:: python

   from django_postgres_anon.decorators import use_anonymized_data

   @use_anonymized_data
   def analytics_api(request):
       return JsonResponse({
           'users': list(User.objects.values('email', 'username'))
       })

**Class-Based Views:**

.. code-block:: python

   from django.utils.decorators import method_decorator

   class AnalyticsView(View):
       @method_decorator(use_anonymized_data)
       def get(self, request):
           data = User.objects.all()
           return JsonResponse({'data': list(data.values())})

This masks ``get()`` alone. What ``setup()`` and ``dispatch()`` read is real. ``AnonymizedDataMixin`` below masks the
whole view.

With Django REST framework, put the decorator above ``@api_view``, or on the view's ``dispatch`` method. The
view then authenticates inside the masked block, with the limits listed in `Django REST framework views`_.

**Or use the Mixin:**

.. code-block:: python

   from django_postgres_anon.mixins import AnonymizedDataMixin

   class ReportView(AnonymizedDataMixin, ListView):
       model = SensitiveModel  # All queries automatically anonymized
       template_name = 'report.html'

List the mixin before the view class or viewset. The whole view runs as the masked role, including ``setup()``,
``dispatch()`` and the other mixins. None of them can write to the database, and a lookup on a masked column does not
find the real value.

Combining Patterns
------------------

You can use multiple patterns together:

.. code-block:: python

   # Middleware enabled globally for 'analysts' group
   # But you can also use context managers for specific cases

   def admin_export(request):
       # This view accessible by admins only
       # But we still want to export anonymized data

       if not request.user.is_staff:
           return HttpResponseForbidden()

       with anonymized_data():
           users = list(User.objects.values())  # Read inside the block
       return export_csv(users)

Common Patterns
---------------

**Pattern: Public API Endpoints**

.. code-block:: python

   @use_anonymized_data
   def public_api(request):
       # All data automatically anonymized
       return JsonResponse({
           'users': list(User.objects.values())
       })

**Pattern: Conditional Anonymization**

.. code-block:: python

   def smart_view(request):
       if should_anonymize(request):
           with anonymized_data():
               # Render inside the block: querysets run when they're evaluated
               return render(request, 'template.html', {'data': get_data()})
       return render(request, 'template.html', {'data': get_data()})

**Pattern: Multiple Roles**

.. code-block:: python

   def tiered_access(request):
       if request.user.groups.filter(name='full_access').exists():
           return render(request, 'data.html', {'data': SensitiveModel.objects.all()})  # Real data
       if request.user.groups.filter(name='limited_access').exists():
           with anonymized_data():
               # Render inside the block: the template can read related objects
               return render(request, 'data.html', {'data': SensitiveModel.objects.all()})
       return HttpResponseForbidden()

How Masked Access Works
-----------------------

Each masked block runs in a transaction on the ``default`` database and switches it to the masked role
with ``SET LOCAL ROLE``. The role ends with the transaction, so this is safe with connection poolers such
as PgBouncer in transaction mode. Only ``anon_dump`` needs a direct connection to the database server.

Queries outside the block
~~~~~~~~~~~~~~~~~~~~~~~~~

- **Querysets are lazy.** A queryset runs its query when it's evaluated, not when it's built. One built
  inside ``anonymized_data()`` but evaluated after the block exits returns **real** data, so evaluate it
  inside the block (``list(...)``, ``render(...)``). The rows are lazy too: after the block, ``order.customer``
  and a field that ``only()`` left out are real. An object that you read before the block stays real inside it.
  ``@use_anonymized_data`` raises an ``AnonymizationError`` when a
  function returns a queryset, for example a decorated ``get_queryset()``. Mask the view that uses it instead, or
  return ``list(queryset.values())``. Template and streaming responses returned by views using the decorator, the
  mixin or the middleware are rendered and streamed as the masked role. With the decorator and the mixins that happens
  in the view, so a middleware with ``process_template_response()`` can no longer change them.
- **The masked role ends with the transaction.** Don't commit or roll back inside a masked block, with SQL or
  through the driver, and don't give Django's connection to a library that does, such as SQLAlchemy. What it
  reads after that is real. The block then raises ``AnonymizationError``, but not always after a failed query
  or ``connection.close()``, and a streaming response has already sent those rows. A connection that the library
  opens itself is not masked at all. Read with Django's cursor or a queryset, and hand over the rows.
- **A generator keeps the masked role until it ends.** When a generator has its own ``anonymized_data()`` block,
  the code that runs between its rows also uses the masked role, which can't write. Don't read its first rows in
  a view and stream the rest, because Django then can't save a changed session. Put ``@use_anonymized_data`` on
  the view instead.
- **Only the current thread's connection is masked.** Threads, Celery tasks and other processes started
  inside a masked block use their own connections and read real data. Open a block of their own in them.
  ``asyncio.run()``, ``asyncio.to_thread()`` and ``sync_to_async(..., thread_sensitive=False)`` run queries in
  another thread too. ``async_to_sync()`` and a plain ``sync_to_async()`` stay masked.
- **Functions for on_commit() run after the block.** What they read is real. Mask such a function with
  ``transaction.on_commit(use_anonymized_data(send_report))``.
- **Only the default database is masked.** A query on another database alias inside a masked block,
  for example a read replica picked by a database router, raises ``AnonymizationError``.
- **The decorator and the mixins refuse async views and generators**, because their code would run after
  the masked block exits. The middleware masks async views. Async streaming responses are refused
  everywhere.

Values that a rule does not protect
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- **Views are not masked through their tables.** A view or a materialized view over a masked table returns
  the real values to masked users, also when a model with ``managed = False`` reads it. Add a rule for each
  column of the view that shows masked data, with the view's name as the rule's table. A view built on
  another view needs its own rules too. ``anon_validate`` lists the views that need rules. Masked users cannot
  read a view with ``security_invoker`` over a masked table: the extension raises an error.
- **Functions with SECURITY DEFINER return real values.** They run with the rights of their owner, like a view, and
  no command finds them. A function with ``SECURITY INVOKER``, the default, returns masked values. Masked users get
  an error from every function whose body is written with ``BEGIN ATOMIC``.
- **Copies need their own rules.** A value that is stored twice, for example in a search or history table, is
  masked only where a rule names the column. Django's admin copies the names of changed objects into
  ``django_admin_log``, and masked staff read them under "Recent actions" and on the history pages. Add rules for its
  columns ``object_repr`` and ``change_message``, for example ``anon.partial({col}, 0, '***', 0)``.
- **Files are not masked.** The column of a ``FileField`` holds only the path. A link to the file, or a view that opens
  it, gives masked users the real one until a rule masks the path. Neither finds the file then.
- **A rule masks the table of one schema.** If your project has a schema for each tenant, see
  :doc:`../deployment/production`.
- **Noise averages out.** ``anon.noise()`` and ``anon.dnoise()`` return a new value near the real one on every read. The
  average of many reads is the real value. Use them only in a project that makes dumps and has no masked users. For
  masked users, take a function that ignores the real value, such as ``anon.random_in_numrange('[0,1000]')``.
- **Hashes can be guessed.** Whoever hashes every phone number finds the one behind ``anon.hash()``, unless the database
  has a secret salt: ``ALTER DATABASE mydb SET anon.salt = '...'``.
- **Caches are not masked.** A cached page, template fragment or value is served as it was stored, so
  data cached during an unmasked request is shown to masked users. Keep masked requests out of shared
  caches, or vary the cache key.

Requests of masked users
~~~~~~~~~~~~~~~~~~~~~~~~

- **Error pages can show real data.** Django often builds them outside the masked block, for example under ASGI, after
  a failed query, or when the error leaves a decorated view. Keep customer data out of your error templates and the
  templates that they extend. Don't show the text of an error either: when a mask fails on a row, PostgreSQL quotes the
  real value in it.
- **WebSocket consumers do not pass through the middleware.** With Django Channels, read the data for masked users in an
  ``anonymized_data()`` block.
- **Masked users must not run SQL of their own.** In a SQL explorer, for example, ``RESET ROLE`` ends the masking.
  ``SECURITY.md`` in the repository shows a safe way to give them SQL.

Writes
~~~~~~

- Masked roles cannot write, and ``transaction.atomic(durable=True)`` cannot be used inside a masked
  block.
- **Keep Django's cache outside the database.** Reading an expired entry deletes it there, which fails for masked
  users.
- **Saving an object after the block writes its fake values.** An object that you read in a masked block keeps
  them, and ``customer.save()`` then replaces the real name and email in the database. Save only the fields that
  you changed: ``customer.save(update_fields=['exported_at'])``.

Performance
-----------

A masked query runs the masking function for every row it reads. PostgreSQL applies a filter on a column
that is not masked first, so a lookup by primary key masks one row. Sorting comes after masking: a list
page that orders a table and takes the first 50 rows masks every row of the table, and takes as long as
reading the whole table masked. Keep such pages, including the admin's change lists, away from large
masked tables, or filter them on unmasked columns.

The masking functions differ a lot in cost. ``anon.dummy_*()`` and ``anon.random_string()`` are cheap,
``anon.fake_*()`` functions cost tens of times more per row, and ``anon.lorem_ipsum()`` thousands of times
more. The presets use the cheap ones, with ``anon.dummy_words('[4,9)')`` for free text. The one exception is
``anon.fake_iban()`` in ``finance``, which has no ``dummy`` version.

Troubleshooting
---------------

**Issue: Anonymization not working**

Run ``python manage.py anon_validate``. It names, for example, the rules that are not applied and the groups that do not
exist. It does not see that ``ENABLED`` is off, that the user is in none of the groups, or that a query runs after the
block. See :doc:`../reference/settings` and `Queries outside the block`_.

**Issue: AnonymizationError "Dynamic masking is not active for this database"**

Masked access refuses to run rather than return real data. Load the ``anon`` library through
``shared_preload_libraries`` (then restart PostgreSQL) or ``session_preload_libraries``, and run
``python manage.py anon_init`` as a database superuser to turn on ``anon.transparent_dynamic_masking``.
Then restart the application and any connection pooler such as PgBouncer. Connections that are already open keep
the old setting.

**Issue: Permission errors**

See *Permission Errors* in the production guide's :ref:`common-issues`.

**Issue: A request never ends after a page has failed**

With psycopg 3, an error in the middle of a loop over ``.iterator()`` can leave a database cursor open. Django uses such
a loop for select boxes too. When Python's garbage collector closes the cursor during a later query on the same
connection, that query waits forever. The cause is Django's
`ticket 37000 <https://code.djangoproject.com/ticket/37000>`__. It can happen in any Django project, above all when
``CONN_MAX_AGE`` keeps connections open.

Set ``"DISABLE_SERVER_SIDE_CURSORS": True`` in ``DATABASES`` to rule it out. ``.iterator()`` then loads the whole result
into memory.

A masked request runs more queries after the view. These don't hang when the error leaves the view, because
``AnonRoleMiddleware`` takes care of that. They still can when the view, Django REST framework or another middleware
answers the error.

**Issue: Role not found**

The middleware/context manager creates roles automatically by default. If disabled:

.. code-block:: python

   from django_postgres_anon.utils import create_masked_role

   create_masked_role('masked_reader')

See Also
--------

- :doc:`../getting-started/index` - Initial setup
- :doc:`../reference/settings` - Configuration options
- :doc:`../examples/django-auth` - Real-world example
