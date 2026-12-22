"""Spotify source tests: PKCE login, polling, history import, merging with the CSV. Spotify is a fake in this
file (spotify._http is replaced), nothing goes to the network.
Run: python -m unittest discover -s tests   (from FoundFM/)"""
import base64
import csv
import hashlib
import importlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import db  # noqa: E402
import edits  # noqa: E402
import spotify  # noqa: E402

HEADER = ["uts", "utc_time", "artist", "artist_mbid", "album", "album_mbid", "track", "track_mbid"]
T0 = 1_700_000_000  # a Unix time in seconds


def iso(ms):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + f".{ms % 1000:03d}Z"


def item(end_s, artist, track, album="Album", dur_ms=200_000, uri=None):
    """One recently-played item that ended at `end_s` (seconds)."""
    return {"played_at": iso(end_s * 1000), "track": {
        "type": "track", "name": track, "duration_ms": dur_ms, "uri": uri or f"spotify:track:{artist}-{track}",
        "artists": [{"name": artist, "uri": "spotify:artist:x"}], "album": {"name": album, "uri": "spotify:album:x"}}}


def record(end_s, artist, track, ms, reason="trackdone", album="Album", uri=None):
    """One Extended streaming history record that ended at `end_s` (seconds)."""
    return {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end_s)), "ms_played": ms,
            "master_metadata_track_name": track, "master_metadata_album_artist_name": artist,
            "master_metadata_album_album_name": album, "spotify_track_uri": uri or f"spotify:track:{artist}-{track}",
            "reason_end": reason, "skipped": reason != "trackdone"}


class FakeSpotify:
    """accounts.spotify.com + api.spotify.com, enough for the code under test."""

    def __init__(self):
        self.calls, self.forced, self.codes, self.recent = [], [], {}, []
        self.access, self.refresh_token, self.n = "AT-1", "RT-1", 1
        self.overlap = False  # True: also return the item AT the cursor (Spotify sometimes repeats one)

    def _tokens(self, rotate_refresh=False):
        self.n += 1
        self.access = f"AT-{self.n}"
        d = {"access_token": self.access, "token_type": "Bearer", "expires_in": 3600, "scope": spotify.SCOPE}
        if rotate_refresh:
            d["refresh_token"] = self.refresh_token
        return 200, {}, json.dumps(d).encode()

    def __call__(self, method, url, data=None, headers=None):
        self.calls.append((method, url, data, dict(headers or {})))
        if self.forced:
            return self.forced.pop(0)
        u = urllib.parse.urlparse(url)
        if u.path == "/api/token":
            f = dict(urllib.parse.parse_qsl(data.decode()))
            if f["client_id"] != "test-client":
                return 400, {}, b'{"error":"invalid_client"}'
            if f["grant_type"] == "authorization_code":
                want = self.codes.pop(f["code"], None)
                got = base64.urlsafe_b64encode(hashlib.sha256(f["code_verifier"].encode()).digest()).rstrip(b"=").decode()
                if want != got or f["redirect_uri"] != spotify.redirect_uri():
                    return 400, {}, b'{"error":"invalid_grant","error_description":"bad verifier"}'
                return self._tokens(rotate_refresh=True)
            if f["grant_type"] == "refresh_token":
                if f["refresh_token"] != self.refresh_token:
                    return 400, {}, b'{"error":"invalid_grant","error_description":"Refresh token revoked"}'
                return self._tokens()
        if u.path == "/v1/me/player/recently-played":
            if headers.get("Authorization") != f"Bearer {self.access}":
                return 401, {}, b'{"error":{"status":401,"message":"The access token expired"}}'
            q = dict(urllib.parse.parse_qsl(u.query))
            after = int(q.get("after", 0))
            items = [i for i in self.recent if spotify.parse_ms(i["played_at"]) > after - (1 if self.overlap else 0)]
            items = sorted(items, key=lambda i: i["played_at"], reverse=True)[:int(q["limit"])]
            cur = {"after": str(spotify.parse_ms(items[0]["played_at"]))} if items else None
            return 200, {}, json.dumps({"items": items, "cursors": cur, "limit": int(q["limit"])}).encode()
        return 404, {}, b"{}"


