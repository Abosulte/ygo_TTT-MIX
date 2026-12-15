import sqlite3
import unittest
from unittest.mock import patch

from tools.pack_ypk import check_database, require_sqlite


class RuntimeTests(unittest.TestCase):
    def test_no_deserialize_gives_clear_error(self):
        with patch.object(sqlite3, "Connection", object):
            with self.assertRaisesRegex(SystemExit, "Python 3.11.*deserialize"):
                require_sqlite()


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        require_sqlite()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        for table in ("datas", "texts"):
            self.db.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY)")
            self.db.execute(f"INSERT INTO {table} VALUES (1)")

    def test_valid(self):
        check_database(self.db.serialize())

    def test_missing_card(self):
        for table in ("datas", "texts"):
            with self.subTest(table=table), self.assertRaises(ValueError):
                self.db.execute(f"DELETE FROM {table}")
                check_database(self.db.serialize())
            self.db.execute(f"INSERT INTO {table} VALUES (1)")

    def test_missing_table(self):
        self.db.execute("DROP TABLE texts")
        with self.assertRaises(sqlite3.Error):
            check_database(self.db.serialize())

    def test_invalid_file(self):
        with self.assertRaises(ValueError):
            check_database(b"invalid")
