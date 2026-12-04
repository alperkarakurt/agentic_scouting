"""Shared test fixtures."""

import pytest

from src.config import DB_PATH
from src.safety import open_read_only


@pytest.fixture(scope="session")
def db():
    """A read-only connection to the built database.

    Tests that need real data are skipped, with the reason shown, until
    `python -m src.ingest` has been run. The connection has the same hardened
    settings as the agent's tools: DuckDB refuses two connections to one file
    with different settings in the same process.
    """
    if not DB_PATH.exists():
        pytest.skip(f"{DB_PATH.name} not built yet: run `python -m src.ingest --leagues all`")
    con = open_read_only()
    yield con
    con.close()
