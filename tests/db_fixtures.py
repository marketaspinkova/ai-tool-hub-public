"""Test databases: a temporary SQLite file, or PostgreSQL when TEST_DATABASE_URL is set.

TEST_DATABASE_URL must point to an empty, disposable database; its public schema is
dropped and recreated before each PostgreSQL test.
"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_tool_hub.storage import Store, _POOLS

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")


def close_pools():
    for pool in _POOLS.values():
        pool.close()
    _POOLS.clear()


class SQLiteCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Store(path=str(Path(directory.name) / "hub.db"))
        self.db.init()


@unittest.skipUnless(TEST_DATABASE_URL, "Set TEST_DATABASE_URL to run PostgreSQL checks")
class PostgresCase(unittest.TestCase):
    def setUp(self):
        import psycopg
        close_pools()
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE")
            conn.execute("CREATE SCHEMA public")
        self.db = Store(TEST_DATABASE_URL)
        self.db.init()

    @classmethod
    def tearDownClass(cls):
        close_pools()
