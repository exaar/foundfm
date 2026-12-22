"""FoundFM: playlists built from the library, previewed here, saved to Spotify.

A builder is a named set of rules. Three ship as templates: "New artists" (artists you never played, similar to the
ones you play most), "Discovery" (the same, but small artists with at most 50,000 Deezer fans, two similarity steps
away, none from the last "New artists" preview) and "Nostalgia" (songs played 10+ times, not for 3 years). They are
ordinary builders whose rules can be edited (and reset). Build -> a preview: the tracks, why each was picked, and which of them Spotify
has. Save -> the builder's own Spotify playlist: created on the first save, its tracks replaced on every later one.

Two modes:
  - history: tracks from the library, by plays in a period, time since the last play, MusicBrainz genres, artists;
  - discover: artists with ZERO scrobbles that are similar to the ones you play most. Similar artists come from
    ListenBrainz (by MusicBrainz id) and Deezer "related artists", genres from MusicBrainz tags (via ListenBrainz) or
    Deezer, the tracks from the artist's Deezer top tracks. When Spotify is connected, artists in your Spotify
    library (saved tracks, your own playlists) count as known too.

FoundFM only ever writes to playlists it created itself: their ids are stored when it creates them, and Save refuses
any other id. It never deletes a playlist and never touches Liked Songs.

Everything lives in data/playlists.db (builders, owned playlist ids, the last preview, artists shown, an HTTP cache).
Network: kept connections; Deezer a few requests at a time, >= 0.25 s apart (shared with app/deezer.py), ListenBrainz
one at a time with a 1 s break, answers cached for weeks, 429 / 5xx back off.
FOUNDFM_NO_DISCOVERY=1 switches the discovery sources off (test instances); history builders still work.

    python app/playlists.py list
    python app/playlists.py build <name> [--save]     e.g. from a weekly scheduled task
"""
import collections
import contextlib
import difflib
import functools
import http.client
import json
import math
import os
import random
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from multiprocessing.pool import ThreadPool   # daemon threads: a running build never holds up the server's exit
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db as dbmod  # noqa: E402
import deezer  # noqa: E402
import spotify  # noqa: E402

PL_DB = dbmod.DATA / "playlists.db"
UA = "FoundFM/0.3 (local personal scrobbler; playlist builder)"
DEEZER = "https://api.deezer.com"
LB_API = "https://api.listenbrainz.org/1"
LB_LABS = "https://labs.api.listenbrainz.org"
LB_ALGO = "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
GAP = 1.0              # ListenBrainz ("never more than ONE call per second"): from an answer to the next request
TIMEOUTS = (10, 10, 20, 30, 30)   # seconds per try: a hung request is dropped early, a slow answer still gets 30 s
PARALLEL = 4           # discovery threads; only Deezer is asked in parallel, its limit is in deezer.turn
AHEAD = 8              # candidates looked up ahead of the one being picked
CACHE_DAYS = 30
HIT_DAYS = 365         # a found Spotify track keeps its URI; re-searching it only costs quota
MAX_SEARCHES = 150     # Spotify search requests per build (a track takes 1-3); the rest is cache/history only
MAX_REQUESTS = 1000    # per build, all discovery hosts together: a build stops asking (and says so) after this
NET_FAILS = 3          # this many failures in a row and a host (or Spotify search) is left out for the rest of a build
DAY = 86400

NOISE_GENRES = ["podcast", "comedy", "spoken word", "audiobook", "stand-up comedy", "asmr", "white noise", "sleep",
                "nature sounds", "meditation"]
DEFAULTS = {
    "mode": "history",          # history | discover
    "days": None,               # period: the last N days (counted back from the last scrobble) ...
    "from": None, "to": None,   # ... or from / to (Unix seconds). History: plays are counted here; discover: taste
    "min_plays": 1, "max_plays": None,
    "not_played_days": None,    # last play (ever) at least N days before the last scrobble
    "genres": [], "exclude_genres": [],
    "artists": [], "exclude_artists": [],
    "size": 30, "per_artist": 2, "per_genre": None,
    "sort": "plays",            # plays | recent | oldest | shuffle (discover always ranks by similarity)
    "per_seed": 3, "seeds": 45, "no_repeat_weeks": None,
    "min_fans": 500, "max_fans": None,   # Deezer fans of a new artist: a floor against empty profiles, an optional cap
    "hops": 1,                  # 2: also the similar artists of the similar artists (reaches smaller artists)
    "avoid_builders": [],       # leave out the artists of these builders' last preview
    "public": False,
}
TEMPLATES = {   # also the order of the builder list
    "new-artists": ("New artists", {
        "mode": "discover", "size": 36, "per_artist": 1, "per_seed": 3, "per_genre": 6, "no_repeat_weeks": 8,
        "seeds": 45, "exclude_genres": NOISE_GENRES}),
    "discovery": ("Discovery", {
        "mode": "discover", "size": 36, "per_artist": 1, "per_seed": 3, "per_genre": 6, "no_repeat_weeks": 8,
        "seeds": 45, "exclude_genres": NOISE_GENRES, "min_fans": 200, "max_fans": 50000, "hops": 2,
        "avoid_builders": ["new-artists"]}),
    "nostalgia": ("Nostalgia", {"min_plays": 10, "not_played_days": 1096, "size": 38, "per_artist": 2,
                                "sort": "shuffle"}),
}
SORTS = ("plays", "recent", "oldest", "shuffle")

JOB = {"running": False, "name": None, "step": None, "error": None, "started": None, "finished": None}
_job_lock = threading.Lock()
_net_lock = threading.Lock()
_last = {}             # ListenBrainz host -> monotonic time its last request ended
_sleep = time.sleep


class Bad(ValueError):
    """A wrong request; the UI shows the text as is."""


class SourceError(RuntimeError):
    """A discovery source keeps failing; the build goes on without it."""


class SourceDown(SourceError):
    """The host failed NET_FAILS URLs in a row: not asked again in this build."""


class Dropped(ConnectionError):
    """The server had closed a kept connection: worth one more try on a new one, not a network failure."""


# ---------------------------------------------------------------- storage
def _db():
    dbmod.DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(PL_DB, timeout=15)
    c.executescript("""
        CREATE TABLE IF NOT EXISTS builders (name TEXT PRIMARY KEY, title TEXT NOT NULL, rules TEXT NOT NULL,
            playlist_id TEXT, playlist_url TEXT, saved_at INTEGER, created_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS owned (playlist_id TEXT PRIMARY KEY, builder TEXT NOT NULL, created_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS previews (builder TEXT PRIMARY KEY, built_at INTEGER NOT NULL, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS shown (builder TEXT NOT NULL, artist_key TEXT NOT NULL, ts INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS ix_shown ON shown(builder, ts);
        CREATE TABLE IF NOT EXISTS http_cache (key TEXT PRIMARY KEY, fetched_at INTEGER NOT NULL, body TEXT);
        CREATE TABLE IF NOT EXISTS sp_match (q TEXT PRIMARY KEY, uri TEXT, name TEXT, artists TEXT, why TEXT,
            fetched_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS sp_library (artist_key TEXT, artist_id TEXT);
        CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT);
    """)
    now = int(time.time())
    for name, (title, rules) in TEMPLATES.items():
        c.execute("INSERT OR IGNORE INTO builders(name, title, rules, created_at) VALUES (?,?,?,?)",
                  (name, title, json.dumps(rules), now))
    c.commit()
    return c