class Base(unittest.TestCase):
    CSV_ROWS = []

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foundfm-spotify-test-"))
        self.csv = self.tmp / "in.csv"
        self.write_csv(self.CSV_ROWS)
        self.saved_db = (db.DATA, db.DB_PATH, db.IDS_DB, db.MB_DB, db.SPOTIFY_DB, db.DEFAULT_CSV)
        db.DATA, db.DB_PATH, db.IDS_DB = self.tmp, self.tmp / "lib.db", self.tmp / "ids.db"
        db.MB_DB, db.SPOTIFY_DB, db.DEFAULT_CSV = self.tmp / "mb.db", self.tmp / "spotify.db", self.csv
        self.saved_edits = (edits.EDITS_DB, edits.TOKEN_FILE)
        edits.EDITS_DB, edits.TOKEN_FILE = self.tmp / "edits.db", self.tmp / "admin.token"
        self.saved_env = os.environ.pop("FOUNDFM_NO_SPOTIFY", None)
        self.fake = FakeSpotify()
        self.saved_sp = (spotify._http, spotify.CLIENT_ID, spotify._rebuild)
        spotify._http, spotify.CLIENT_ID = self.fake, "test-client"
        self.rebuilds = []
        spotify._rebuild = lambda: self.rebuilds.append(1)
        spotify._pending.clear()
        spotify._fails[0], spotify._dirty[0] = 0, False

    def tearDown(self):
        spotify.stop(5)
        db.DATA, db.DB_PATH, db.IDS_DB, db.MB_DB, db.SPOTIFY_DB, db.DEFAULT_CSV = self.saved_db
        edits.EDITS_DB, edits.TOKEN_FILE = self.saved_edits
        spotify._http, spotify.CLIENT_ID, spotify._rebuild = self.saved_sp
        if self.saved_env is not None:
            os.environ["FOUNDFM_NO_SPOTIFY"] = self.saved_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_csv(self, rows):
        with open(self.csv, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(HEADER)
            for ts, ar, al, tr in rows:
                w.writerow([ts, "x", ar, "", al, "", tr, ""])

    def q(self, sql, *a, path=None):
        c = sqlite3.connect(path or db.DB_PATH)
        try:
            return c.execute(sql, a).fetchall()
        finally:
            c.close()

    def login(self):
        url = urllib.parse.urlparse(spotify.connect_url())
        p = dict(urllib.parse.parse_qsl(url.query))
        self.fake.codes["code-1"] = p["code_challenge"]
        self.assertTrue(spotify.callback({"code": "code-1", "state": p["state"]}))
        return p

    def plays(self, where="1"):
        return self.q(f"SELECT source, ts, artist, track, counted, why FROM plays WHERE {where} ORDER BY ts",
                      path=db.SPOTIFY_DB)

    def build(self, ops=None):
        return db.build(self.csv, db.DB_PATH, ops or [])

    def lib_rows(self):
        return self.q("SELECT s.ts, a.name, t.name, al.name, src.source FROM scrobbles s JOIN artists a ON a.id = s.artist_id "
                      "JOIN tracks t ON t.id = s.track_id LEFT JOIN albums al ON al.id = s.album_id "
                      "LEFT JOIN sources src ON src.scrobble_id = s.id ORDER BY s.ts, s.id")


# ---------------------------------------------------------------- OAuth
class TestOAuth(Base):
    def test_authorize_url_uses_pkce_s256_and_loopback_ip(self):
        url = urllib.parse.urlparse(spotify.connect_url())
        p = dict(urllib.parse.parse_qsl(url.query))
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", "https://accounts.spotify.com/authorize")
        self.assertEqual((p["response_type"], p["code_challenge_method"], p["scope"], p["client_id"]),
                         ("code", "S256", spotify.SCOPE, "test-client"))
        self.assertTrue(p["scope"].startswith("user-read-recently-played "))
        self.assertTrue(p["redirect_uri"].startswith("http://127.0.0.1:"))
        self.assertTrue(p["redirect_uri"].endswith("/api/admin/spotify/callback"))
        verifier = spotify._pending[p["state"]][0]
        self.assertTrue(43 <= len(verifier) <= 128)
        want = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(p["code_challenge"], want)
        self.assertNotIn("client_secret", url.query)

    def test_callback_exchanges_code_and_stores_token_privately(self):
        self.login()
        tok = json.loads((self.tmp / "spotify.token.json").read_text())
        self.assertEqual((tok["access_token"], tok["refresh_token"]), (self.fake.access, "RT-1"))
        form = dict(urllib.parse.parse_qsl(self.fake.calls[-1][2].decode()))
        self.assertEqual(form["grant_type"], "authorization_code")
        self.assertIn("code_verifier", form)
        self.assertNotIn("client_secret", form)
        if os.name == "posix":
            self.assertEqual((self.tmp / "spotify.token.json").stat().st_mode & 0o777, 0o600)
        st = json.dumps(spotify.status())
        self.assertTrue(spotify.status()["connected"])
        self.assertNotIn(tok["access_token"], st)
        self.assertNotIn(tok["refresh_token"], st)

    def test_callback_rejects_unknown_state_and_reused_state(self):
        self.assertFalse(spotify.callback({"code": "x", "state": "forged"}))
        self.assertIn("expired login", spotify.status()["last_error"])
        p = self.login()
        spotify.disconnect()
        self.fake.codes["code-2"] = p["code_challenge"]
        self.assertFalse(spotify.callback({"code": "code-2", "state": p["state"]}))  # single use
        self.assertFalse(spotify.connected())

    def test_callback_reports_access_denied(self):
        url = urllib.parse.urlparse(spotify.connect_url())
        state = dict(urllib.parse.parse_qsl(url.query))["state"]
        self.assertFalse(spotify.callback({"error": "access_denied", "state": state}))
        self.assertIn("access_denied", spotify.status()["last_error"])

    def test_refresh_when_expired(self):
        self.login()
        tok = json.loads((self.tmp / "spotify.token.json").read_text())
        tok["expires_at"] = int(time.time()) - 1
        spotify._save_token(tok)
        spotify.api_get("/me/player/recently-played", {"limit": 50})
        kinds = [dict(urllib.parse.parse_qsl(c[2].decode())).get("grant_type") for c in self.fake.calls if c[2]]
        self.assertEqual(kinds, ["authorization_code", "refresh_token"])
        tok2 = json.loads((self.tmp / "spotify.token.json").read_text())
        self.assertEqual(tok2["access_token"], self.fake.access)
        self.assertEqual(tok2["refresh_token"], "RT-1")  # kept when Spotify sends no new one

    def test_refresh_on_401_then_retry(self):
        self.login()
        self.fake.access = "rotated-on-the-server"  # our stored token is now rejected
        d = spotify.api_get("/me/player/recently-played", {"limit": 50})
        self.assertEqual(d["items"], [])
        api = [c for c in self.fake.calls if "recently-played" in c[1]]
        self.assertEqual(len(api), 2)
        self.assertNotEqual(api[0][3]["Authorization"], api[1][3]["Authorization"])

    def test_revoked_refresh_token_disconnects(self):
        self.login()
        self.fake.refresh_token = "something else"
        with self.assertRaises(spotify.SpotifyError):
            spotify.refresh()
        self.assertFalse(spotify.connected())

    def test_switched_off_or_unconfigured(self):
        os.environ["FOUNDFM_NO_SPOTIFY"] = "1"
        try:
            with self.assertRaises(spotify.SpotifyError):
                spotify.connect_url()
            self.assertFalse(spotify.start())
        finally:
            del os.environ["FOUNDFM_NO_SPOTIFY"]
        spotify.CLIENT_ID = None
        with self.assertRaises(spotify.SpotifyError):
            spotify.connect_url()
        self.assertFalse(spotify.start())


# ---------------------------------------------------------------- polling
class TestPoll(Base):
    def test_poll_stores_plays_once_and_moves_the_cursor(self):
        self.login()
        self.fake.recent = [item(T0 + 600, "A", "One", dur_ms=180_000), item(T0 + 900, "B", "Two")]
        self.assertEqual(spotify.poll_once(), 2)
        rows = self.plays()
        self.assertEqual([(r[0], r[1]) for r in rows], [("live", T0 + 600 - 180), ("live", T0 + 900 - 200)])
        cursor = (T0 + 900) * 1000
        self.assertEqual(self.q("SELECT v FROM state WHERE k = 'cursor'", path=db.SPOTIFY_DB)[0][0], str(cursor))
        # next poll asks only for newer plays; Spotify repeating the newest one (overlap) adds nothing twice
        self.fake.overlap = True
        self.fake.recent.append(item(T0 + 1200, "C", "Three"))
        self.assertEqual(spotify.poll_once(), 1)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.fake.calls[-1][1]).query))
        self.assertEqual(q["after"], str(cursor))
        self.assertEqual(len(self.plays()), 3)
        self.assertEqual(spotify.poll_once(), 0)
        self.assertEqual(len(self.plays()), 3)
        st = spotify.status()
        self.assertEqual((st["plays"]["live"], st["last_added"], st["last_error"]), (3, 0, None))

    def test_cursor_survives_a_restart(self):
        self.login()
        self.fake.recent = [item(T0 + 600, "A", "One")]
        spotify.poll_once()
        importlib.reload(spotify)  # like a new process: nothing in memory (same module object, so tearDown still works)
        spotify._http, spotify.CLIENT_ID = self.fake, "test-client"
        spotify.poll_once()
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.fake.calls[-1][1]).query))
        self.assertEqual(q["after"], str((T0 + 600) * 1000))
        self.assertEqual(len(self.plays()), 1)

    def test_429_honours_retry_after(self):
        self.login()
        self.fake.recent = [item(T0 + 600, "A", "One")]
        self.fake.forced = [(429, {"Retry-After": "7"}, b"")]
        with self.assertRaises(spotify.RateLimited) as e:
            spotify.poll_once()
        self.assertEqual(e.exception.retry_after, 7)
        self.assertEqual(self.plays(), [])
        self.fake.forced = [(429, {"Retry-After": "42"}, b"")]
        self.assertEqual(spotify.tick(), 42)  # the poller sleeps exactly what Spotify asked for
        self.assertIn("429", spotify.status()["last_error"])
        self.assertEqual(spotify.tick(), spotify.POLL_SECONDS)  # then carries on normally
        self.assertEqual(len(self.plays()), 1)
        self.assertIsNone(spotify.status()["last_error"])

    def test_tick_rebuilds_only_on_new_plays_and_backs_off_on_errors(self):
        self.assertEqual(spotify.tick(), spotify.POLL_SECONDS)  # not connected: nothing asked
        self.assertEqual(self.fake.calls, [])
        self.login()
        self.fake.recent = [item(T0 + 600, "A", "One")]
        spotify.tick()
        spotify.tick()
        self.assertEqual(len(self.rebuilds), 1)
        self.fake.forced = [(500, {}, b"{}"), (500, {}, b"{}")]
        self.assertEqual(spotify.tick(), 120)
        self.assertEqual(spotify.tick(), 240)
        self.assertIn("HTTP 500", spotify.status()["last_error"])

    def test_episodes_are_ignored(self):
        self.login()
        ep = item(T0 + 600, "A", "One")
        ep["track"]["type"] = "episode"
        self.fake.recent = [ep]
        self.assertEqual(spotify.poll_once(), 0)

    def test_thread_starts_and_stops_cleanly(self):
        self.assertTrue(spotify.start())
        self.assertFalse(spotify.start())  # only one poller
        time.sleep(0.2)
        self.assertTrue(spotify.STATE["running"])
        t = time.time()
        self.assertTrue(spotify.stop(5))
        self.assertLess(time.time() - t, 2)
        self.assertFalse(spotify.STATE["running"])


