Django PostgreSQL Anonymizer
============================

|Tests| |Coverage| |License| |Downloads| |Python| |Maintained| |PyPI
version| |PRs Welcome| |Python versions| |Django versions| |GitHub
stars| |Security: bandit| |Code style: ruff|

**Professional-grade data anonymization for Django applications using
PostgreSQL’s native anonymizer extension.**

Anonymize sensitive data in development, testing, and analytics
environments. Django PostgreSQL Anonymizer provides seamless integration
with the PostgreSQL Anonymizer extension, enabling you to anonymize data
at the database level. Ideal for development workflows, safe data
sharing, and reducing privacy risks.

   **⚠️ Beta Status:** This package is currently in beta. Core features
   are stable, but APIs may still change before 1.0. Test thoroughly
   before production use.

✨ Why Choose This Library?
---------------------------

- **🚀 Database-Level Masking** - PostgreSQL masks the values before
  they reach your application code
- **🔒 Role-Based Access** - Database role switching with audit logging
- **🎯 Effortless Django Integration** - Middleware, context managers,
  decorators, and admin interface
- **📋 Industry Presets** - Pre-built anonymization rules for
  healthcare, finance, e-commerce domains
- **⚡ Real-time Data Switching** - Toggle between real and anonymized
  data instantly, no downtime
- **🛡️ Security-First Design** - Built-in SQL injection prevention and
  function validation
- **🔄 Multiple Access Patterns** - Choose automatic (middleware),
  manual (context managers), or decorator-based approaches
- **🧪 Well-Tested** - Tested against PostgreSQL with the anon extension
  on every supported Python and Django version

🚀 Quick Start
--------------

**Install:**

.. code:: bash

   pip install django-postgres-anonymizer

**Configure:**

.. code:: python

   # settings.py
   INSTALLED_APPS = ["django_postgres_anon"]
   MIDDLEWARE = [
       # ...
       "django.contrib.auth.middleware.AuthenticationMiddleware",
       "django_postgres_anon.middleware.AnonRoleMiddleware",  # directly after the last middleware that sets request.user
       # ...
   ]
   POSTGRES_ANON = {
       "ENABLED": True,
       "MASKED_GROUPS": ["analysts", "qa_team"],
   }

**Initialize:**

.. code:: bash

   python manage.py migrate
   python manage.py anon_init               # as a superuser: installs the extension, enables dynamic masking
   python manage.py anon_load_yaml django_auth
   python manage.py anon_apply

**Use:**

.. code:: python

   # Automatic (middleware) - users in masked groups see anonymized data
   User.objects.all()  # Automatically anonymized for analysts/qa_team

   # Manual (context manager)
   from django_postgres_anon.context_managers import anonymized_data

   with anonymized_data():
       users = list(User.objects.all())  # Anonymized data: evaluate querysets inside the block

   # Decorator
   from django_postgres_anon.decorators import use_anonymized_data


   @use_anonymized_data
   def sensitive_report(request):
       return render(
           request,
           "report.html",
           {
               "users": User.objects.all()  # Automatically anonymized
           },
       )

Users in masked groups can’t write, so views that save data fail for
them. Logging in and out still works, at URLs named ``login`` or
``logout``, such as those of Django and its admin.

The middleware masks the users that ``AuthenticationMiddleware`` sets.
Django REST framework authenticates inside the view, so make
``MaskedGroupsMixin`` the first base class of your API views. Without
it, the middleware refuses the response to a masked user instead of
sending real data. See `Django REST framework
views <https://django-postgres-anonymizer.readthedocs.io/en/latest/guides/usage-patterns.html#django-rest-framework-views>`__.

📚 Documentation
----------------

**📖** `Full
Documentation <https://django-postgres-anonymizer.readthedocs.io/>`__

- `Installation
  Guide <https://django-postgres-anonymizer.readthedocs.io/en/latest/getting-started/index.html>`__
  - PostgreSQL setup and package installation
- `Quick
  Start <https://django-postgres-anonymizer.readthedocs.io/en/latest/getting-started/index.html>`__
  - Get running in 10 minutes
- `Configuration <https://django-postgres-anonymizer.readthedocs.io/en/latest/reference/settings.html>`__
  - 12-factor compliant settings
- `User
  Guides <https://django-postgres-anonymizer.readthedocs.io/en/latest/guides/usage-patterns.html>`__
  - Middleware, context managers, decorators
- `Examples <https://django-postgres-anonymizer.readthedocs.io/en/latest/examples/django-auth.html>`__
  - Real-world use cases