def validate(rules):
    """Rules from the UI or the CLI -> a complete, checked rules dict (unknown keys are dropped)."""
    if not isinstance(rules, dict):
        raise Bad("rules must be an object")
    r = dict(DEFAULTS)
    for k, v in rules.items():
        if k in DEFAULTS:
            r[k] = v
    if r["mode"] not in ("history", "discover"):
        raise Bad("mode is history or discover")
    if r["sort"] not in SORTS:
        raise Bad(f"sort is one of {', '.join(SORTS)}")
    for k in ("days", "from", "to", "min_plays", "max_plays", "not_played_days", "size", "per_artist", "per_genre",
              "per_seed", "seeds", "no_repeat_weeks", "min_fans", "max_fans", "hops"):
        v = r[k]
        if v in (None, ""):
            r[k] = None
            continue
        try:
            r[k] = int(v)
        except (TypeError, ValueError):
            raise Bad(f"{k} must be a whole number") from None
        if r[k] < 0:
            raise Bad(f"{k} must not be negative")
    for k in ("genres", "exclude_genres", "artists", "exclude_artists", "avoid_builders"):
        v = r[k] or []
        if isinstance(v, str):
            v = v.split(",")
        r[k] = [s.strip() for s in v if isinstance(s, str) and s.strip()][:200]
    r["size"] = min(max(r["size"] or DEFAULTS["size"], 1), 100)   # one Spotify "replace items" call holds 100
    r["min_plays"] = r["min_plays"] or 0
    r["seeds"] = min(max(r["seeds"] or DEFAULTS["seeds"], 1), 100)
    r["hops"] = 2 if r["hops"] == 2 else 1
    r["public"] = bool(r["public"])
    return r


def _row(c, name):
    row = c.execute("SELECT name, title, rules, playlist_id, playlist_url, saved_at FROM builders WHERE name = ?",
                    (name,)).fetchone()
    if not row:
        raise Bad(f"no playlist builder called {name!r}")
    return {"name": row[0], "title": row[1], "rules": validate(json.loads(row[2])), "playlist_id": row[3],
            "playlist_url": row[4], "saved_at": row[5], "template": row[0] in TEMPLATES}


def builders():
    c = _db()
    try:
        out, order = [], list(TEMPLATES)
        names = [n for (n,) in c.execute("SELECT name FROM builders ORDER BY created_at, name")]
        for name in sorted(names, key=lambda n: order.index(n) if n in order else len(order)):
            b = _row(c, name)
            p = c.execute("SELECT built_at, data FROM previews WHERE builder = ?", (name,)).fetchone()
            b["preview"] = {"built_at": p[0], "tracks": len(json.loads(p[1])["tracks"])} if p else None
            out.append(b)
        return out
    finally:
        c.close()


def put_builder(name, title, rules):
    """Create or update a builder (its Spotify playlist, if any, stays linked)."""
    name = (name or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
        raise Bad("name: up to 40 lowercase letters, digits and dashes")
    title = " ".join((title or "").split())[:100]
    if not title:
        raise Bad("give the playlist a title")
    rules = validate(rules)
    c = _db()
    try:
        c.execute("INSERT INTO builders(name, title, rules, created_at) VALUES (?,?,?,?) ON CONFLICT(name) DO UPDATE "
                  "SET title = excluded.title, rules = excluded.rules", (name, title, json.dumps(rules), int(time.time())))
        c.commit()
        return _row(c, name)
    finally:
        c.close()


def delete_builder(name):
    """A custom builder is removed; a template goes back to its shipped rules. The Spotify playlist is left alone."""
    c = _db()
    try:
        _row(c, name)
        if name in TEMPLATES:
            c.execute("UPDATE builders SET title = ?, rules = ? WHERE name = ?",
                      (TEMPLATES[name][0], json.dumps(TEMPLATES[name][1]), name))
        else:
            c.execute("DELETE FROM builders WHERE name = ?", (name,))
            c.execute("DELETE FROM previews WHERE builder = ?", (name,))
        c.commit()
        return True
    finally:
        c.close()


def preview(name):
    c = _db()
    try:
        p = c.execute("SELECT built_at, data FROM previews WHERE builder = ?", (name,)).fetchone()
        return dict(json.loads(p[1]), built_at=p[0]) if p else None
    finally:
        c.close()


def has_cover(album_id):
    """Is this Deezer album in a preview? The image route fetches no other ids."""
    c = _db()
    try:
        return any(t.get("dz_album") == album_id for (d,) in c.execute("SELECT data FROM previews")
                   for k in ("tracks", "unmatched") for t in json.loads(d)[k])
    finally:
        c.close()


# ---------------------------------------------------------------- names
_TRANSLIT = dict(zip("абвгдеёзийклмнопрстуфхыэіїєґ", "abvgdeeziiklmnoprstufhyeiieg"))
_TRANSLIT.update({"ж": "zh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ю": "yu", "я": "ya", "ъ": "", "ь": ""})


def _basic(s):
    s = "".join(ch for ch in unicodedata.normalize("NFKD", (s or "").casefold()) if not unicodedata.combining(ch))
    s = s.replace("&", " and ").replace("’", "'")
    return " ".join(re.sub(r"[\W_]+", " ", s).split())


def artist_key(name):
    """Artist names compared across sources: case, accents, punctuation, Cyrillic vs Latin, a leading "the"."""
    s = "".join(_TRANSLIT.get(ch, ch) for ch in _basic(name))
    return re.sub(r"^the ", "", s).replace(" ", "")


_SPLIT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|vs\.?|x|and|with)\s+|\s*[&,/;+]\s*", re.I)


def artist_keys(name):
    """Keys of the whole credit and of every credited artist: "A feat. B & C" -> A feat B and C, A, B, C."""
    keys = {artist_key(name)}
    parts = [p for p in _SPLIT.split(name or "") if p and p.strip()]
    if len(parts) > 1:
        keys.update(artist_key(p) for p in parts if len(artist_key(p)) >= 3)
    keys.discard("")
    return keys


_TAGS = (r"remaster(?:ed)?|remix|live|version|edit|mono|stereo|deluxe|bonus|acoustic|demo|original mix|radio|"
         r"explicit|clean|from|mix|instrumental|single|album|anniversary|recorded")
_PAREN = re.compile(r"\s*[\(\[][^\)\]]*\b(?:" + _TAGS + r")\b[^\)\]]*[\)\]]", re.I)
_DASH = re.compile(r"\s+-\s+.*\b(?:" + _TAGS + r")\b.*$", re.I)
_FEAT = re.compile(r"\s*[\(\[]?\s*\b(?:feat\.?|ft\.?|featuring|with)(?!\w).*$", re.I)


def track_core(title):
    """A title without feat. / remaster / live / version decorations and without a leading "07 - "."""
    t = re.sub(r"^\s*\d{1,3}\s*[-–.]\s+(?=\S)", "", title or "")
    for _ in range(3):
        t2 = _DASH.sub("", _PAREN.sub("", t))
        if t2 == t:
            break
        t = t2
    return (_FEAT.sub("", t) or t).strip()


def track_key(title):
    return "".join(_TRANSLIT.get(ch, ch) for ch in _basic(track_core(title))).replace(" ", "")