# ---------------------------------------------------------------- history import
class TestImport(Base):
    def test_counting_rule_each_branch(self):
        c = spotify._db()
        c.execute("INSERT INTO lengths VALUES (?, ?)", ("spotify:track:L-Half", 200_000))
        c.commit()
        c.close()
        res = spotify.import_records([
            record(T0 + 100, "S", "Short", 29_999, "fwdbtn"),         # < 30 s: never
            record(T0 + 200, "S", "Short done", 20_000, "trackdone"),  # < 30 s even when finished
            record(T0 + 300, "L", "Long", 240_000, "fwdbtn"),          # >= 4 min
            record(T0 + 400, "L", "Done", 31_000, "trackdone"),        # played to the end
            record(T0 + 500, "L", "Half", 100_000, "fwdbtn"),          # half of a known 200 s
            record(T0 + 600, "L", "Half", 99_000, "fwdbtn"),           # just under half
            record(T0 + 700, "L", "Unknown", 120_000, "fwdbtn"),       # no length known
            {**record(T0 + 800, "P", "x", 900_000), "master_metadata_track_name": None,
             "master_metadata_album_artist_name": None, "episode_name": "Pod"},
        ])
        self.assertEqual((res["added"], res["not_counted"], res["short"], res["not_music"]), (3, 2, 2, 1))
        why = {(r[3], r[1]): (r[4], r[5]) for r in self.plays()}
        self.assertEqual(why[("Long", T0 + 300 - 240)], (1, "4min"))
        self.assertEqual(why[("Done", T0 + 400 - 31)], (1, "trackdone"))
        self.assertEqual(why[("Half", T0 + 500 - 100)], (1, "half"))
        self.assertEqual(why[("Half", T0 + 600 - 99)], (0, "partial"))
        self.assertEqual(why[("Unknown", T0 + 700 - 120)], (0, "partial"))

    def test_start_time_is_end_minus_ms_played(self):
        spotify.import_records([{**record(0, "A", "B", 61_500), "ts": "2024-05-01T12:00:00Z"}])
        self.assertEqual(self.plays()[0][1], 1714564800 - 62)  # 12:00:00 UTC minus 61.5 s, rounded down

    def test_length_from_musicbrainz(self):
        self.write_csv([(T0, "Known", "Al", "Song")])
        self.build()
        tid = self.q("SELECT id FROM tracks WHERE key = 'song'")[0][0]
        m = sqlite3.connect(db.MB_DB)
        m.execute("CREATE TABLE track_len (track_id INTEGER PRIMARY KEY, length_ms INTEGER, status TEXT NOT NULL, "
                  "mbid TEXT, checked_at INTEGER NOT NULL)")
        m.execute("INSERT INTO track_len VALUES (?, 180000, 'ok', NULL, 0)", (tid,))
        m.commit()
        m.close()
        res = spotify.import_records([record(T0 + 5000, "Known", "Song", 95_000, "fwdbtn")])
        self.assertEqual(res["added"], 1)
        self.assertEqual(self.plays()[0][5], "half")

    def test_import_is_idempotent_and_recounts_when_a_length_appears(self):
        recs = [record(T0 + 300, "L", "Long", 240_000), record(T0 + 700, "L", "Partial", 100_000, "fwdbtn")]
        self.assertEqual(spotify.import_records(recs)["added"], 1)
        again = spotify.import_records(recs)
        self.assertEqual((again["added"], again["not_counted"], again["already"], again["recounted"]), (0, 0, 2, 0))
        self.assertEqual(len(self.plays()), 2)
        c = spotify._db()
        c.execute("INSERT INTO lengths VALUES (?, ?)", ("spotify:track:L-Partial", 190_000))  # a live poll saw it
        c.commit()
        c.close()
        self.assertEqual(spotify.import_records(recs)["recounted"], 1)
        self.assertEqual(len(self.plays("counted = 1")), 2)

    def test_folder_import_and_bad_files(self):
        d = self.tmp / "export"
        d.mkdir()
        (d / "Streaming_History_Audio_2024.json").write_text(json.dumps([record(T0, "A", "B", 240_000)]))
        (d / "Streaming_History_Video_2024.json").write_text("[]")
        self.assertEqual(spotify.history_files([d]), [d / "Streaming_History_Audio_2024.json"])
        self.assertEqual(spotify.import_paths([d])["added"], 1)
        with self.assertRaises(spotify.SpotifyError):
            spotify.import_records({"not": "a list"})
        with self.assertRaises(spotify.SpotifyError):  # the short "account data" format
            spotify.import_records([{"endTime": "2024-01-01 10:00", "artistName": "A", "trackName": "B", "msPlayed": 1}])

    def test_parse_ms_variants(self):
        self.assertEqual(spotify.parse_ms("2024-05-01T12:00:00Z"), 1714564800000)
        self.assertEqual(spotify.parse_ms("2024-05-01T12:00:00.589Z"), 1714564800589)
        self.assertEqual(spotify.parse_ms("2024-05-01T12:00:00.5Z"), 1714564800500)
        self.assertEqual(spotify.parse_ms("2024-05-01T14:00:00+02:00"), 1714564800000)


