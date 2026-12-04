"""Shared test fixtures."""

import duckdb
import pytest

from src.config import DB_PATH


@pytest.fixture(scope="session")
def db():
    """A read-only connection to the built database.

    Tests that need real data are skipped, with the reason shown, until
    `python -m src.ingest` has been run.
    """
    if not DB_PATH.exists():
        pytest.skip(f"{DB_PATH.name} not built yet: run `python -m src.ingest --leagues all`")
    con = duckdb.connect(str(DB_PATH), read_only=True)
    yield con
    con.close()
