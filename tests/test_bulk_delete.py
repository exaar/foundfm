"""Deleting whole tracks in bulk: the totals shown in the confirmation and one batch of hide ops.
Run: python3 -I -m unittest discover -s tests   (from FoundFM/)"""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin  # noqa: E402
import db  # noqa: E402
from test_ops import Base  # noqa: E402


class TestBulkDelete(Base):
    def setUp(self):
        super().setUp()
        self.build()
        self.c = sqlite3.connect(db.DB_PATH)
        self.c.row_factory = sqlite3.Row

    def tearDown(self):
        self.c.close()
        super().tearDown()

    def ids(self, *keys):
        return [self.c.execute("SELECT id FROM tracks WHERE key = ?", (k,)).fetchone()[0] for k in keys]

    def test_totals_count_every_scrobble_of_the_marked_tracks(self):
        t = admin.track_totals(self.c, {"ids": ",".join(map(str, self.ids("opening song", "short song")))})
        self.assertEqual({i["name"]: i["n"] for i in t["items"]}, {"Opening Song": 2, "Short Song": 1})
        self.assertEqual(t["scrobbles"], 3)
        self.assertEqual(t["items"][0]["name"], "Opening Song")   # biggest first

    def test_bad_input_is_refused(self):
        for q in ({}, {"ids": ""}, {"ids": "x,1"}, {"ids": ",".join(map(str, range(5001)))}):
            with self.assertRaises(admin.Bad):
                admin.track_totals(self.c, q)

    def test_one_batch_deletes_whole_tracks_and_nothing_else(self):
        ids = self.ids("opening song", "loud song")
        ops = admin.to_ops(self.c, [{"type": "hide", "track_id": i} for i in ids])
        self.assertEqual([o[0] for o in ops], ["hide", "hide"])
        self.assertTrue(all(o[1]["ts"] is None for o in ops))
        self.build([{"id": n, "type": t, "payload": p} for n, (t, p, _) in enumerate(ops, 1)])
        left = {r[0] for r in self.q("SELECT t.key FROM scrobbles s JOIN tracks t ON t.id = s.track_id")}
        self.assertNotIn("opening song", left)
        self.assertNotIn("loud song", left)
        self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles")[0][0], 7 - 2 - 1)

    def test_a_play_that_comes_after_the_delete_is_a_new_play(self):
        tid = self.ids("opening song")[0]
        (typ, payload, _), = admin.to_ops(self.c, [{"type": "hide", "track_id": tid}])
        self.assertEqual(payload["until"], 1000)   # the newest play it had
        op = {"id": 1, "type": typ, "payload": payload}
        self.build([op])
        self.assertEqual(self.q("SELECT COUNT(*) FROM tracks WHERE key = 'opening song'")[0][0], 0)
        with open(self.csv, "a", encoding="utf-8", newline="") as f:   # a later play shows up in the data
            f.write("2000,x,Main Band,,First Album,,Opening Song,\r\n")
        self.build([op])
        self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles s JOIN tracks t ON t.id = s.track_id WHERE t.key = 'opening song'")[0][0], 1)
        self.assertEqual(self.q("SELECT MIN(ts) FROM scrobbles s JOIN tracks t ON t.id = s.track_id WHERE t.key = 'opening song'")[0][0], 2000)

    def test_a_delete_logged_before_the_cutoff_existed_covers_what_existed_then(self):
        import edits
        saved = edits.EDITS_DB
        edits.EDITS_DB = self.tmp / "edits.db"
        try:
            c = edits._c()
            c.execute("INSERT INTO ops(ts, type, payload, label) VALUES (1500, 'hide', ?, 'x')",
                      ('{"a": "main band", "t": "opening song", "ts": null}',))
            c.commit()
            c.close()
            self.assertEqual(edits.active()[0]["payload"]["until"], 1500)
        finally:
            edits.EDITS_DB = saved


if __name__ == "__main__":
    unittest.main()