# ---------------------------------------------------------------- merging into the library
class TestMerge(Base):
    CSV_ROWS = [(T0, "Main Band", "First Album", "Opening Song"), (T0 - 1000, "Second Band", "Second Album", "Short Song")]

    def add_live(self, *items):
        spotify.store_live(list(items))

    def test_no_spotify_data_changes_nothing(self):
        r = self.build()
        self.assertEqual((r["scrobbles"], r["spotify"]), (2, 0))
        self.assertEqual(self.q("SELECT COUNT(*) FROM sources")[0][0], 0)
        self.assertEqual(self.q("SELECT COUNT(*) FROM meta WHERE k = 'spotify'")[0][0], 0)

    def test_csv_row_wins_within_three_minutes(self):
        # the Spotify copy of the CSV's Opening Song, 170 s off and spelled differently; and Short Song 200 s off (a new play)
        self.add_live(item(T0 + 170 + 200, "main  band", "OPENING SONG", dur_ms=200_000),
                      item(T0 - 1000 + 200 + 200, "Second Band", "Short Song", dur_ms=200_000))
        r = self.build()
        self.assertEqual((r["scrobbles"], r["spotify"]), (3, 1))
        rows = self.lib_rows()
        self.assertEqual([x[4] for x in rows if x[2] == "Opening Song"], [None])  # the CSV row
        self.assertEqual([x[4] for x in rows if x[2] == "Short Song"], [None, "spotify:live"])

    def test_feat_spelling_still_matches(self):
        self.write_csv([(T0, "Solo Artist", "", "Story Song (feat. Guest)")])
        self.add_live(item(T0 + 30 + 200, "Solo Artist", "Story Song - feat. Guest", dur_ms=200_000))
        self.assertEqual(self.build()["scrobbles"], 1)

    def test_live_and_import_of_the_same_play_count_once(self):
        self.write_csv([])
        self.add_live(item(T0 + 200, "Third Band", "Tune One", dur_ms=200_000))
        spotify.import_records([record(T0 + 199, "Third Band", "Tune One", 198_000)])  # same play, other clock
        r = self.build()
        self.assertEqual(r["scrobbles"], 1)
        self.assertEqual(self.lib_rows()[0][4], "spotify:import")
        # an uncounted import record does not swallow the live play
        self.add_live(item(T0 + 5000, "Third Band", "Tune Two", dur_ms=240_000))
        spotify.import_records([record(T0 + 4990, "Third Band", "Tune Two", 60_000, "fwdbtn")])
        self.assertEqual(self.build()["scrobbles"], 2)

    def test_repeat_plays_four_minutes_apart_both_stay(self):
        self.write_csv([(T0, "Duo", "", "Loop Song")])
        self.add_live(item(T0 + 240, "Duo", "Loop Song", dur_ms=240_000),        # = the CSV play
                      item(T0 + 480, "Duo", "Loop Song", dur_ms=240_000),        # repeat, 4 min later
                      item(T0 + 720, "Duo", "Loop Song", dur_ms=240_000))        # and again
        self.assertEqual(self.build()["scrobbles"], 3)
        self.write_csv([])
        self.assertEqual(self.build()["scrobbles"], 3)

    def test_short_track_on_repeat_is_matched_one_to_one(self):
        # a 2-minute song played twice: both plays are in the CSV and in Spotify; neither source loses one
        self.write_csv([(T0, "Ramones", "", "Blitzkrieg Bop"), (T0 + 120, "Ramones", "", "Blitzkrieg Bop")])
        self.add_live(item(T0 + 5 + 120, "Ramones", "Blitzkrieg Bop", dur_ms=120_000),
                      item(T0 + 125 + 120, "Ramones", "Blitzkrieg Bop", dur_ms=120_000),
                      item(T0 + 245 + 120, "Ramones", "Blitzkrieg Bop", dur_ms=120_000))  # a third play only Spotify saw
        self.assertEqual(self.build()["scrobbles"], 3)

    def test_live_and_import_of_a_long_track_skipped_late_count_once(self):
        # an 8-minute track skipped after 250 s: the live start guess (end - length) is 230 s before the real start,
        # but both sources know the same end time
        self.write_csv([])
        end = T0 + 10_000
        self.add_live(item(end, "Fourth Band", "Eight Minutes", dur_ms=480_000))
        spotify.import_records([record(end, "Fourth Band", "Eight Minutes", 250_000, "fwdbtn")])
        self.assertEqual(self.build()["scrobbles"], 1)
        self.assertEqual(self.lib_rows()[0][4], "spotify:import")

    def test_live_and_import_with_the_half_rule_count_once_each(self):
        # a 7-minute track played in full, then again and skipped after 215 s (over half): two plays, not three
        self.write_csv([])
        end = T0 + 20_000
        self.add_live(item(end - 5000, "Yes", "Roundabout", dur_ms=420_000))
        self.add_live(item(end, "Yes", "Roundabout", dur_ms=420_000))
        r = spotify.import_records([record(end, "Yes", "Roundabout", 215_000, "fwdbtn"),
                                    record(end - 5000, "Yes", "Roundabout", 420_000, "trackdone")])
        self.assertEqual(r["added"], 2)
        self.assertEqual(self.build()["scrobbles"], 2)

    def test_csv_row_wins_over_a_live_play_skipped_late(self):
        # Last.fm stamps the real start; the live play only knows it started between end - length and end - 30 s
        start = T0 + 30_000
        self.write_csv([(start, "Fourth Band", "", "Eight Minutes")])
        self.add_live(item(start + 250, "Fourth Band", "Eight Minutes", dur_ms=480_000))
        self.assertEqual(self.build()["scrobbles"], 1)
        self.assertEqual(self.lib_rows()[0][4], None)

    def test_long_track_played_twice_in_full_keeps_both(self):
        start = T0 + 40_000
        self.write_csv([(start, "Fourth Band", "", "Eight Minutes"), (start + 480, "Fourth Band", "", "Eight Minutes")])
        self.add_live(item(start + 480, "Fourth Band", "Eight Minutes", dur_ms=480_000),
                      item(start + 960, "Fourth Band", "Eight Minutes", dur_ms=480_000),
                      item(start + 1440, "Fourth Band", "Eight Minutes", dur_ms=480_000))  # a third play only Spotify saw
        self.assertEqual(self.build()["scrobbles"], 3)

    def test_csv_window_is_three_minutes_inclusive(self):
        self.write_csv([(T0, "Third Band", "", "Tune Three"), (T0 + 5000 - 181, "Third Band", "", "Tune Three")])
        spotify.import_records([record(T0 + 180 + 240, "Third Band", "Tune Three", 240_000),   # starts 180 s later: same
                                record(T0 + 5000 + 240, "Third Band", "Tune Three", 240_000)])  # 181 s: another play
        self.assertEqual(self.build()["scrobbles"], 3)

    def test_edits_apply_to_spotify_scrobbles(self):
        self.write_csv([(T0, "Main Band", "First Album", "Opening Song")])
        self.add_live(item(T0 + 5000, "MainBand", "Quiet Song", album="", dur_ms=160_000))  # Spotify-only artist spelling
        r = self.build([{"id": 1, "type": "merge_artist", "payload": {"from": "mainband", "into": "main band"}}])
        self.assertEqual(r["op_status"][1], "applied")
        self.assertEqual(self.q("SELECT COUNT(*) FROM artists")[0][0], 1)
        rows = self.lib_rows()
        self.assertEqual([(x[1], x[2], x[4]) for x in rows], [("Main Band", "Opening Song", None),
                                                              ("Main Band", "Quiet Song", "spotify:live")])
        ops = [{"id": 1, "type": "merge_artist", "payload": {"from": "mainband", "into": "main band"}},
               {"id": 2, "type": "set_album", "payload": {"scope": "missing", "items": [
                   {"a": "main band", "t": "quiet song", "al": "first album"}]}},
               {"id": 3, "type": "rename", "payload": {"kind": "track", "a": "main band", "k": "quiet song", "name": "Quiet Song!"}}]
        r = self.build(ops)
        self.assertEqual(list(r["op_status"].values()), ["applied"] * 3)
        self.assertEqual(self.lib_rows()[1][2:], ("Quiet Song!", "First Album", "spotify:live"))
        r = self.build(ops + [{"id": 4, "type": "hide", "payload": {"a": "main band", "t": "quiet song", "ts": T0 + 5000 - 160}}])
        self.assertEqual((r["op_status"][4], r["scrobbles"]), ("applied", 1))

    def test_ids_stay_stable_when_spotify_plays_arrive(self):
        self.build()
        before = dict(self.q("SELECT key, id FROM artists"))
        self.add_live(item(T0 + 9000, "New Artist", "New Song"))
        self.build()
        after = dict(self.q("SELECT key, id FROM artists"))
        self.assertEqual({k: after[k] for k in before}, before)
        self.assertEqual(self.q("SELECT meta.v FROM meta WHERE k = 'spotify'")[0][0], "1")