BAD_VERSION = re.compile(
    r"\b(karaoke|караоке|tribute|cover|made famous|in the style of|originally performed|instrumental version|lullaby|"
    r"8[- ]?bit|piano version|ringtone|backing track|re-?recorded|sped up|slowed|nightcore|rockabye baby|"
    r"vitamin string quartet|kidz bop)\b", re.I)
VERSION_WORDS = ("live", "remix", "acoustic", "demo", "instrumental", "edit", "mix")
NOISE_NAME = re.compile(r"podcast|audiobook|white noise|rain sounds|sleep sounds|asmr|meditation|various artists|"
                        r"\[unknown\]|unknown artist", re.I)


def bad_version(*texts):
    return any(BAD_VERSION.search(t or "") for t in texts)


# ---------------------------------------------------------------- Spotify: match a track
def _sim(a, b):
    return difflib.SequenceMatcher(None, a, b).ratio()


def artist_matches(q_artist, names):
    qk = artist_key(q_artist)
    for n in names:
        nk = artist_key(n)
        if nk and (nk == qk or (len(qk) >= 6 and len(nk) >= 6 and _sim(qk, nk) >= 0.92)):
            return True
    parts = [p for p in _SPLIT.split(q_artist or "") if p and p.strip()]
    return len(parts) > 1 and artist_matches(parts[0], names)


def score(q_artist, q_track, it):
    """A Spotify search hit -> (score, how) or None. Karaoke / cover / tribute versions are rejected; a live, remix or
    compilation version loses to the original unless the query asked for it."""
    names = [a.get("name", "") for a in it.get("artists") or []]
    if not artist_matches(q_artist, names):
        return None
    title, album = it.get("name") or "", it.get("album") or {}
    if bad_version(title, album.get("name", ""), " ".join(names)) and not bad_version(q_track):
        return None
    qk, tk = track_key(q_track), track_key(title)
    if not qk or not tk:
        return None
    if qk == tk:
        sc, how = 1.0, "exact"
    else:
        s = _sim(qk, tk)
        if not (s >= 0.9 or (len(qk) >= 8 and (tk.startswith(qk) or qk.startswith(tk)) and s >= 0.75)):
            return None
        sc, how = 0.75 * s, "close"
    if {w for w in VERSION_WORDS if w in title.lower()} - {w for w in VERSION_WORDS if w in (q_track or "").lower()}:
        sc -= 0.2
    if album.get("album_type") == "compilation":
        sc -= 0.05
    if it.get("is_playable") is False:
        sc -= 0.3
    return sc, how


def cached_match(c, q_artist, q_track):
    """-> (known, hit): a cached answer without asking Spotify. A found track stays valid for HIT_DAYS, "not on
    Spotify" for CACHE_DAYS (it may appear later)."""
    key = artist_key(q_artist) + "\x1f" + track_key(q_track)
    row = c.execute("SELECT uri, name, artists, why, fetched_at FROM sp_match WHERE q = ?", (key,)).fetchone()
    if row and time.time() - row[4] < (HIT_DAYS if row[0] else CACHE_DAYS) * DAY:
        return True, ({"uri": row[0], "name": row[1], "artists": json.loads(row[2]), "why": row[3]} if row[0] else None)
    return False, None


def find_track(c, q_artist, q_track, state=None):
    """Search Spotify -> {uri, name, artists, why} or None. Answers are cached (see cached_match); a failed search
    is not cached. `state["searches"]` counts the search requests of this build; at MAX_SEARCHES it raises
    SearchCapReached before sending. Raises spotify.RateLimited and spotify.NetworkError: the caller decides when
    to stop."""
    key = artist_key(q_artist) + "\x1f" + track_key(q_track)
    known, hit = cached_match(c, q_artist, q_track)
    if known:
        return hit
    core = track_core(q_track)
    main = _SPLIT.split(q_artist)[0].strip()
    queries = [f'artist:"{q_artist}" track:"{core}"', f"{q_artist} {core}"]
    if main and main.lower() != q_artist.lower():
        queries.insert(1, f'artist:"{main}" track:"{core}"')
    best, failed = None, False
    for q in queries:
        if state is not None:
            if state.get("searches", 0) >= MAX_SEARCHES:
                raise spotify.SearchCapReached(MAX_SEARCHES)
            state["searches"] = state.get("searches", 0) + 1
        try:
            items = ((spotify.api_call("GET", "/search", {"q": q, "type": "track", "limit": 10}).get("tracks") or {})
                     .get("items") or [])
        except (spotify.RateLimited, spotify.NetworkError):
            raise
        except spotify.SpotifyError:
            failed, items = True, []
        for it in items:
            s = score(q_artist, q_track, it)
            if s and (best is None or s[0] > best[0]):
                best = (s[0], s[1], it)
        if best and best[0] >= 0.9:
            break
    hit = None
    if best and best[0] >= 0.6:
        it = best[2]
        hit = {"uri": it["uri"], "name": it.get("name"), "why": best[1],
               "artists": [{"id": a.get("id"), "name": a.get("name")} for a in it.get("artists") or []]}
    if hit is None and failed:
        return None
    c.execute("INSERT OR REPLACE INTO sp_match VALUES (?,?,?,?,?,?)", (key, hit and hit["uri"], hit and hit["name"],
              json.dumps(hit["artists"] if hit else []), hit["why"] if hit else "none", int(time.time())))
    c.commit()
    return hit


def _played_uris():
    """(artist key, track key) -> Spotify track URI, from the plays Spotify already reported: no search needed."""
    out = {}
    if not dbmod.SPOTIFY_DB.exists():
        return out
    s = sqlite3.connect(f"file:{dbmod.SPOTIFY_DB.as_posix()}?mode=ro", uri=True)
    try:
        for a, t, u in s.execute("SELECT artist, track, track_uri FROM plays WHERE track_uri LIKE 'spotify:track:%'"):
            out.setdefault((artist_key(a), track_key(t)), u)
    except sqlite3.Error:
        pass
    finally:
        s.close()
    return out


def spotify_ready():
    """-> (can search, can save, why not)."""
    if spotify.off():
        return False, False, "Spotify is switched off on this instance"
    if not spotify.CLIENT_ID or not spotify.connected():
        return False, False, "Spotify is not connected"
    miss = spotify.missing_scopes()
    if miss:
        return True, False, "reconnect Spotify to allow playlists (" + ", ".join(miss) + ")"
    return True, True, None


def _paged(path, params=None):
    page = spotify.api_call("GET", path, params)
    while True:
        yield from page.get("items") or []
        if not page.get("next"):
            return
        page = spotify.api_call("GET", page["next"])


