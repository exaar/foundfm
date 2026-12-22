"""FoundFM: Spotify as a second scrobble source.

Two ways in, both stored as raw plays in data/spotify.db (db.build merges them with the CSV):
  - live: a background thread asks Spotify for the recently played tracks every few minutes
    (GET /me/player/recently-played with the `after` cursor; Spotify keeps only the last 50 plays);
  - import: Spotify's "Extended streaming history" files (Streaming_History_Audio_*.json).

Authorisation is OAuth Authorization Code with PKCE against the user's own Spotify app, so no client secret is
stored. Tokens live in data/spotify.token.json (private to the user where the OS allows it).

    python app/spotify.py import <file-or-folder> [...]   import history files, then rebuild the library
    python app/spotify.py status
"""
import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402
import db as dbmod  # noqa: E402
import spotify_guard  # noqa: E402

ACCOUNTS = "https://accounts.spotify.com"
API = "https://api.spotify.com/v1"
# scrobbling needs only the first; the playlist builder (app/playlists.py) needs the rest. A token from before the
# playlist builder keeps scrobbling; the Playlists page asks to reconnect (missing_scopes).
PLAYLIST_SCOPES = ("playlist-read-private", "playlist-modify-private", "playlist-modify-public", "user-library-read")
SCOPE = " ".join(("user-read-recently-played",) + PLAYLIST_SCOPES)
CLIENT_ID = config.CFG["spotify_client_id"]
POLL_SECONDS = int(config.CFG["spotify_poll_minutes"] * 60)
PAGE = 50              # the most recently-played returns per request
MAX_PAGES = 5          # per poll; at 10 minutes between polls one page is plenty
MAX_IMPORT = 64 * 1024 * 1024
UA = "FoundFM/0.1 (local personal scrobbler)"

MIN_MS = 30_000        # Last.fm ignores anything shorter
LONG_MS = 240_000      # ... and counts anything from 4 minutes on

STATE = {"running": False, "next_poll": None}
_pending = {}          # OAuth state -> (code_verifier, created)
_lock = threading.Lock()
_poll_lock = threading.Lock()
_wake = threading.Event()
_thread = [None]
_stopping = [False]
_fails = [0]
_dirty = [False]       # plays stored but the library not rebuilt yet

SCHEMA = """
CREATE TABLE IF NOT EXISTS plays (id INTEGER PRIMARY KEY, source TEXT NOT NULL, ended_ms INTEGER NOT NULL,
    ts INTEGER NOT NULL, artist TEXT NOT NULL, album TEXT, track TEXT NOT NULL, track_key TEXT NOT NULL,
    track_uri TEXT, album_uri TEXT, artist_uri TEXT, ms_played INTEGER, duration_ms INTEGER, reason_end TEXT,
    counted INTEGER NOT NULL, why TEXT NOT NULL, added_at INTEGER NOT NULL, UNIQUE (source, ended_ms, track_key));
CREATE TABLE IF NOT EXISTS lengths (track_uri TEXT PRIMARY KEY, duration_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT);
"""


class SpotifyError(Exception):
    """Something the UI shows as is (never contains a token)."""


class RateLimited(SpotifyError):
    def __init__(self, retry_after):
        super().__init__(f"Spotify asked to slow down (HTTP 429), waiting {retry_after}s")
        self.retry_after = retry_after


class NetworkError(SpotifyError):
    """Spotify could not be reached (no network, timeout, connection reset)."""


def off():
    """FOUNDFM_NO_SPOTIFY=1: never talk to Spotify (throwaway and test instances). Importing files still works."""
    return bool(os.environ.get("FOUNDFM_NO_SPOTIFY"))


def redirect_uri():
    # Spotify accepts loopback redirect URIs only as an IP literal, not "localhost"
    return f"http://127.0.0.1:{config.CFG['port']}/api/admin/spotify/callback"


# ---------------------------------------------------------------- storage
def _db():
    dbmod.DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(dbmod.SPOTIFY_DB, timeout=15)
    c.executescript(SCHEMA)
    return c