- `API
  Reference <https://django-postgres-anonymizer.readthedocs.io/en/latest/reference/api.html>`__
  - Complete API documentation

🎯 Real-World Use Cases
-----------------------

Development & Testing
~~~~~~~~~~~~~~~~~~~~~

- **🔧 Safe Development** - Use realistic production-like data without
  privacy risks
- **🧪 QA & Testing** - Test with anonymized datasets that mirror
  production
- **🐛 Bug Reproduction** - Debug with real data patterns safely

Data Sharing & Analytics
~~~~~~~~~~~~~~~~~~~~~~~~

- **📊 Business Intelligence** - Share anonymized data with internal
  analysts
- **🤝 Third-party Integration** - Safely export data to vendors and
  partners
- **🎓 Training & Demos** - Create realistic demos without exposing
  sensitive data

Privacy & Compliance
~~~~~~~~~~~~~~~~~~~~

- **🔒 Privacy by Design** - Reduce risk of data exposure in
  non-production environments
- **📋 Compliance Support** - Tool to help with data protection
  requirements
- **🛡️ Data Minimization** - Limit exposure of sensitive data to
  development teams

🤔 Why Not Just…?
-----------------

**“Why not use fake data generators like Faker?”** Application-level
anonymization is slow and risky. Database-level anonymization happens
before data ever reaches your application code.

**“Why not just delete sensitive data?”** You lose referential integrity
and realistic data patterns needed for proper testing and debugging.
Anonymization preserves data structure and relationships.

**“Why not use separate test fixtures?”** Fixtures don’t reflect
real-world edge cases, data distributions, or production issues.
Anonymized production data gives you the real picture without the risk.

**“Why not query-by-query anonymization in views?”** Manual
anonymization is error-prone and easy to forget. This library provides
automatic, middleware-based anonymization that just works.

🏗️ Architecture
---------------

.. mermaid::

   graph LR
       A[Django App] --> B[Middleware/Context Manager]
       B --> C[PostgreSQL Role Switch]
       C --> D[Masking Rules]
       D --> E[Masked Data]

**Core Components:**

- **Middleware** - Automatic anonymization for user groups
- **Context Managers** - Manual anonymized data access
- **Decorators** - View-level anonymization
- **Admin Interface** - Rule management and monitoring
- **Management Commands** - CLI operations and automation

🛡️ Security Features
--------------------

- **SQL Injection Prevention** - Rule fields are quoted in generated SQL
  and the extension validates each masking rule. Editing rules is a
  privileged action.
- **Role-based Access Control** - Database-level security isolation
- **Audit Logging** - Commands and admin actions that apply or remove
  masks are recorded in ``MaskingLog``
- **Fails Closed** - A request that should be masked fails when masking
  cannot be set up, instead of returning real data
- **Validated Functions** - Masking functions must come from the
  ``anon`` schema unless you allow custom ones, and the extension
  validates every rule

📦 Requirements
---------------

- **Python** 3.11+
- **Django** 5.2+
- **PostgreSQL** 14+ (15+ with Django 6.1) with the `Anonymizer
  extension <https://postgresql-anonymizer.readthedocs.io/>`__ 3.3.1+,
  loaded through ``shared_preload_libraries`` or
  ``session_preload_libraries``. Earlier releases return real data to
  masked roles in some queries, so masked requests fail on them. Use the
  latest release, which fixes further bypasses.
- A PostgreSQL driver for Django:
  `psycopg <https://www.psycopg.org/psycopg3/>`__ 3 (recommended) or
  psycopg2

🚧 Cloud Platform Support
-------------------------

========================== ========== ============================
Platform                   Support    Notes
========================== ========== ============================
**Self-hosted PostgreSQL** ✅ Full    Recommended for production
**Docker**                 ✅ Full    Pre-built images available
**AWS RDS**                ❌ Limited Extension requires superuser
**Azure PostgreSQL**       ❌ Limited Extension not available
**Google Cloud SQL**       ❌ Limited Extension not available
**Heroku Postgres**        ❌ Limited Extension not available
========================== ========== ============================

..

   **Note:** Managed cloud services don’t support the PostgreSQL
   Anonymizer extension. Use self-hosted PostgreSQL or Docker for full
   functionality.

🧪 Example Project
------------------

.. code:: bash

   git clone https://github.com/CuriousLearner/django-postgres-anonymizer.git
   cd django-postgres-anonymizer/example_project
   pip install -e .. "psycopg[binary]"
   createdb postgres_anon_example
   export DB_USER=your_username DB_PASSWORD=your_password  # a PostgreSQL superuser
   python manage.py migrate
   python manage.py anon_init
   python manage.py createsuperuser
   python manage.py runserver