def library_artists(c, force=False):
    """(artist keys, Spotify artist ids) in the Spotify library: saved tracks and the user's own playlists, without
    FoundFM's playlists. Cached for a day."""
    at = c.execute("SELECT v FROM state WHERE k = 'library_at'").fetchone()
    if force or not at or time.time() - int(at[0]) > DAY:
        me = spotify.api_call("GET", "/me")["id"]
        mine = {r[0] for r in c.execute("SELECT playlist_id FROM owned")}
        arts = []
        for it in _paged("/me/tracks", {"limit": 50}):
            arts += (it.get("track") or it.get("item") or {}).get("artists") or []
        for pl in _paged("/me/playlists", {"limit": 50}):
            if (pl.get("owner") or {}).get("id") != me or pl["id"] in mine:
                continue
            for it in _paged(f"/playlists/{pl['id']}/items", {"limit": 100}):
                arts += (it.get("item") or it.get("track") or {}).get("artists") or []
        c.execute("DELETE FROM sp_library")
        c.executemany("INSERT INTO sp_library VALUES (?,?)",
                      {(k, a.get("id")) for a in arts for k in artist_keys(a.get("name") or "")})
        c.execute("INSERT OR REPLACE INTO state VALUES ('library_at', ?)", (str(int(time.time())),))
        c.commit()
    rows = c.execute("SELECT artist_key, artist_id FROM sp_library").fetchall()
    return {r[0] for r in rows if r[0]}, {r[1] for r in rows if r[1]}


# ---------------------------------------------------------------- Deezer + ListenBrainz (discovery)
HEADERS = {"User-Agent": UA, "Accept": "application/json"}
_idle = {}             # (scheme, host) -> open connections nobody is using


def _http(url, timeout):
    """-> (status, headers, body bytes); HTTP errors are returned, network errors raise OSError. Connections are kept
    and reused: the TLS handshake often takes longer than the answer."""
    u = urllib.parse.urlsplit(url)
    if u.scheme in urllib.request.getproxies() and not urllib.request.proxy_bypass(u.hostname):
        return _urllib(url, timeout)   # http.client knows nothing about the system's proxy
    idle = _idle.setdefault((u.scheme, u.netloc), [])
    try:
        con, kept = idle.pop(), True
    except IndexError:
        con, kept = {"http": http.client.HTTPConnection, "https": http.client.HTTPSConnection}[u.scheme](u.netloc), False
    con.timeout = timeout
    if con.sock:
        con.sock.settimeout(timeout)
    try:
        con.request("GET", u.path + ("?" + u.query if u.query else ""), headers=HEADERS)
        r = con.getresponse()
        raw = r.read()
    except (OSError, http.client.HTTPException) as e:
        con.close()
        if kept:
            _close_idle(idle)          # the others are older still: the next try gets a new one
            if not isinstance(e, TimeoutError):
                raise Dropped(str(e)) from e
        if not isinstance(e, OSError):
            raise ConnectionError(f"{type(e).__name__}: {e}") from e
        raise
    if con.sock:                       # None: the server asked to close it
        idle.append(con)
    if r.status in (301, 302, 303, 307, 308):
        return _urllib(url, timeout)   # follows redirects
    return r.status, r.headers, raw


def _urllib(url, timeout):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()
    except http.client.HTTPException as e:
        raise ConnectionError(f"{type(e).__name__}: {e}") from e


def _close_idle(idle):
    with contextlib.suppress(IndexError):   # empty; other threads take from it too
        while True:
            idle.pop().close()


def _timed_out(e):
    return isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)   # urllib wraps it


class Net:
    """The discovery sources' only door, used from PARALLEL threads: pacing per host, a per-build budget, a cache in
    playlists.db, and back-off on 429 / 5xx / Deezer's "quota" errors."""

    def __init__(self):
        self.requests, self.by_host, self.errors = 0, collections.Counter(), 0
        self.fails, self.down = collections.Counter(), set()   # a host failing NET_FAILS URLs in a row is left out
        self.failed_at, self.pause = {}, {}   # host -> monotonic time: of its last failed URL; until then ask nothing
        self.failed_urls = collections.defaultdict(set)        # host -> the URLs behind `fails`
        self.lock, self.busy = threading.Lock(), collections.defaultdict(threading.Lock)
        self.pool, self.closed = ThreadPool(PARALLEL), False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True     # nothing new is sent; a request under way gets a moment, a hung one is not waited for
        self.pool.close()
        end = threading.Thread(target=self.pool.join, daemon=True)
        end.start()
        end.join(2)
        for idle in list(_idle.values()):
            _close_idle(idle)

    def get(self, url, days=CACHE_DAYS, key=None):
        key = key or url
        with self.lock:
            busy = self.busy[key]
        with busy, contextlib.closing(sqlite3.connect(PL_DB, timeout=15)) as c:   # SQLite: one connection per thread
            row = c.execute("SELECT fetched_at, body FROM http_cache WHERE key = ?", (key,)).fetchone()
            if row and time.time() - row[0] < days * DAY:
                return json.loads(row[1]) if row[1] else None
            body = self._fetch(url)
            c.execute("INSERT OR REPLACE INTO http_cache VALUES (?,?,?)",
                      (key, int(time.time()), None if body is None else json.dumps(body)))
            c.commit()
            return body

    def _fetch(self, url):
        host = urllib.parse.urlparse(url).netloc
        with contextlib.nullcontext() if DEEZER.endswith(host) else _net_lock:   # ListenBrainz: one URL at a time
            began = time.monotonic()
            try:
                body = self._try(url, host)
            except SourceError:
                with self.lock:   # URLs that failed side by side count once: one outage must not use up NET_FAILS
                    if (self.requests < MAX_REQUESTS and began >= self.failed_at.get(host, 0)
                            and url not in self.failed_urls[host]):   # one bad URL wanted by several threads: once
                        self.failed_urls[host].add(url)
                        self.fails[host] += 1
                        self.failed_at[host] = time.monotonic()
                        if self.fails[host] >= NET_FAILS:
                            self.down.add(host)
                raise
            with self.lock:
                self.fails[host] = 0
                self.failed_urls[host].clear()
            return body

    def _send(self, url, host, timeout):
        """One request in its turn."""
        if host in self.down:
            raise SourceDown(f"{host}: left out of this build, it kept failing")
        if self.closed:
            raise SourceError("the build is over")
        with self.lock:
            if self.requests >= MAX_REQUESTS:
                raise SourceError(f"request budget of this build used up ({MAX_REQUESTS})")
            self.requests += 1
            self.by_host[host] += 1
        wait = self.pause.get(host, 0) - time.monotonic()
        if wait > 0:
            _sleep(wait)
        if DEEZER.endswith(host):
            deezer.turn(_sleep)
            return _http(url, timeout)
        gap = _last.get(host, 0) + GAP - time.monotonic()
        if gap > 0:
            _sleep(gap)
        try:
            return _http(url, timeout)
        finally:   # counted from here: opening a connection takes seconds, so request starts say little
            _last[host] = time.monotonic()

    def _back_off(self, host, seconds):
        with self.lock:   # for every thread: the host is busy, not the URL
            self.pause[host] = max(self.pause.get(host, 0), time.monotonic() + seconds)

    def _try(self, url, host):
        delay, tries, broken = 2.0, len(TIMEOUTS), 0
        for attempt in range(tries):
            last = attempt == tries - 1
            try:
                try:
                    s, h, raw = self._send(url, host, TIMEOUTS[attempt])
                except Dropped:
                    s, h, raw = self._send(url, host, TIMEOUTS[attempt])
            except OSError as e:   # network down: retry a little, then give up on this source
                broken += not _timed_out(e)
                if last or broken >= 3:
                    raise SourceError(f"{host}: {type(e).__name__}") from None
                if not _timed_out(e):   # a hung request has waited long enough: ask again at once
                    _sleep(delay)
                    delay *= 2
                continue
            if s == 429 or s >= 500:
                if last:
                    break
                try:
                    ra = float(h.get("Retry-After") or h.get("X-RateLimit-Reset-In") or 0)
                except (TypeError, ValueError):
                    ra = 0
                self._back_off(host, min(max(ra, delay), 60))
                delay = min(delay * 2, 60)
                continue
            if s in (400, 404):
                return None
            if s != 200:
                raise SourceError(f"{host}: HTTP {s}")
            try:
                body = json.loads(raw)
            except ValueError:
                raise SourceError(f"{host}: not JSON") from None
            if isinstance(body, dict) and isinstance(body.get("error"), dict):   # Deezer answers errors with a 200
                code = body["error"].get("code")
                if code in (4, 700):        # quota exceeded, service busy
                    if last:
                        break
                    self._back_off(host, delay)
                    delay = min(delay * 2, 60)
                    continue
                if code == 800:             # no data
                    return None
                raise SourceError(f"{host}: error {code}")
            return body
        raise SourceError(f"{host}: still busy after retries")

    # -- Deezer
    def deezer_artist(self, name):
        keys = artist_keys(name)
        body = self.get(f"{DEEZER}/search/artist?limit=10&q=" + urllib.parse.quote(name))
        hits = [a for a in (body or {}).get("data") or [] if artist_key(a.get("name") or "") in keys]
        if not hits:
            return None
        a = max(hits, key=lambda x: int(x.get("nb_fan") or 0))
        return {"id": a["id"], "name": a.get("name"), "fans": int(a.get("nb_fan") or 0)}

    def deezer_related(self, dz_id):
        body = self.get(f"{DEEZER}/artist/{dz_id}/related?limit=50")
        return [{"id": a.get("id"), "name": a["name"].strip(), "fans": int(a.get("nb_fan") or 0)}
                for a in (body or {}).get("data") or [] if a.get("name")]

    def deezer_top(self, dz_id):
        body = self.get(f"{DEEZER}/artist/{dz_id}/top?limit=10")
        return [{"title": t["title"], "album_id": (t.get("album") or {}).get("id"),
                 "artists": [x.get("name") for x in t.get("contributors") or [] if x.get("name")]
                 or [(t.get("artist") or {}).get("name") or ""]}
                for t in (body or {}).get("data") or [] if t.get("title")]

    def deezer_genres(self, album_id):
        if not album_id:
            return []
        body = self.get(f"{DEEZER}/album/{album_id}", days=180)
        return [g["name"].lower() for g in ((body or {}).get("genres") or {}).get("data") or [] if g.get("name")]

    # -- ListenBrainz
    def similar(self, mbid, limit=40):
        body = self.get(f"{LB_LABS}/similar-artists/json?algorithm={LB_ALGO}&artist_mbids={urllib.parse.quote(mbid)}")
        rows = [r for r in body if isinstance(r, dict)] if isinstance(body, list) else []
        out = [{"mbid": r.get("artist_mbid"), "name": r["name"].strip(), "score": float(r.get("score") or 0)}
               for r in rows if r.get("name") and r.get("artist_mbid") != mbid]
        return sorted(out, key=lambda r: -r["score"])[:limit]

    def tags(self, mbid):
        body = self.get(f"{LB_API}/metadata/artist/?inc=tag&artist_mbids={urllib.parse.quote(mbid)}", days=60)
        for a in body if isinstance(body, list) else []:
            tags = [(t.get("tag", "").lower().strip(), int(t.get("count") or 0))
                    for t in ((a.get("tag") or {}).get("artist") or []) if t.get("tag")]
            return [t for t, _ in sorted(tags, key=lambda x: -x[1])]
        return []