def _get_state(c, k, default=None):
    r = c.execute("SELECT v FROM state WHERE k = ?", (k,)).fetchone()
    return r[0] if r else default


def _set_state(**kv):
    c = _db()
    c.executemany("INSERT OR REPLACE INTO state VALUES (?,?)", [(k, None if v is None else str(v)) for k, v in kv.items()])
    c.commit()
    c.close()


def _token_path():
    return dbmod.DATA / "spotify.token.json"


def _load_token():
    p = _token_path()
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _save_token(tok):
    """Write the token file readable by the owner only (on Windows the user profile ACLs apply)."""
    p = _token_path()
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(tok, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def connected():
    return _token_path().exists()


def missing_scopes():
    """Playlist scopes the stored token was not granted (a login from before the playlist builder) -> list."""
    tok = _load_token()
    if not tok:
        return list(PLAYLIST_SCOPES)
    have = set((tok.get("scope") or "").split())
    return [s for s in PLAYLIST_SCOPES if s not in have]


# ---------------------------------------------------------------- HTTP (the only door to Spotify)
def _http(method, url, data=None, headers=None):
    """-> (status, headers, body bytes). HTTP errors are returned, not raised; network errors raise."""
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def _json(body):
    try:
        return json.loads(body or b"{}")
    except ValueError:
        return {}


def _retry_after(headers):
    try:
        return max(int(headers.get("Retry-After") or 60), 1)
    except (TypeError, ValueError):
        return 60


# ---------------------------------------------------------------- OAuth: Authorization Code with PKCE
def connect_url():
    """Start the OAuth flow: -> the Spotify authorize URL to open in the browser."""
    if off():
        raise SpotifyError("Spotify is switched off on this instance (FOUNDFM_NO_SPOTIFY)")
    if not CLIENT_ID:
        raise SpotifyError("set spotify_client_id in data/config.json first (see README)")
    verifier = secrets.token_urlsafe(64)  # 86 characters from the allowed set
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    with _lock:
        now = time.time()
        for k in [k for k, v in _pending.items() if now - v[1] > 600]:
            del _pending[k]
        _pending[state] = (verifier, now)
    return f"{ACCOUNTS}/authorize?" + urllib.parse.urlencode({
        "client_id": CLIENT_ID, "response_type": "code", "redirect_uri": redirect_uri(), "scope": SCOPE,
        "state": state, "code_challenge_method": "S256", "code_challenge": challenge})


def _token_request(form):
    s, h, body = _http("POST", f"{ACCOUNTS}/api/token", urllib.parse.urlencode(form).encode(),
                       {"Content-Type": "application/x-www-form-urlencoded"})
    d = _json(body)
    if s != 200 or "access_token" not in d:
        raise SpotifyError(f"Spotify token request failed: HTTP {s} {d.get('error', '')} {d.get('error_description', '')}".strip())
    return d


def _store(d, old=None):
    tok = {"access_token": d["access_token"], "token_type": d.get("token_type", "Bearer"),
           "refresh_token": d.get("refresh_token") or (old or {}).get("refresh_token"),
           # a refresh may leave `scope` out: the grant is still the old one, never assume the new scopes
           "scope": d.get("scope") or (old or {}).get("scope") or ("" if old else SCOPE), "expires_at": int(time.time()) + int(d.get("expires_in", 3600))}
    _save_token(tok)
    return tok


def callback(params):
    """The redirect back from Spotify -> True when connected. A failure is recorded as `last_error`."""
    try:
        return _callback(params)
    except Exception as e:
        _set_state(last_error=str(e) if isinstance(e, SpotifyError) else f"{type(e).__name__}: {e}")
        return False


def _callback(params):
    """Check `state` (single use, 10 minutes), exchange the code together with the PKCE verifier for tokens."""
    with _lock:
        pending = _pending.pop(params.get("state") or "", None)
    if params.get("error"):
        raise SpotifyError(f"Spotify did not authorise FoundFM: {params['error']}")
    if not pending or time.time() - pending[1] > 600:
        raise SpotifyError("unknown or expired login attempt, press Connect again")
    if not params.get("code"):
        raise SpotifyError("Spotify sent no authorisation code")
    d = _token_request({"grant_type": "authorization_code", "code": params["code"], "redirect_uri": redirect_uri(),
                        "client_id": CLIENT_ID, "code_verifier": pending[0]})
    _store(d)
    _set_state(last_error=None, connected_at=int(time.time()))
    _wake.set()  # poll soon
    return True


def refresh():
    tok = _load_token()
    if not tok or not tok.get("refresh_token"):
        raise SpotifyError("not connected to Spotify")
    try:
        d = _token_request({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": CLIENT_ID})
    except SpotifyError as e:
        if "invalid_grant" in str(e):  # revoked or replaced: the user has to connect again
            disconnect()
        raise
    return _store(d, tok)


def disconnect():
    p = _token_path()
    if p.exists():
        p.unlink()
    return True


def _access_token():
    tok = _load_token()
    if not tok:
        raise SpotifyError("not connected to Spotify")
    if tok.get("expires_at", 0) - 60 < time.time():
        tok = refresh()
    return tok["access_token"]


def api_get(path, params=None):
    """GET from the Web API (the scrobble poller); refreshes the token once on 401, raises RateLimited on 429.
    Goes through the guard without a budget: it is refused only while its own family is blocked, so a search or
    playlist block never stops scrobbling."""
    url = f"{API}{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    fam = spotify_guard.family(url)
    for attempt in (1, 2):
        _gate(fam, budget=False)
        s, h, body = _http("GET", url, headers={"Authorization": f"Bearer {_access_token()}",
                                                "Accept": "application/json"})
        if s == 401 and attempt == 1:
            refresh()
            continue
        if s == 429:
            ra = _retry_after(h)
            if ra > spotify_guard.LONG_BLOCK or _reason(body) == "QUOTA_EXCEEDED":
                guard().on_429(fam, ra, _reason(body))   # a day-long block: remembered across restarts
            raise RateLimited(ra)
        if s != 200:
            raise SpotifyError(f"Spotify API {path}: HTTP {s} {(_json(body).get('error') or {}).get('message', '')}".strip())
        return _json(body)


# the playlist builder's door: paced, retries a short 429 / a 5xx on reads, and after a long 429 refuses every
# call to that endpoint family until Spotify's deadline. The block, the pacing window and the daily budget live in
# data/spotify_guard.db, so they hold across restarts and for every process using this data folder (server, CLI
# builds, a second instance on a copy is NOT covered: give it FOUNDFM_NO_SPOTIFY=1).
CALL_GAP = 0.25        # seconds between request starts
SHORT_WAIT = 10        # a Retry-After up to this is waited out; a longer one stops the build
PER_WINDOW = 20        # requests in any WINDOW seconds, all processes together (Spotify counts a rolling 30 s)
WINDOW = 30
# requests per 24 h, all processes; the scrobble poller is not counted. Spotify's Development Mode quota is per
# developer account and shared with other apps of the same account (2026-12-21: ~1,500 requests in one day from
# two apps ended in a ~24 h block on search and playlists).
DAILY_TOTAL = 400
DAILY_FAMILY = {"search": 200}
GUARD_FILE = "spotify_guard.db"
_call_last = [0.0]
_blocked_until = [0.0]
_sleep = time.sleep


class BudgetExhausted(RateLimited):
    """The daily request budget of this data folder is used up; nothing was sent."""

    def __init__(self, msg, free_at):
        SpotifyError.__init__(self, msg)
        self.retry_after = max(int(free_at - time.time()) + 1, 1)


class SearchCapReached(RateLimited):
    """A build sent its maximum of search requests (playlists.MAX_SEARCHES); the rest comes from the cache."""

    def __init__(self, cap):
        SpotifyError.__init__(self, f"this build reached its limit of {cap} Spotify searches, the rest comes from "
                                    "the cache (build again later for more)")
        self.retry_after = 0


def guard():
    return spotify_guard.Guard(dbmod.DATA / GUARD_FILE, window=WINDOW, per_window=PER_WINDOW, min_gap=0,
                               daily_total=DAILY_TOTAL, daily_family=DAILY_FAMILY, max_wait=SHORT_WAIT,
                               sleep=lambda s: _sleep(s), label=f"foundfm:{os.getpid()}")


def _gate(fam, budget=True):
    """Ask the guard for a slot (sleeps for pacing); a blocked or over-budget family raises without a request."""
    try:
        guard().acquire(fam, budget=budget)
    except spotify_guard.Blocked as e:
        raise RateLimited(max(int(e.until - time.time()) + 1, 1)) from None
    except spotify_guard.BudgetExhausted as e:
        raise BudgetExhausted(f"Spotify daily budget of this FoundFM reached, no request sent: {e}", e.until) from None


def _reason(body):
    err = _json(body).get("error")
    return err.get("reason") if isinstance(err, dict) else _json(body).get("reason")


def guard_status():
    """Requests in the last 30 s / 24 h, budgets and blocked endpoint families (for the UI and `status`)."""
    try:
        return guard().usage()
    except sqlite3.Error as e:
        return {"error": str(e)}


def api_call(method, path, params=None, body=None):
    """One Web API call -> parsed JSON ({} for an empty answer). `path` is "/me/..." or a full `next` URL."""
    if off():
        raise SpotifyError("Spotify is switched off on this instance (FOUNDFM_NO_SPOTIFY)")
    url = path if path.startswith(API) else f"{API}{path}"
    url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params) if params else ""
    name = urllib.parse.urlparse(url).path.replace("/v1", "", 1)
    fam = spotify_guard.family(url)
    data = json.dumps(body).encode() if body is not None else None
    delay, refreshed = 2, False
    for attempt in range(4):
        wait = _blocked_until[0] - time.time()
        if wait > 0:
            raise RateLimited(int(wait) + 1)
        gap = _call_last[0] + CALL_GAP - time.monotonic()
        if gap > 0:
            _sleep(gap)
        _gate(fam)     # shared window, daily budget, persisted blocks (raises before sending)
        _call_last[0] = time.monotonic()
        try:
            h = {"Authorization": f"Bearer {_access_token()}", "Accept": "application/json"}
            if data is not None:
                h["Content-Type"] = "application/json"
            s, hd, raw = _http(method, url, data, h)
            if s == 401 and not refreshed:
                refresh()
                refreshed = True
                continue
        except OSError as e:   # no network / timeout; a POST is never repeated (it may have arrived)
            if method != "GET" or attempt == 3:
                raise NetworkError(f"Spotify API {method} {name}: no connection ({type(e).__name__})") from None
            _sleep(delay)
            delay *= 2
            continue
        if s == 429:
            ra = _retry_after(hd)
            if ra > SHORT_WAIT or attempt == 3 or _reason(raw) == "QUOTA_EXCEEDED":
                # a long block: stored for every process and restart, only for this endpoint family (search and
                # playlists are blocked separately; the scrobble poller goes on)
                guard().on_429(fam, ra, _reason(raw))
                raise RateLimited(ra)
            _sleep(ra)
            continue
        if s >= 500 and method == "GET" and attempt < 3:  # never repeat a POST: it could create a second playlist
            _sleep(delay)
            delay *= 2
            continue
        if s not in (200, 201):
            msg = (_json(raw).get("error") or {}) if isinstance(_json(raw).get("error"), dict) else {}
            raise SpotifyError(f"Spotify API {method} {name}: HTTP {s} {msg.get('message', '')}".strip())
        return _json(raw)
    raise SpotifyError(f"Spotify API {method} {name}: no answer after retries")


# ---------------------------------------------------------------- plays
_TS = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d)(?::(\d\d))?(?:\.(\d+))?\s*(Z|[+-]\d\d:?\d\d)?$")


def parse_ms(s):
    """ISO time as Spotify writes it ('2024-05-01T12:34:56Z', '...56.789Z') -> Unix milliseconds (UTC).
    (datetime.fromisoformat only accepts 'Z' from Python 3.11 on.)"""
    m = _TS.match((s or "").strip())
    if not m:
        raise ValueError(f"bad time {s!r}")
    dt = datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]), int(m[6] or 0), tzinfo=timezone.utc)
    if m[8] and m[8] != "Z":
        sign = -1 if m[8][0] == "-" else 1
        hh, mm = int(m[8][1:3]), int(m[8][-2:])
        dt -= sign * timedelta(hours=hh, minutes=mm)
    return int(dt.timestamp()) * 1000 + int((m[7] or "0")[:3].ljust(3, "0"))


