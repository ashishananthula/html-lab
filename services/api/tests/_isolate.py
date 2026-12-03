"""Import before anything from app: tests must never touch a real database.

app.config reads DATABASE_URL once, on first import, and defaults to the local
Postgres that docker compose publishes. Overwrite it unconditionally.
"""

import os
import tempfile
from pathlib import Path

os.environ["DATABASE_URL"] = f"sqlite:///{Path(tempfile.mkdtemp()) / 'test.db'}"

from sqlalchemy import BigInteger  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402


# SQLite only auto-increments a primary key declared as INTEGER.
@compiles(BigInteger, "sqlite")
def _sqlite_big_integer(type_, compiler, **kw):
    return "INTEGER"