def discovery_off():
    return bool(os.environ.get("FOUNDFM_NO_DISCOVERY"))


# ---------------------------------------------------------------- building
GENERIC_TAGS = {"seen live", "favorites", "favourite", "favorite", "love", "awesome", "beautiful", "spotify", "all",
                "male vocalists", "female vocalists", "british", "american", "russian", "usa", "uk", "00s", "90s",
                "80s", "70s", "10s", "2010s", "2000s", "english", "german", "french", "swedish", "canadian",
                "australian", "united kingdom", "united states", "composer", "producer", "band", "dj"}


def _clean_tags(tags):
    out = []
    for t in tags:
        t = (t or "").lower().strip()
        if t and t not in GENERIC_TAGS and t not in out:
            out.append(t)
    return out


def _period(r, ref):
    if r["days"]:
        return ref - r["days"] * DAY, ref
    return r["from"], r["to"]


def _genres(lib):
    """artist id -> MusicBrainz genres, most votes first (nothing when the MusicBrainz database is still empty)."""
    out = collections.defaultdict(list)
    try:
        for aid, g in lib.execute("SELECT local_id, name FROM mb.mb_genre WHERE kind = 'artist' "
                                  "ORDER BY local_id, votes DESC, name"):
            out[aid].append(g.lower())
    except sqlite3.Error:
        pass
    return out


def _wants_genre(tags, r):
    tags = set(tags[:5])
    if tags & {g.lower() for g in r["exclude_genres"]}:
        return False
    return not r["genres"] or bool(tags & {g.lower() for g in r["genres"]})


class Caps:
    """per_artist / per_genre / per_seed counters."""

    def __init__(self, r):
        self.r, self.artist, self.genre, self.seed = r, collections.Counter(), collections.Counter(), collections.Counter()

    def ok(self, ak, genre=None, seed=None):
        r = self.r
        return not ((r["per_artist"] and self.artist[ak] >= r["per_artist"])
                    or (r["per_genre"] and genre and self.genre[genre] >= r["per_genre"])
                    or (seed and r["per_seed"] and self.seed[seed] >= r["per_seed"]))

    def take(self, ak, genre=None, seed=None):
        self.artist[ak] += 1
        if genre:
            self.genre[genre] += 1
        if seed:
            self.seed[seed] += 1


def _matcher(c, out, can_search):
    """-> match(artist, track) giving a Spotify hit or None; stops searching (cache and history still used) after a
    rate limit or NET_FAILS searches in a row that could not reach Spotify, and notes it in `out["notes"]`."""
    played, state = _played_uris(), {"limited": False, "net": 0, "searches": 0}
    out["stats"]["spotify_searches"] = 0

    def match(artist, track):
        u = played.get((artist_key(artist), track_key(track)))
        if u:
            return {"uri": u, "name": track, "artists": [{"id": None, "name": artist}], "why": "played on Spotify"}
        known, hit = cached_match(c, artist, track)
        if known:  # also while searching is paused: the cache costs no request
            return hit
        if not can_search or state["limited"]:
            return None
        try:
            hit = find_track(c, artist, track, state)
        except spotify.RateLimited as e:
            state["limited"] = True
            out["notes"].append(f"Spotify search paused: {e}")
            return None
        except spotify.NetworkError as e:
            state["net"] += 1
            if state["net"] >= NET_FAILS:
                state["limited"] = True
                out["notes"].append(f"Spotify search stopped, Spotify cannot be reached: {e}")
            return None
        finally:
            out["stats"]["spotify_searches"] = state["searches"]
        state["net"] = 0
        return hit
    return match