def _clean(s):
    return " ".join((s or "").split())


def _insert(c, source, ended_ms, played_ms, artist, album, track, uri, album_uri, artist_uri, ms_played,
            duration_ms, reason_end, counted, why):
    """-> 1 if the play is new. The scrobble time is the START of playback (like Last.fm): end - time played."""
    key = uri or (dbmod.norm(artist) + dbmod.SEP + dbmod.norm(track))
    ts = (ended_ms - (played_ms or 0)) // 1000
    return c.execute("INSERT OR IGNORE INTO plays(source, ended_ms, ts, artist, album, track, track_key, track_uri, "
                     "album_uri, artist_uri, ms_played, duration_ms, reason_end, counted, why, added_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (source, ended_ms, ts, artist, album or None, track, key, uri, album_uri, artist_uri, ms_played,
                      duration_ms, reason_end, 1 if counted else 0, why, int(time.time()))).rowcount


def store_live(items):
    """recently-played items -> number of new plays. Spotify lists a track once it played for about 30 s; every
    such play counts. Its `played_at` is when the play ended (not documented; observed and used by other
    scrobblers), and the API does not say how long it played, so the start is taken as played_at - track length."""
    c = _db()
    added = 0
    for it in items or []:
        t = it.get("track") or {}
        artists = t.get("artists") or []
        artist, track = _clean(artists[0].get("name") if artists else ""), _clean(t.get("name"))
        if t.get("type", "track") != "track" or not artist or not track or not it.get("played_at"):
            continue  # podcast episodes, broken items
        ended = parse_ms(it["played_at"])
        dur = t.get("duration_ms")
        album = t.get("album") or {}
        added += _insert(c, "live", ended, dur, artist, _clean(album.get("name")), track, t.get("uri"),
                         album.get("uri"), artists[0].get("uri"), None, dur, None, True, "live")
        if t.get("uri") and dur:
            c.execute("INSERT OR REPLACE INTO lengths VALUES (?,?)", (t["uri"], dur))
    c.commit()
    c.close()
    return added


