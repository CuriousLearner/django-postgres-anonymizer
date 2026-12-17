# Simplified Dockerfile for django-postgres-anon testing and development

# Base Python image
FROM python:3.13-slim AS base

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# PostgreSQL client from the PostgreSQL apt repository: pg_dump must be at least as new as the server
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-common ca-certificates curl git \
    && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

# Create app directory
WORKDIR /app

# Copy packaging metadata
COPY pyproject.toml .
COPY README.md .
COPY LICENSE .
COPY MANIFEST.in .

RUN pip install --no-cache-dir --upgrade pip

# Development/Test image
FROM base AS development

# Copy application code
COPY django_postgres_anon/ ./django_postgres_anon/
COPY tests/ ./tests/
COPY example_project/ ./example_project/

# Install the package with test and development dependencies
RUN pip install --no-cache-dir -e ".[dev]" ipython

# Create directories for reports
RUN mkdir -p /app/reports

# Default command
CMD ["pytest", "tests/", "-v"]

# Production image (minimal)
FROM base AS production

# Copy only necessary files
COPY django_postgres_anon/ ./django_postgres_anon/

# Install package
RUN pip install .

# Non-root user for security
RUN useradd --create-home --shell /bin/bash app
USER app

CMD ["python", "-c", "import django_postgres_anon; print(f'Django PostgreSQL Anonymizer v{django_postgres_anon.__version__}')"]
