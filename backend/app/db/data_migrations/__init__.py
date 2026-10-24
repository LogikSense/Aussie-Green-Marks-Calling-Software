"""One-off data transformations invoked from Alembic migrations.

Kept in the application package (not under ``alembic/``, which shadows the
Alembic library at import time) so the transformations are importable and
testable on their own.
"""