def poll_once():
    """One poll: everything played after the stored cursor. Safe to repeat: a play already stored is ignored."""
    with _poll_lock:
        c = _db()
        cursor = _get_state(c, "cursor")
        c.close()
        cursor = int(cursor) if cursor else None
        added = 0
        for _ in range(MAX_PAGES):
            params = {"limit": PAGE}
            if cursor:
                params["after"] = cursor
            d = api_get("/me/player/recently-played", params)
            items = d.get("items") or []
            added += store_live(items)
            newest = max((parse_ms(i["played_at"]) for i in items if i.get("played_at")), default=0)
            after = (d.get("cursors") or {}).get("after")
            nxt = max(int(after) if after else 0, newest, cursor or 0) or None
            moved = nxt != cursor
            cursor = nxt
            _set_state(cursor=cursor)
            if len(items) < PAGE or not moved:
                break
        _set_state(last_poll=int(time.time()), last_added=added, last_error=None)
        return added


# ---------------------------------------------------------------- import (Extended streaming history)
def counts(ms_played, reason_end, length_ms):
    """The Last.fm rule for one history record -> (counted, why). Always at least 30 s; then 4 minutes, or played
    to the end, or at least half of a known track length. Spotify's files carry no track length, so it comes from
    a live poll of the same track or from MusicBrainz; without it a short partial play does not count."""
    if ms_played < MIN_MS:
        return False, "short"
    if ms_played >= LONG_MS:
        return True, "4min"
    if reason_end == "trackdone":
        return True, "trackdone"
    if length_ms and ms_played * 2 >= length_ms:
        return True, "half"
    return False, "partial"