def build_history(c, lib, r, rng, match, out):
    ref = lib.execute("SELECT MAX(ts) FROM scrobbles").fetchone()[0] or int(time.time())
    f, t = _period(r, ref)
    rows = lib.execute("SELECT s.track_id, t.name track, a.id artist_id, a.name artist, COUNT(*) total, MAX(s.ts) last, "
                       "SUM(CASE WHEN s.ts >= ? AND s.ts <= ? THEN 1 ELSE 0 END) inp FROM scrobbles s "
                       "JOIN tracks t ON t.id = s.track_id JOIN artists a ON a.id = s.artist_id GROUP BY s.track_id",
                       (f if f is not None else -2 ** 62, t if t is not None else 2 ** 62)).fetchall()
    # one song under several spellings (feat., remaster, live, case) is one entry
    groups = {}
    for x in rows:
        k = (artist_key(x["artist"]), track_key(x["track"]))
        if not all(k):
            continue
        g = groups.get(k)
        if g is None:
            g = groups[k] = {"artist": x["artist"], "artist_id": x["artist_id"], "track": x["track"],
                             "track_id": x["track_id"], "plays": 0, "plays_total": 0, "last_ts": 0, "_top": 0}
        g["plays"] += x["inp"]
        g["plays_total"] += x["total"]
        g["last_ts"] = max(g["last_ts"], x["last"])
        if x["total"] > g["_top"]:
            g.update(artist=x["artist"], artist_id=x["artist_id"], track=x["track"], track_id=x["track_id"], _top=x["total"])
    gen = _genres(lib)
    inc = set().union(*(artist_keys(a) for a in r["artists"])) if r["artists"] else None
    exc = set().union(*(artist_keys(a) for a in r["exclude_artists"])) if r["exclude_artists"] else set()
    cut = ref - r["not_played_days"] * DAY if r["not_played_days"] else None
    pool = []
    for g in groups.values():
        if g["plays"] < max(r["min_plays"], 1) or (r["max_plays"] is not None and g["plays"] > r["max_plays"]):
            continue
        if cut is not None and g["last_ts"] > cut:
            continue
        keys = artist_keys(g["artist"])
        if (inc is not None and not keys & inc) or keys & exc:
            continue
        g["genres"] = gen.get(g["artist_id"], [])[:5]
        if (r["genres"] or r["exclude_genres"]) and not _wants_genre(g["genres"], r):
            continue
        pool.append(g)
    order = {"plays": lambda g: (-g["plays"], -g["last_ts"]), "recent": lambda g: -g["last_ts"],
             "oldest": lambda g: g["last_ts"]}.get(r["sort"])
    if order:
        pool.sort(key=order)
    else:
        rng.shuffle(pool)
    out["stats"]["pool"] = len(pool)
    caps = Caps(r)
    for g in pool:
        if len(out["tracks"]) >= r["size"] or len(out["unmatched"]) >= 3 * r["size"]:
            break
        ak, genre = artist_key(g["artist"]), (g["genres"][0] if g["genres"] else None)
        if not caps.ok(ak, genre):
            continue
        g.pop("_top", None)
        g["why"] = f"{g['plays']} plays" + (" in the period" if f is not None or t is not None else "")
        m = match(g["artist"], g["track"])
        g["uri"] = m and m["uri"]
        if out["spotify"] and not m:
            out["unmatched"].append(g)
            continue
        caps.take(ak, genre)
        out["tracks"].append(g)


def taste(lib, r, ref):
    """Seed artists with weights: the share of plays over all time 40 %, the last 12 months 35 %, the last 90 days
    25 % (or only the rules' period when one is set)."""
    f, t = _period(r, ref)
    windows = [(f or 0, t or ref + 1, 1.0)] if (f or t) else [(0, ref + 1, .4), (ref - 365 * DAY, ref + 1, .35),
                                                              (ref - 90 * DAY, ref + 1, .25)]
    score, names = collections.defaultdict(float), {}
    for a, b, w in windows:
        rows = lib.execute("SELECT a.id, a.name, COUNT(*) n FROM scrobbles s JOIN artists a ON a.id = s.artist_id "
                           "WHERE s.ts >= ? AND s.ts <= ? GROUP BY a.id ORDER BY n DESC LIMIT 200", (a, b)).fetchall()
        tot = sum(x["n"] for x in rows) or 1
        for x in rows:
            score[x["id"]] += w * x["n"] / tot
            names[x["id"]] = x["name"]
    return sorted(((i, names[i], s) for i, s in score.items()), key=lambda x: -x[2])


def pick_seeds(lib, r, rng, ref, gen):
    """The top 10 of the taste profile always, the rest a weighted random draw: a different mix every build."""
    exc = set().union(*(artist_keys(a) for a in r["exclude_artists"])) if r["exclude_artists"] else set()
    if r["artists"]:
        rows = [lib.execute("SELECT id, name FROM artists WHERE key = ?", (dbmod.norm(a),)).fetchone() for a in r["artists"]]
        return [(x["id"], x["name"], 1.0) for x in rows if x]
    pool = [p for p in taste(lib, r, ref)[:150] if not NOISE_NAME.search(p[1]) and not artist_keys(p[1]) & exc
            and not set(gen.get(p[0], [])[:5]) & {g.lower() for g in r["exclude_genres"]}]
    keep, rest = pool[:10], pool[10:]
    rest.sort(key=lambda p: -(rng.random() ** (1.0 / max(p[2], 1e-6))))   # Efraimidis-Spirakis
    return keep + rest[:max(0, r["seeds"] - len(keep))]


def build_discover(c, lib, r, rng, match, out, name):
    if discovery_off():
        out["notes"].append("discovery sources are switched off on this instance (FOUNDFM_NO_DISCOVERY)")
        return
    with Net() as net:
        _discover(net, c, lib, r, rng, match, out, name)