Visit ``http://localhost:8000`` to explore the interactive demo.

🤝 Contributing
---------------

We welcome contributions! See our `Contributing
Guide <https://django-postgres-anonymizer.readthedocs.io/en/latest/contributing.html>`__
for details.

- **🐛 Bug Reports** - `GitHub
  Issues <https://github.com/CuriousLearner/django-postgres-anonymizer/issues>`__
- **💡 Feature Requests** - `GitHub
  Discussions <https://github.com/CuriousLearner/django-postgres-anonymizer/discussions>`__
- **🔒 Security Issues** - sanyam@sanyamkhurana.com

📄 License
----------

BSD-3-Clause License. See `LICENSE <LICENSE>`__ for details.

🙏 Acknowledgments
------------------

- `PostgreSQL
  Anonymizer <https://postgresql-anonymizer.readthedocs.io/>`__ - Core
  anonymization engine
- Django community - Framework excellence
- Contributors and early adopters - Valuable feedback

--------------

**⭐ Star this project** if you find it useful!

**📚** `Read the
Docs <https://django-postgres-anonymizer.readthedocs.io/>`__ **\| 🐛**
`Report
Issues <https://github.com/CuriousLearner/django-postgres-anonymizer/issues>`__
**\| 💬**
`Discussions <https://github.com/CuriousLearner/django-postgres-anonymizer/discussions>`__

.. |Tests| image:: https://github.com/CuriousLearner/django-postgres-anonymizer/actions/workflows/test.yml/badge.svg?branch=main
   :target: https://github.com/CuriousLearner/django-postgres-anonymizer/actions/workflows/test.yml
.. |Coverage| image:: https://codecov.io/gh/CuriousLearner/django-postgres-anonymizer/branch/main/graph/badge.svg
   :target: https://codecov.io/gh/CuriousLearner/django-postgres-anonymizer
.. |License| image:: https://img.shields.io/pypi/l/django-postgres-anonymizer
   :target: https://pypi.python.org/pypi/django-postgres-anonymizer/
.. |Downloads| image:: https://static.pepy.tech/badge/django-postgres-anonymizer?period=total&units=international_system&left_color=black&right_color=darkgreen&left_text=Downloads
   :target: https://pepy.tech/project/django-postgres-anonymizer
.. |Python| image:: https://img.shields.io/badge/Made%20with-Python-1f425f.svg
   :target: https://www.python.org/
.. |Maintained| image:: https://img.shields.io/badge/Maintained%3F-yes-green.svg
   :target: https://GitHub.com/CuriousLearner/django-postgres-anonymizer/graphs/commit-activity
.. |PyPI version| image:: https://badge.fury.io/py/django-postgres-anonymizer.svg
   :target: https://pypi.python.org/pypi/django-postgres-anonymizer/
.. |PRs Welcome| image:: https://img.shields.io/badge/PRs-welcome-brightgreen.svg?style=flat-square
   :target: http://makeapullrequest.com
.. |Python versions| image:: https://img.shields.io/pypi/pyversions/django-postgres-anonymizer.svg
   :target: https://pypi.org/project/django-postgres-anonymizer/
.. |Django versions| image:: https://img.shields.io/pypi/djversions/django-postgres-anonymizer.svg
   :target: https://pypi.org/project/django-postgres-anonymizer/
.. |GitHub stars| image:: https://img.shields.io/github/stars/CuriousLearner/django-postgres-anonymizer?style=social
   :target: https://github.com/CuriousLearner/django-postgres-anonymizer
.. |Security: bandit| image:: https://img.shields.io/badge/security-bandit-yellow.svg
   :target: https://github.com/PyCQA/bandit
.. |Code style: ruff| image:: https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json
   :target: https://github.com/astral-sh/ruff

.. toctree::
   :hidden:
   :maxdepth: 2
   :caption: Getting Started

   getting-started/index

.. toctree::
   :hidden:
   :maxdepth: 2
   :caption: User Guide

   guides/usage-patterns

.. toctree::
   :hidden:
   :maxdepth: 2
   :caption: Examples & Use Cases

   examples/django-auth

.. toctree::
   :hidden:
   :maxdepth: 2
   :caption: Deployment

   deployment/production

.. toctree::
   :hidden:
   :maxdepth: 2
   :caption: Reference

   reference/settings
   reference/api

.. toctree::
   :hidden:
   :maxdepth: 1
   :caption: Development

   contributing
   changelog
