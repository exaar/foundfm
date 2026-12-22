"""Images: a track shows its top album's cover (then its artist's); a fallback is flagged provisional; a cover-less
album is looked at again once Cover Art Archive has more ids for it than when the miss was recorded.
Run: python3 -I -m unittest discover -s tests   (from FoundFM/)"""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin  # noqa: E402
import db  # noqa: E402
import server  # noqa: E402
from test_ops import Base  # noqa: E402


class TestImages(Base):
    def setUp(self):
        super().setUp()
        self.build()
        self.saved_img = (server.IMG_DIR, admin.CUSTOM_DIR, server.conn, server._caa_urls)
        server.IMG_DIR = self.tmp / "img"
        admin.CUSTOM_DIR = server.IMG_DIR / "custom"
        server.IMG_DIR.mkdir()

        def conn():
            c = sqlite3.connect(db.DB_PATH)
            c.row_factory = sqlite3.Row
            return c
        server.conn = conn
        server._caa_urls = lambda eid: self.caa
        self.caa = []
        c = conn()
        self.tid = c.execute("SELECT id FROM tracks WHERE key = 'short song'").fetchone()[0]
        self.alid = c.execute("SELECT id FROM albums WHERE key = 'second album'").fetchone()[0]
        self.arid = c.execute("SELECT id FROM artists WHERE key = 'second band'").fetchone()[0]
        self.nid = c.execute("SELECT id FROM tracks WHERE key = 'loud song'").fetchone()[0]   # no album
        c.close()

    def tearDown(self):
        server.IMG_DIR, admin.CUSTOM_DIR, server.conn, server._caa_urls = self.saved_img
        super().tearDown()

    def put(self, name, data=b"x"):
        (server.IMG_DIR / name).write_bytes(data)

    def test_track_shows_its_albums_cover_and_that_is_final(self):
        self.put(f"album-{self.alid}.jpg")
        self.put(f"artist-{self.arid}.jpg")
        st, path, final = server.image_for("track", self.tid)
        self.assertEqual((st, path.name, final), ("ok", f"album-{self.alid}.jpg", True))

    def test_artist_image_is_only_a_provisional_fallback(self):
        self.put(f"album-{self.alid}.miss", b"dz2,caa:0")
        self.put(f"artist-{self.arid}.jpg")
        st, path, final = server.image_for("track", self.tid)
        self.assertEqual((st, path.name, final), ("ok", f"artist-{self.arid}.jpg", False))
        self.put(f"album-{self.alid}.jpg")   # the cover turns up later: the very next answer is the album's
        self.assertEqual(server.image_for("track", self.tid)[1].name, f"album-{self.alid}.jpg")

    def test_no_image_at_all_is_not_final_for_a_track(self):
        self.put(f"artist-{self.arid}.miss", b"dz2")
        self.assertEqual(server.image_for("track", self.nid), ("miss", None, False))
        self.assertEqual(server.image_for("artist", self.arid), ("miss", None, True))

    def test_miss_is_retried_when_cover_art_archive_gets_more_ids(self):
        miss = server.IMG_DIR / f"album-{self.alid}.miss"
        miss.write_bytes(b"dz2,caa:0")
        self.assertTrue(server._miss_is_final("album", self.alid, miss))            # nothing new to try
        self.caa = ["u1"]
        self.assertFalse(server._miss_is_final("album", self.alid, miss))           # got a MusicBrainz id since
        miss.write_bytes(b"dz2,caa:1")
        self.assertTrue(server._miss_is_final("album", self.alid, miss))            # that one was tried
        self.caa = ["u1", "u2"]
        self.assertFalse(server._miss_is_final("album", self.alid, miss))           # its release group appeared
        miss.write_bytes(b"dz2,caa")                                                # marker from before the count existed
        self.assertFalse(server._miss_is_final("album", self.alid, miss))
        self.assertTrue(server._miss_is_final("artist", self.arid, miss))

    def test_miss_of_an_older_deezer_matcher_is_tried_again(self):
        miss = server.IMG_DIR / f"artist-{self.arid}.miss"
        for old in (b"deezer", b"deezer,caa:0"):
            miss.write_bytes(old)
            self.assertFalse(server._miss_is_final("artist", self.arid, miss))

    def test_grey_placeholder_pictures_are_recognised_and_moved_aside(self):
        fake = b"not really a silhouette"
        saved = server.PLACEHOLDERS
        import hashlib
        server.PLACEHOLDERS = {hashlib.md5(fake).hexdigest()}
        try:
            self.assertTrue(server.is_placeholder(fake))
            self.assertFalse(server.is_placeholder(b"a real picture"))
            self.put(f"artist-{self.arid}.jpg", fake)
            self.put(f"album-{self.alid}.jpg", b"a real picture")
            self.assertEqual(server.purge_placeholders(), 1)
            self.assertFalse((server.IMG_DIR / f"artist-{self.arid}.jpg").exists())
            self.assertTrue((server.IMG_DIR / ".placeholders" / f"artist-{self.arid}.jpg").exists())   # moved, never deleted
            self.assertEqual(server._img_status("artist", self.arid), "none")
            self.assertEqual(server._img_status("album", self.alid), "ok")
            self.assertEqual(server.image_for("artist", self.arid), ("miss", None, True))
        finally:
            server.PLACEHOLDERS = saved


if __name__ == "__main__":
    unittest.main()