def _discover(net, c, lib, r, rng, match, out, name):
    """Threads only fetch (`expand`, `facts`); everything that decides runs here, in a fixed order, so the picks do not
    depend on which answer comes first."""
    ref = lib.execute("SELECT MAX(ts) FROM scrobbles").fetchone()[0] or int(time.time())
    gen = _genres(lib)
    known = set()
    for (a,) in lib.execute("SELECT name FROM artists"):
        known |= artist_keys(a)
    known_mbids = {m for (m,) in lib.execute("SELECT mbid FROM artists WHERE mbid IS NOT NULL AND mbid != ''")}
    mbids = {}
    try:
        for i, m in lib.execute("SELECT local_id, mbid FROM mb.mb_raw WHERE kind = 'artist' AND mbid IS NOT NULL"):
            mbids[i] = m
            known_mbids.add(m)
    except sqlite3.Error:
        pass
    for i, m in lib.execute("SELECT id, mbid FROM artists WHERE mbid IS NOT NULL AND mbid != ''"):
        mbids.setdefault(i, m)
    sp_ids = set()
    if out["spotify_library"]:
        try:
            keys, sp_ids = library_artists(c)
            known |= keys
            out["stats"]["library_artists"] = len(keys)
        except spotify.SpotifyError as e:
            out["notes"].append(f"Spotify library not checked: {e}")
    exc = set().union(*(artist_keys(a) for a in r["exclude_artists"])) if r["exclude_artists"] else set()
    known_or_excluded = known | exc
    recent = set()
    if r["no_repeat_weeks"]:
        recent = {k for (k,) in c.execute("SELECT artist_key FROM shown WHERE builder = ? AND ts >= ?",
                                          (name, int(time.time()) - r["no_repeat_weeks"] * 7 * DAY))}
    avoid = set()
    for other in r["avoid_builders"]:
        p = c.execute("SELECT data FROM previews WHERE builder = ?", (other,)).fetchone()
        if not p:
            out["notes"].append(f"no preview of {other!r} yet: build it first to keep the two apart")
            continue
        for t in json.loads(p[0])["tracks"]:
            avoid |= artist_keys(t["artist"])
    out["stats"]["avoided"] = len(avoid)
    max_fans = r["max_fans"]
    seeds = pick_seeds(lib, r, rng, ref, gen)
    out["stats"].update(seeds=len(seeds))
    cands = {}

    def fresh(nm, mbid=None):
        return not (NOISE_NAME.search(nm) or artist_keys(nm) & known_or_excluded or (mbid and mbid in known_mbids))

    def add(nm, seed, w, m, weight, src, **extra):
        k = artist_key(nm)
        cd = cands.setdefault(k, {"name": nm, "score": 0.0, "seeds": collections.Counter(), "sources": set(),
                                  "mbid": None, "dz_id": None, "fans": None})
        cd["score"] += weight * math.sqrt(w) * m
        cd["seeds"][seed] += weight * m
        cd["sources"].add(src)
        for kk, v in extra.items():
            if v and not cd.get(kk):
                cd[kk] = v

    def neighbours(nm, mbid, dz_id, notes):
        """-> [(name, mbid, deezer id, fans, closeness 0..1, source)] from ListenBrainz and Deezer."""
        res = []
        try:
            sims = net.similar(mbid) if mbid else []
        except SourceError as e:
            notes.append(f"ListenBrainz: {e}")
            sims = []
        top = max((s["score"] for s in sims), default=0) or 1
        res += [(s["name"], s["mbid"], None, None, s["score"] / top, "ListenBrainz") for s in sims]
        try:
            if not dz_id:
                dz = net.deezer_artist(nm)
                dz_id = dz and dz["id"]
            rel = net.deezer_related(dz_id) if dz_id else []
        except SourceError as e:
            notes.append(f"Deezer: {e}")
            rel = []
        rel = rel[:40]
        res += [(x["name"], None, x["id"], x["fans"], 0.8 * (1.0 - 0.6 * i / max(1, len(rel) - 1)), "Deezer")
                for i, x in enumerate(rel)]
        return res

    def expand(row):
        """One seed -> (the add() calls it leads to, notes)."""
        (sid, seed, w), found, notes, hop1 = row, [], [], []
        if net.requests >= MAX_REQUESTS:
            return found, notes
        for nm, mbid, dz_id, fans, m, src in neighbours(seed, mbids.get(sid), None, notes):
            if not fresh(nm, mbid):
                continue
            hop1.append((m, nm, mbid, dz_id))
            if max_fans is None or fans is None or fans <= max_fans:
                found.append(functools.partial(add, nm, seed, w, m, 1.0, src, mbid=mbid, dz_id=dz_id, fans=fans))
        if r["hops"] == 2:   # similar of the closest new similar artists: further out, usually smaller
            for m1, nm1, mbid1, dz1 in sorted(hop1, key=lambda x: -x[0])[:2]:
                if net.requests >= MAX_REQUESTS:
                    break
                for nm, mbid, dz_id, fans, m, src in neighbours(nm1, mbid1, dz1, notes):
                    if fresh(nm, mbid) and (max_fans is None or fans is None or fans <= max_fans):
                        found.append(functools.partial(add, nm, seed, w, 0.5 * m1 * m, 1.0, src, mbid=mbid,
                                                       dz_id=dz_id, fans=fans))
        return found, notes

    for found, notes in net.pool.imap(expand, seeds):   # in the order of `seeds`
        for put in found:
            put()
        out["notes"] += notes
        net.errors += len(notes)
    out["stats"]["candidates"] = len(cands)
    ranked = sorted(cands.values(), key=lambda cd: -(cd["score"] * (0.6 + 0.8 * rng.random())))   # a new mix each time
    caps = Caps(r)

    def top_seed(cd):
        return cd["seeds"].most_common(1)[0][0]

    def unwanted(cd):
        ak = artist_key(cd["name"])
        return ak in recent or artist_keys(cd["name"]) & avoid or not caps.ok(ak, seed=top_seed(cd))

    def facts(cd):
        """-> (tags, top tracks) of a candidate, or None when it has too few or too many fans."""
        tags = _clean_tags(net.tags(cd["mbid"])) if cd.get("mbid") else []
        if not cd.get("dz_id"):
            dz = net.deezer_artist(cd["name"])
            if dz:
                cd.update(dz_id=dz["id"], fans=dz["fans"])
        fans = cd.get("fans") or 0
        if not cd.get("dz_id") or fans < (r["min_fans"] or 0) or (max_fans is not None and fans > max_fans):
            return None
        tops = net.deezer_top(cd["dz_id"])
        if tops and not tags:
            tags = _clean_tags(net.deezer_genres(tops[0]["album_id"]))
        return tags, tops

    asked = {}   # position in `ranked` -> the facts() under way: Spotify's pace is slower, so use its waits
    for i, cd in enumerate(ranked):
        if len(out["tracks"]) >= r["size"] or len(out["unmatched"]) >= 3 * r["size"] or net.requests >= MAX_REQUESTS:
            break
        ak, seed = artist_key(cd["name"]), top_seed(cd)
        if ak in recent:
            out["stats"]["skipped_recent"] = out["stats"].get("skipped_recent", 0) + 1
        if unwanted(cd):
            continue
        for j in range(i, min(i + AHEAD, len(ranked))):
            if j not in asked and not unwanted(ranked[j]):
                asked[j] = net.pool.apply_async(facts, (ranked[j],))
        try:
            found = asked[i].get()
        except SourceError as e:
            net.errors += 1
            out["notes"].append(str(e) if isinstance(e, SourceDown) else f"{cd['name']}: {e}")
            continue
        if not found:
            continue
        tags, tops = found
        if not tops or not _wants_genre(tags, r):
            continue
        genre = tags[0] if tags else None
        if not caps.ok(ak, genre, seed):
            continue
        tops = [x for x in tops if not bad_version(x["title"])]
        tops.sort(key=lambda x: bool(re.search(r"\b(remix|mix|live|edit|version|acoustic|demo|instrumental)\b",
                                               x["title"], re.I)))   # the plain version first
        picked = 0
        for x in tops[:4]:
            if picked >= (r["per_artist"] or 1):
                break
            credits = set().union(*(artist_keys(a) for a in x["artists"]))
            if credits & (known_or_excluded | avoid):   # a known artist sings on it: not new, drop the candidate
                break
            m = match(cd["name"], x["title"])
            if m and (any(artist_keys(a["name"] or "") & known_or_excluded for a in m["artists"])
                      or any(a["id"] in sp_ids for a in m["artists"] if a["id"])):
                break
            if m and any(t.get("uri") == m["uri"] for t in out["tracks"]):
                continue
            item = {"artist": cd["name"], "track": x["title"], "uri": m and m["uri"], "plays": 0, "seed": seed,
                    "genres": tags[:3], "fans": cd.get("fans"), "dz_album": x["album_id"], "sources": sorted(cd["sources"]),
                    "why": f"like {seed}" + (f" · {genre}" if genre else "")}
            if out["spotify"] and not m:
                out["unmatched"].append(item)
                continue
            out["tracks"].append(item)
            picked += 1
        if picked:
            caps.take(ak, genre, seed)
    out["stats"].update(requests=net.requests, requests_by_host=dict(net.by_host), source_errors=net.errors)
    if net.requests >= MAX_REQUESTS:
        out["notes"].append(f"stopped after {MAX_REQUESTS} requests to the discovery sources; build again to go on "
                            "(answers are cached)")
    out["notes"] = list(dict.fromkeys(out["notes"]))[:20]


