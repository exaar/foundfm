"""Possible-duplicates queue with Spotify names: release-tag grouping, Spotify-first order, preselected spelling."""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import admin  # noqa: E402


def lib(tracks, spotify_ids=()):
    """tracks: [(track_id, name, scrobbles)] of one artist; scrobbles of tracks in spotify_ids come from Spotify."""
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE artists (id INTEGER PRIMARY KEY, key TEXT, name TEXT);
        CREATE TABLE albums (id INTEGER PRIMARY KEY, key TEXT, name TEXT, artist_id INTEGER);
        CREATE TABLE tracks (id INTEGER PRIMARY KEY, key TEXT, name TEXT, artist_id INTEGER);
        CREATE TABLE scrobbles (id INTEGER PRIMARY KEY, ts INTEGER, artist_id INTEGER, album_id INTEGER, track_id INTEGER);
        CREATE TABLE sources (scrobble_id INTEGER PRIMARY KEY, source TEXT NOT NULL);
        INSERT INTO artists VALUES (1, 'a', 'Artist');""")
    sid = 0
    for tid, name, n in tracks:
        c.execute("INSERT INTO tracks VALUES (?, ?, ?, 1)", (tid, name.casefold(), name))
        for _ in range(n):
            sid += 1
            c.execute("INSERT INTO scrobbles VALUES (?, ?, 1, NULL, ?)", (sid, sid, tid))
            if tid in spotify_ids:
                c.execute("INSERT INTO sources VALUES (?, 'spotify:live')", (sid,))
    return c


class Untagged(unittest.TestCase):
    def test_strips_release_tags_only(self):
        for name, want in [("Song - Remastered 2011", "Song"), ("Song - 2011 Remaster", "Song"),
                           ("Album (Deluxe Edition)", "Album"), ("Album [Remastered]", "Album"),
                           ("Album (20th Anniversary Edition) [Remastered]", "Album"),
                           ("Song - Live", "Song - Live"), ("Song - Radio Edit", "Song - Radio Edit"),
                           ("Song (Remix)", "Song (Remix)"), ("Bad Karma (10th Anniversary Remixes)", "Bad Karma (10th Anniversary Remixes)"),
                           ("Song - Remastered 2011 Live Edit", "Song - Remastered 2011 Live Edit"), ("Remastered Love", "Remastered Love")]:
            self.assertEqual(admin._untagged(name), want, name)


class SpotifyDuplicates(unittest.TestCase):
    def test_remaster_tag_groups_and_keeps_plain_name(self):
        g = admin._compute_duplicates(lib([(1, "Song", 10), (2, "Song - Remastered 2011", 2)], {2}), "track")
        self.assertEqual(len(g), 1)
        self.assertTrue(g[0]["spotify"])
        self.assertEqual(g[0]["pick"], 1)  # a tag is not a better spelling
        self.assertIn("remaster", g[0]["why"])

    def test_spotify_spelling_preselected(self):
        g = admin._compute_duplicates(lib([(1, "Whoa Nelly (tech house edit)", 10), (2, "Whoa Nelly - Tech House Edit", 1)],
                                          {2}), "track")
        self.assertEqual(g[0]["pick"], 2)
        self.assertEqual({m["id"]: m["spotify"] for m in g[0]["members"]}, {1: 0, 2: 1})

    def test_spotify_groups_first(self):
        g = admin._compute_duplicates(lib([(1, "Big", 50), (2, "BIG", 40), (3, "Small", 2), (4, "small", 1)], {4}),
                                      "track")
        self.assertEqual([x["spotify"] for x in g], [True, False])
        self.assertEqual(g[0]["pick"], 4)

    def test_without_spotify_unchanged(self):
        g = admin._compute_duplicates(lib([(1, "Song", 3), (2, "song", 5)]), "track")
        self.assertFalse(g[0]["spotify"])
        self.assertEqual(g[0]["pick"], 2)  # most scrobbled first, as before

    def test_live_version_not_grouped(self):
        self.assertEqual(admin._compute_duplicates(lib([(1, "Song", 3), (2, "Song - Live", 1)], {2}), "track"), [])

    def test_no_sources_table(self):
        c = lib([(1, "Song", 3), (2, "song", 5)])
        c.execute("DROP TABLE sources")
        self.assertFalse(admin._compute_duplicates(c, "track")[0]["spotify"])


if __name__ == "__main__":
    unittest.main()