# ---------------------------------------------------------------- HTTP routes
class TestRoutes(Base):
    CSV_ROWS = [(T0, "Main Band", "First Album", "Opening Song")]

    def setUp(self):
        super().setUp()
        import mb
        import server
        self.server, self.mb, self.saved_mb = server, mb, mb.MB_DB
        mb.MB_DB = db.MB_DB
        mb.init_db()
        db.build(self.csv, db.DB_PATH, [])
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.saved_port = server.PORT
        server.PORT = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{server.PORT}"
        spotify._rebuild = edits.rebuild

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.server.PORT = self.saved_port
        self.mb.MB_DB = self.saved_mb
        super().tearDown()

    def req(self, method, path, body=None, token=None, host=None, raw=None):
        h = {"Content-Type": "application/json"}
        if token:
            h["X-Admin-Token"] = token
        if host:
            h["Host"] = host
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        try:
            with urllib.request.build_opener(NoRedirect).open(r, timeout=30) as x:
                return x.status, json.loads(x.read() or b"null")
        except urllib.error.HTTPError as e:
            with e:
                b = e.read()
            return e.code, (json.loads(b) if b else dict(e.headers))

    def test_writes_need_the_admin_token(self):
        for p in ("connect", "disconnect", "poll", "import"):
            s, r = self.req("POST", f"/api/admin/spotify/{p}", body=[])
            self.assertEqual(s, 403, p)
        s, _ = self.req("GET", "/api/admin/spotify", host="evil.example")
        self.assertEqual(s, 403)

    def test_connect_callback_import_through_http(self):
        tok = self.req("GET", "/api/admin/token")[1]["token"]
        s, st = self.req("GET", "/api/admin/spotify")
        self.assertEqual((s, st["configured"], st["connected"]), (200, True, False))
        s, r = self.req("POST", "/api/admin/spotify/connect", body={}, token=tok)
        p = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(r["url"]).query))
        self.fake.codes["c"] = p["code_challenge"]
        s, h = self.req("GET", f"/api/admin/spotify/callback?code=c&state={p['state']}")
        self.assertEqual((s, h.get("Location")), (302, "/#/settings"))
        self.assertTrue(self.req("GET", "/api/admin/spotify")[1]["connected"])
        self.fake.recent = [item(T0 + 9000, "Third Band", "Tune One")]
        s, r = self.req("POST", "/api/admin/spotify/poll", body={}, token=tok)
        self.assertEqual((s, r["added"]), (200, 1))
        s, r = self.req("POST", "/api/admin/spotify/import", token=tok,
                        raw=json.dumps([record(T0 + 20000, "Third Band", "Tune Two", 240_000)]).encode())
        self.assertEqual((s, r["added"], r["in_library"]), (200, 1, 2))
        items = self.req("GET", "/api/scrobbles?limit=5")[1]["items"]
        self.assertEqual([i["source"] for i in items], ["spotify:import", "spotify:live", None])
        self.assertEqual(self.req("GET", "/api/summary")[1]["spotify"], 2)
        s, r = self.req("POST", "/api/admin/spotify/import", token=tok, raw=b'{"x": 1}')
        self.assertEqual(s, 400)
        self.req("POST", "/api/admin/spotify/disconnect", body={}, token=tok)
        self.assertFalse(self.req("GET", "/api/admin/spotify")[1]["connected"])
        self.fake.forced = [(429, {"Retry-After": "3"}, b"")]


class TestEmptyLibrary(TestRoutes):
    """A Spotify-only user starts with an empty CSV: every page must still load."""
    CSV_ROWS = []

    def test_read_api_answers_on_an_empty_library(self):
        for p in ("/api/summary", "/api/period?from=0&to=9999999999", "/api/top?kind=artist", "/api/scrobbles",
                  "/api/timeline", "/api/heatmap", "/api/dist", "/api/years", "/api/genres"):
            s, r = self.req("GET", p)
            self.assertEqual(s, 200, p)
        r = self.req("GET", "/api/summary")[1]
        self.assertEqual((r["total"], r["best_day"]), (0, {"date": None, "count": 0}))

    test_writes_need_the_admin_token = None
    test_connect_callback_import_through_http = None


if __name__ == "__main__":
    unittest.main()