def build(name, rng=None, step=None):
    """Build the preview of one builder and store it -> the preview."""
    rng = rng or random.Random()
    step = step or (lambda s: None)
    c = _db()
    try:
        b = _row(c, name)
        r = b["rules"]
        if not dbmod.DB_PATH.exists():
            raise Bad("no library yet")
        if not dbmod.MB_DB.exists():   # the server creates it at start; the command line may come first
            import mb
            mb.init_db()
        can_search, can_save, why = spotify_ready()
        out = {"name": name, "title": b["title"], "rules": r, "tracks": [], "unmatched": [], "notes": [],
               "stats": {}, "spotify": can_search, "spotify_library": can_save}
        if why:
            out["notes"].append(why)
        lib = dbmod.connect()
        try:
            step("Reading the library" if r["mode"] == "history" else "Asking ListenBrainz and Deezer")
            fn = build_history if r["mode"] == "history" else (
                lambda *a: build_discover(*a, name))
            fn(c, lib, r, rng, _matcher(c, out, can_search), out)
        finally:
            lib.close()
        c.execute("INSERT OR REPLACE INTO previews VALUES (?,?,?)", (name, int(time.time()), json.dumps(out)))
        c.commit()
        return dict(out, built_at=int(time.time()))
    finally:
        c.close()


# ---------------------------------------------------------------- saving to Spotify
def _owned(c, pid):
    return bool(pid) and c.execute("SELECT 1 FROM owned WHERE playlist_id = ?", (pid,)).fetchone() is not None


def _replace_items(c, pid, uris):
    """The only write to an existing playlist: refuses any id FoundFM did not create."""
    if not _owned(c, pid):
        raise spotify.SpotifyError("refusing to change a playlist FoundFM did not create")
    spotify.api_call("PUT", f"/playlists/{pid}/items", body={"uris": uris[:100]})


def save(name):
    """Put the last preview of `name` into its own Spotify playlist -> {playlist_id, url, tracks, created}."""
    can_search, can_save, why = spotify_ready()
    if not can_save:
        raise spotify.SpotifyError(why)
    c = _db()
    try:
        b = _row(c, name)
        p = c.execute("SELECT data FROM previews WHERE builder = ?", (name,)).fetchone()
        if not p:
            raise Bad("build a preview first")
        prev = json.loads(p[0])
        uris = list(dict.fromkeys(t["uri"] for t in prev["tracks"] if t.get("uri")))
        if not uris:
            raise Bad("no track of this preview was found on Spotify")
        me = spotify.api_call("GET", "/me")["id"]
        pid, created = b["playlist_id"], False
        # still there (the user may have deleted it) and still FoundFM's own
        if not (_owned(c, pid) and any(pl.get("id") == pid and (pl.get("owner") or {}).get("id") == me
                                       for pl in _paged("/me/playlists", {"limit": 50}))):
            d = spotify.api_call("POST", "/me/playlists", body={
                "name": b["title"], "public": b["rules"]["public"],
                "description": "Built by FoundFM from your listening history. Saving again replaces its tracks."})
            if not d.get("id"):
                raise spotify.SpotifyError("Spotify did not return the new playlist's id")
            pid, created = d["id"], True
            url = (d.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/playlist/{pid}"
            c.execute("INSERT OR IGNORE INTO owned VALUES (?,?,?)", (pid, name, int(time.time())))
            c.execute("UPDATE builders SET playlist_id = ?, playlist_url = ? WHERE name = ?", (pid, url, name))
            c.commit()
        _replace_items(c, pid, uris)
        now = int(time.time())
        c.execute("UPDATE builders SET saved_at = ? WHERE name = ?", (now, name))
        c.executemany("INSERT INTO shown VALUES (?,?,?)",
                      {(name, artist_key(t["artist"]), now) for t in prev["tracks"] if t.get("uri")})
        c.execute("DELETE FROM shown WHERE ts < ?", (now - 365 * DAY,))
        c.commit()
        return {"ok": True, "playlist_id": pid, "url": _row(c, name)["playlist_url"], "tracks": len(uris),
                "created": created}
    finally:
        c.close()


# ---------------------------------------------------------------- background build (the web page polls)
def start_build(name):
    _row_check = _db()
    try:
        _row(_row_check, name)
    finally:
        _row_check.close()
    with _job_lock:
        if JOB["running"]:
            raise Bad(f"already building {JOB['name']!r}, wait for it")
        JOB.update(running=True, name=name, step="Starting", error=None, started=int(time.time()), finished=None)

    def run():
        try:
            build(name, step=lambda s: JOB.update(step=s))
        except Exception as e:  # shown on the page
            JOB["error"] = str(e) if isinstance(e, (Bad, spotify.SpotifyError, SourceError)) else f"{type(e).__name__}: {e}"
        finally:
            JOB.update(running=False, step=None, finished=int(time.time()))
    threading.Thread(target=run, daemon=True, name="playlist-build").start()
    return job()


def job():
    return dict(JOB)


def _library_ids(names):
    """The library id of every name that is in it (the page shows the rules' artists with their photos)."""
    if not names or not dbmod.DB_PATH.exists():
        return {}
    lib = dbmod.connect()
    try:
        rows = ((n, lib.execute("SELECT id FROM artists WHERE key = ?", (dbmod.norm(n),)).fetchone()) for n in names)
        return {n: r[0] for n, r in rows if r}
    finally:
        lib.close()


def overview():
    can_search, can_save, why = spotify_ready()
    bs = builders()
    return {"builders": bs, "artists": _library_ids({n for b in bs for k in ("artists", "exclude_artists")
                                                     for n in b["rules"][k]}),
            "defaults": DEFAULTS, "templates": list(TEMPLATES), "job": job(),
            "spotify": {"search": can_search, "save": can_save, "why": why,
                        "scopes_missing": spotify.missing_scopes() if spotify.connected() else []},
            "discovery": not discovery_off()}


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "list":
        for b in builders():
            print(f"{b['name']:<16} {b['title']:<24} {b['rules']['mode']:<9} {b['playlist_url'] or ''}")
    elif len(sys.argv) in (3, 4) and sys.argv[1] == "build" and sys.argv[3:] in ([], ["--save"]):
        try:
            p = build(sys.argv[2], step=lambda s: print(s, "...", flush=True))
            print(f"{len(p['tracks'])} tracks, {len(p['unmatched'])} not on Spotify", *p["notes"], sep="\n", flush=True)
            if sys.argv[3:]:
                print("saved:", save(sys.argv[2]))
        except (Bad, spotify.SpotifyError) as e:
            raise SystemExit(f"error: {e}") from None
    else:
        print(__doc__.split("\n\n")[-1])
        sys.exit(2)