def _known_lengths(c):
    """Track lengths we already know: by Spotify URI (live polls) and by artist + track key (MusicBrainz)."""
    by_uri = dict(c.execute("SELECT track_uri, duration_ms FROM lengths"))
    by_key = {}
    if dbmod.DB_PATH.exists() and dbmod.MB_DB.exists():
        try:
            m = dbmod.connect()
            by_key = {(a, t): ms for a, t, ms in m.execute(
                "SELECT a.key, t.key, l.length_ms FROM tracks t JOIN artists a ON a.id = t.artist_id "
                "JOIN mb.track_len l ON l.track_id = t.id WHERE l.status = 'ok' AND l.length_ms > 0")}
            m.close()
        except sqlite3.Error:
            pass
    return by_uri, by_key


def import_records(records):
    """Extended streaming history records -> counts. Idempotent: a record already stored is not added again;
    one that did not count before is counted now if a track length has become known since."""
    if not isinstance(records, list):
        raise SpotifyError("not a Spotify streaming history file (expected a JSON list)")
    res = {"records": len(records), "added": 0, "already": 0, "recounted": 0, "not_counted": 0, "short": 0,
           "not_music": 0, "unreadable": 0}
    c = _db()
    by_uri, by_key = _known_lengths(c)
    for r in records:
        if not isinstance(r, dict) or "ts" not in r or "ms_played" not in r:
            res["unreadable"] += 1
            continue
        artist, track = _clean(r.get("master_metadata_album_artist_name")), _clean(r.get("master_metadata_track_name"))
        if not artist or not track:
            res["not_music"] += 1  # podcast episodes, audiobooks, video
            continue
        try:
            ended, ms = parse_ms(r["ts"]), int(r["ms_played"] or 0)
        except (TypeError, ValueError):
            res["unreadable"] += 1
            continue
        uri = r.get("spotify_track_uri")
        length = by_uri.get(uri) or by_key.get((dbmod.norm(artist), dbmod.norm(track)))
        ok, why = counts(ms, r.get("reason_end"), length)
        if why == "short":
            res["short"] += 1
            continue
        if _insert(c, "import", ended, ms, artist, _clean(r.get("master_metadata_album_album_name")), track, uri,
                   None, None, ms, length, r.get("reason_end"), ok, why):
            res["added" if ok else "not_counted"] += 1
            continue
        res["already"] += 1
        if ok:
            key = uri or (dbmod.norm(artist) + dbmod.SEP + dbmod.norm(track))
            res["recounted"] += c.execute("UPDATE plays SET counted = 1, why = ?, duration_ms = ? WHERE source = 'import' "
                                          "AND ended_ms = ? AND track_key = ? AND counted = 0",
                                          (why, length, ended, key)).rowcount
    c.commit()
    c.close()
    if res["unreadable"] == res["records"] and res["records"]:
        raise SpotifyError("no readable records: FoundFM needs the *Extended* streaming history (files named "
                           "Streaming_History_Audio_*.json)")
    return res


