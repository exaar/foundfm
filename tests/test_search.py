"""Search folding: any-language case-insensitive, ё = е (SQLite's own lower()/LIKE only fold ASCII)."""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import db  # noqa: E402


class Fold(unittest.TestCase):
    def test_fold(self):
        self.assertEqual(db.fold("Море"), "море")
        self.assertEqual(db.fold("ЗЕЛЁНЫЙ Сад"), "зеленый сад")
        self.assertEqual(db.fold("Straße"), "strasse")
        self.assertEqual(db.fold(None), "")

    def test_sql_like_with_fold(self):
        c = sqlite3.connect(":memory:")
        c.create_function("fold", 1, db.fold, deterministic=True)
        c.executescript("CREATE TABLE a (name TEXT); INSERT INTO a VALUES ('Море'), ('Лёд и пламя'), ('Opening Song');")
        q = lambda s: [r[0] for r in c.execute("SELECT name FROM a WHERE fold(name) LIKE ?", (f"%{db.fold(s)}%",))]
        self.assertEqual(q("море"), ["Море"])
        self.assertEqual(q("МОРЕ"), ["Море"])
        self.assertEqual(q("лед"), ["Лёд и пламя"])
        self.assertEqual(q("OPENING SONG"), ["Opening Song"])
        # the bug this fixes: plain SQLite does not fold Cyrillic
        self.assertEqual(c.execute("SELECT lower('Море') LIKE 'море'").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