def history_files(paths):
    out = []
    for p in map(Path, paths):
        if p.is_dir():
            out += sorted(p.rglob("Streaming_History_Audio_*.json"))
        elif p.is_file():
            out.append(p)
        else:
            raise SpotifyError(f"not found: {p}")
    return out


def import_paths(paths):
    total = {}
    for f in history_files(paths):
        r = import_records(json.loads(f.read_text(encoding="utf-8")))
        print(f"{f.name}: {r}", flush=True)
        for k, v in r.items():
            total[k] = total.get(k, 0) + v
    return total


# ---------------------------------------------------------------- the poller thread
def _rebuild():
    import edits  # edits imports db; imported late so `python app/spotify.py` stays light
    return edits.rebuild()


def tick():
    """One round of the poller -> seconds until the next one."""
    if off() or not CLIENT_ID or not connected():
        return POLL_SECONDS
    try:
        if poll_once() or _dirty[0]:
            _dirty[0] = True
            _rebuild()
            _dirty[0] = False
        _fails[0] = 0
        return POLL_SECONDS
    except RateLimited as e:
        _set_state(last_error=str(e))
        return e.retry_after
    except Exception as e:  # network down, Spotify error: back off, keep the thread alive
        _fails[0] += 1
        _set_state(last_error=f"{type(e).__name__}: {e}")
        return min(60 * 2 ** _fails[0], max(POLL_SECONDS, 3600))


def _loop():
    STATE["running"] = True
    delay = 5
    while True:
        STATE["next_poll"] = int(time.time() + delay)
        _wake.wait(delay)
        _wake.clear()
        if _stopping[0]:
            break
        delay = tick()
    STATE.update(running=False, next_poll=None)


def start():
    if off() or not CLIENT_ID or (_thread[0] and _thread[0].is_alive()):
        return False
    _stopping[0] = False
    _thread[0] = threading.Thread(target=_loop, daemon=True, name="spotify")
    _thread[0].start()
    return True


def stop(timeout=10):
    _stopping[0] = True
    _wake.set()
    if _thread[0]:
        _thread[0].join(timeout)
    return not (_thread[0] and _thread[0].is_alive())


def status():
    c = _db()
    by = {(s, n): k for s, n, k in c.execute("SELECT source, counted, COUNT(*) FROM plays GROUP BY source, counted")}
    st = dict(c.execute("SELECT k, v FROM state"))
    c.close()
    in_lib = 0
    if dbmod.DB_PATH.exists():
        m = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
        r = m.execute("SELECT v FROM meta WHERE k = 'spotify'").fetchone()
        m.close()
        in_lib = int(r[0]) if r else 0
    num = lambda k: int(st[k]) if st.get(k) else None  # noqa: E731
    return {"enabled": not off(), "configured": bool(CLIENT_ID), "connected": connected(),
            "redirect_uri": redirect_uri(), "poll_minutes": POLL_SECONDS / 60, "running": STATE["running"],
            "scopes_missing": missing_scopes() if connected() else [],
            "next_poll": STATE["next_poll"], "last_poll": num("last_poll"), "last_added": num("last_added"),
            "last_error": st.get("last_error"),
            "plays": {"live": by.get(("live", 1), 0), "import": by.get(("import", 1), 0),
                      "import_not_counted": by.get(("import", 0), 0)},
            "in_library": in_lib}


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "import":
        print("imported:", import_paths(sys.argv[2:]), flush=True)
        st = _rebuild()
        st.pop("op_status")
        print("library rebuilt:", st)
    elif len(sys.argv) == 2 and sys.argv[1] == "status":
        print(json.dumps(status(), indent=1))
    else:
        print(__doc__.split("\n\n")[-1])
        sys.exit(2)


def page(c, kind, lid):
    """The Spotify page of a library artist / album / track, from the plays Spotify reported, or None."""
    db = dbmod.SPOTIFY_DB
    ts = [r[0] for r in c.execute(f"SELECT s.ts FROM scrobbles s JOIN sources x ON x.scrobble_id = s.id "
                                  f"WHERE s.{kind}_id = ? ORDER BY s.ts DESC LIMIT 50", (lid,))]
    if not ts or not db.exists():
        return None
    p = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        r = p.execute(f"SELECT {kind}_uri FROM plays WHERE ts IN ({','.join('?' * len(ts))}) AND {kind}_uri LIKE 'spotify:%' "
                      f"GROUP BY 1 ORDER BY COUNT(*) DESC", ts).fetchone()
    finally:
        p.close()
    return "https://open.spotify.com/" + "/".join(r[0].split(":")[1:3]) if r else None
